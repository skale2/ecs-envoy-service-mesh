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
"""
import json
import os

import boto3

REGISTRY_TABLE = os.environ["REGISTRY_TABLE"]
PREFIX = "mesh-svc-"

cfn = boto3.client("cloudformation")
ddb = boto3.client("dynamodb")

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
    stack_id = event["detail"]["stack-id"]
    name = service_name(stack_id)
    if not name:
        return
    stack = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
    status = stack["StackStatus"]
    revision = next((p.get("ParameterValue") for p in stack.get("Parameters", [])
                     if p["ParameterKey"] == "Revision"), None)
    print(json.dumps({"service": name, "event": event["detail"]["status-details"]["status"], "stack": status}))

    if status == "DELETE_COMPLETE":
        return _write(name, stack_id, delete=True)
    if status == "DELETE_IN_PROGRESS":
        return _write(name, stack_id, "DELETING")
    if status in UPDATING:
        return _write(name, stack_id, "UPDATING", unless_revision=revision)
    if status in READY:
        return _write(name, stack_id, "READY")
    if status in ROLLED_BACK:
        return _write(name, stack_id, "READY", reason=f"the last change failed: {failure_reason(stack_id)}")
    if status in FAILED:
        return _write(name, stack_id, "FAILED", reason=failure_reason(stack_id) or stack.get("StackStatusReason"))


def _write(name, stack_id, status=None, reason=None, unless_revision=None, delete=False):
    """One conditional write to the service's row, which must exist and belong
    to this stack (a row from before rows recorded their stack takes it on).
    With `unless_revision`, a row whose registry entry has already reported
    that revision, the change this event is about, is left as it is."""
    names = {"#name": "name", "#stackId": "stackId"}
    values = {":id": {"S": stack_id}}
    condition = "attribute_exists(#name) AND (attribute_not_exists(#stackId) OR #stackId = :id)"
    try:
        if delete:
            ddb.delete_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}}, ConditionExpression=condition,
                            ExpressionAttributeNames=names, ExpressionAttributeValues=values)
            return
        names["#status"] = "status"
        values[":status"] = {"S": status}
        update = "SET #status = :status, #stackId = :id"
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
