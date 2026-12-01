"""The registry's status, following each service's stack.

CloudFormation tells EventBridge whenever a stack's status changes. For a
service's stack (mesh-svc-<name>) this function sets the row's status from
the stack's status as it is now, read back from CloudFormation, so an event
that arrives late or out of order still leaves the row right:

  an update in progress, or rolling back     UPDATING
  a create or update complete                READY
  an update rolled back                      READY, with why it failed
  a create that failed, or any other failure FAILED, with why
  DELETE_IN_PROGRESS                         DELETING
  DELETE_COMPLETE                            the row is removed

A create in progress writes nothing: the API wrote CREATING, and the stack's
registry entry writes READY with what callers need to reach the service.
Each READY also sets the port, tasks and image from the stack's parameters,
so after a rollback the row says what runs, not what was asked for.

Every few minutes it also looks again at each DELETING row's stack, in case
the event that its stack had gone was lost, and at each CREATING row that
never got its stack's ID: a row whose stack is there is that stack's, and one
whose POST never started a stack is removed, so it isn't listed forever.
"""
import json
import logging
import os
from datetime import datetime, timedelta, timezone

import boto3

REGISTRY_TABLE = os.environ["REGISTRY_TABLE"]
PREFIX = "mesh-svc-"

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

cfn = boto3.client("cloudformation")
ddb = boto3.client("dynamodb")

# A CREATING row with no stack ID older than this lost its POST before the
# stack started (the API's STARTING_SECONDS).
STARTING = timedelta(seconds=60)

# A READY row's fields, from the stack parameters that set them.
FROM_STACK = {"AppPort": ("port", "N"), "DesiredCount": ("tasks", "N"), "ImageUri": ("image", "S")}

UPDATING = {"UPDATE_IN_PROGRESS", "UPDATE_ROLLBACK_IN_PROGRESS", "UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS"}
READY = {"CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "IMPORT_COMPLETE"}
# Back on its previous version and serving, so still routed; the row says why
# the change failed.
ROLLED_BACK = {"UPDATE_ROLLBACK_COMPLETE"}
FAILED = {"CREATE_FAILED", "ROLLBACK_IN_PROGRESS", "ROLLBACK_COMPLETE", "ROLLBACK_FAILED",
          "UPDATE_FAILED", "UPDATE_ROLLBACK_FAILED", "DELETE_FAILED", "IMPORT_ROLLBACK_COMPLETE",
          "IMPORT_ROLLBACK_FAILED"}


def service_name(stack_id):
    """'arn:...:stack/mesh-svc-<name>/<uuid>' -> '<name>', or None for another stack."""
    stack_name = stack_id.split(":stack/", 1)[-1].split("/", 1)[0]
    return stack_name[len(PREFIX):] if stack_name.startswith(PREFIX) else None


def failure_reason(stack_id):
    """The first resource failure of the stack's latest operation, as
    '<resource>: <reason>', or None. CloudFormation lists events newest first,
    and the operation began with the stack's own *_IN_PROGRESS event."""
    first = None
    for page in cfn.get_paginator("describe_stack_events").paginate(StackName=stack_id):
        for e in page["StackEvents"]:
            if e["ResourceType"] == "AWS::CloudFormation::Stack" and e.get("ResourceStatusReason") == "User Initiated":
                return first
            reason = e.get("ResourceStatusReason", "")
            if e["ResourceStatus"].endswith("_FAILED") and "cancelled" not in reason:
                first = f"{e['LogicalResourceId']}: {reason}"
    return first


def handler(event, context):
    if event.get("source") == "aws.events":  # the schedule
        return sweep()
    reconcile(event["detail"]["stack-id"], event["detail"]["status-details"]["status"])


def sweep():
    """Remove each DELETING row whose stack is gone, and each CREATING row
    whose POST never started a stack."""
    cutoff = (datetime.now(timezone.utc) - STARTING).strftime("%Y-%m-%dT%H:%M:%SZ")
    for page in ddb.get_paginator("scan").paginate(
            TableName=REGISTRY_TABLE,
            FilterExpression="(#status = :deleting AND attribute_exists(#stackId)) OR "
                             "(#status = :creating AND attribute_not_exists(#stackId) AND #at < :cutoff)",
            ExpressionAttributeNames={"#status": "status", "#stackId": "stackId", "#at": "requestedAt"},
            ExpressionAttributeValues={":deleting": {"S": "DELETING"}, ":creating": {"S": "CREATING"},
                                       ":cutoff": {"S": cutoff}}):
        for item in page["Items"]:
            try:
                if "stackId" in item:
                    reconcile(item["stackId"]["S"], "sweep")
                else:
                    unstarted(item)
            except Exception as e:  # one row's trouble doesn't stop the rest
                logger.exception(json.dumps({"service": item["name"]["S"], "sweep_error": str(e)}))


def unstarted(item):
    """A CREATING row with no stack ID: its stack's, if it has one, or else
    removed, unless it has changed since it was read."""
    name = item["name"]["S"]
    try:
        stack_id = cfn.describe_stacks(StackName=PREFIX + name)["Stacks"][0]["StackId"]
    except cfn.exceptions.ClientError as e:
        if "does not exist" not in str(e):
            raise
        stack_id = None
    if stack_id:
        return reconcile(stack_id, "sweep")
    try:
        ddb.delete_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}},
                        ConditionExpression="#status = :creating AND attribute_not_exists(#stackId) AND #at = :at",
                        ExpressionAttributeNames={"#status": "status", "#stackId": "stackId", "#at": "requestedAt"},
                        ExpressionAttributeValues={":creating": {"S": "CREATING"}, ":at": item["requestedAt"]})
        logger.info(json.dumps({"service": name, "removed": "never started"}))
    except ddb.exceptions.ConditionalCheckFailedException:
        pass


def reconcile(stack_id, event_status):
    name = service_name(stack_id)
    if not name:
        return
    stack = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
    status = stack["StackStatus"]
    params = {p["ParameterKey"]: p.get("ParameterValue") for p in stack.get("Parameters", [])}
    revision = params.get("Revision")
    fields = {f: (t, params[k]) for k, (f, t) in FROM_STACK.items() if params.get(k)}
    created = stack["CreationTime"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") \
        if stack.get("CreationTime") else ""
    logger.info(json.dumps({"service": name, "event": event_status, "stack": status}))

    write = lambda *a, **kw: _write(name, stack_id, created, *a, **kw)  # noqa: E731
    if status == "DELETE_COMPLETE":
        return write(delete=True)
    if status == "DELETE_IN_PROGRESS":
        return write("DELETING")
    if status in UPDATING:
        return write("UPDATING", unless_revision=revision)
    if status in READY:
        return write("READY", fields=fields)
    if status in ROLLED_BACK:
        why = failure_reason(stack_id) or stack.get("StackStatusReason") or "rolled back"
        return write("READY", reason=f"the last change failed: {why}", fields=fields)
    if status in FAILED:
        return write("FAILED", reason=failure_reason(stack_id) or stack.get("StackStatusReason"))


def _write(name, stack_id, created, status=None, reason=None, unless_revision=None, delete=False, fields=None):
    """One conditional write to the service's row, which must exist and belong
    to this stack: it holds this stack's ID, or it holds none and this stack
    takes it. A row being created is taken only by a stack created no earlier
    than it was asked for, its own, never by an older stack of that name.
    With `unless_revision`, a row whose registry entry has already reported
    that revision, the change this event is about, is left as it is."""
    names = {"#name": "name", "#stackId": "stackId", "#at": "requestedAt", "#status": "status"}
    values = {":id": {"S": stack_id}, ":creating": {"S": "CREATING"}, ":created": {"S": created}}
    condition = ("attribute_exists(#name) AND (#stackId = :id OR (attribute_not_exists(#stackId) AND "
                 "(attribute_not_exists(#status) OR #status <> :creating OR #at <= :created)))")
    try:
        if delete:
            ddb.delete_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}}, ConditionExpression=condition,
                            ExpressionAttributeNames=names, ExpressionAttributeValues=values)
            return
        values[":status"] = {"S": status}
        update = "SET #status = :status, #stackId = :id"
        for f, (t, v) in (fields or {}).items():
            names[f"#{f}"], values[f":{f}"] = f, {t: v}
            update += f", #{f} = :{f}"
        if reason:
            names["#reason"], values[":reason"] = "reason", {"S": reason[:1000]}
            update += ", #reason = :reason"
        elif status != "UPDATING":
            names["#reason"] = "reason"
            update += " REMOVE #reason"
        if unless_revision:
            names["#rev"], values[":rev"] = "revision", {"S": unless_revision}
            condition += " AND (attribute_not_exists(#rev) OR #rev <> :rev)"
        ddb.update_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}}, UpdateExpression=update,
                        ConditionExpression=condition, ExpressionAttributeNames=names,
                        ExpressionAttributeValues=values)
    except ddb.exceptions.ConditionalCheckFailedException:
        logger.info(json.dumps({"service": name, "skipped": status or "delete"}))
