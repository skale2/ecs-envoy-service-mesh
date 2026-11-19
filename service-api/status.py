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
the event that its stack had gone was lost.
"""
import json
import os

import boto3

REGISTRY_TABLE = os.environ["REGISTRY_TABLE"]
PREFIX = "mesh-svc-"

cfn = boto3.client("cloudformation")
ddb = boto3.client("dynamodb")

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
    """Remove each DELETING row whose stack is gone."""
    for page in ddb.get_paginator("scan").paginate(
            TableName=REGISTRY_TABLE, FilterExpression="#status = :deleting AND attribute_exists(#stackId)",
            ExpressionAttributeNames={"#status": "status", "#stackId": "stackId"},
            ExpressionAttributeValues={":deleting": {"S": "DELETING"}}):
        for item in page["Items"]:
            try:
                reconcile(item["stackId"]["S"], "sweep")
            except Exception as e:  # one row's trouble doesn't stop the rest
                print(json.dumps({"service": item["name"]["S"], "sweep_error": str(e)}))


def reconcile(stack_id, event_status):
    name = service_name(stack_id)
    if not name:
        return
    stack = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
    status = stack["StackStatus"]
    params = {p["ParameterKey"]: p.get("ParameterValue") for p in stack.get("Parameters", [])}
    revision = params.get("Revision")
    fields = {f: (t, params[k]) for k, (f, t) in FROM_STACK.items() if params.get(k)}
    print(json.dumps({"service": name, "event": event_status, "stack": status}))

    if status == "DELETE_COMPLETE":
        return _write(name, stack_id, delete=True)
    if status == "DELETE_IN_PROGRESS":
        return _write(name, stack_id, "DELETING")
    if status in UPDATING:
        return _write(name, stack_id, "UPDATING", unless_revision=revision)
    if status in READY:
        return _write(name, stack_id, "READY", fields=fields)
    if status in ROLLED_BACK:
        why = failure_reason(stack_id) or stack.get("StackStatusReason") or "rolled back"
        return _write(name, stack_id, "READY", reason=f"the last change failed: {why}", fields=fields)
    if status in FAILED:
        return _write(name, stack_id, "FAILED", reason=failure_reason(stack_id) or stack.get("StackStatusReason"))


def _write(name, stack_id, status=None, reason=None, unless_revision=None, delete=False, fields=None):
    """One conditional write to the service's row, which must exist and belong
    to this stack. A row the API wrote holds its stack's ID, or is waiting for
    it (it has a requestedAt), and nothing else may claim it; a row an older
    template wrote has neither, and takes this stack's ID.
    With `unless_revision`, a row whose registry entry has already reported
    that revision, the change this event is about, is left as it is."""
    names = {"#name": "name", "#stackId": "stackId", "#at": "requestedAt"}
    values = {":id": {"S": stack_id}}
    condition = ("attribute_exists(#name) AND (#stackId = :id OR "
                 "(attribute_not_exists(#stackId) AND attribute_not_exists(#at)))")
    try:
        if delete:
            ddb.delete_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}}, ConditionExpression=condition,
                            ExpressionAttributeNames=names, ExpressionAttributeValues=values)
            return
        names["#status"] = "status"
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
        print(json.dumps({"service": name, "skipped": status or "delete"}))
