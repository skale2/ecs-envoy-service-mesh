"""A service's registry row through its whole life: the API writes it, the
stack's registry entry makes it READY, status.py follows the stack, and the
transformer routes only what is ready."""
import json
import os
import sys
import types
from datetime import datetime, timezone

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_dynamodb

HERE = os.path.dirname(__file__)
for var in ("SERVICE_TEMPLATE_URL", "NLB_SERVICE_TEMPLATE_URL", "ALB_SERVICE_TEMPLATE_URL", "LOAD_TEMPLATE_URL",
            "DEMO_IMAGE", "LOAD_IMAGE", "CLUSTER", "CLUSTER_ARN", "MESH_DOMAIN", "S3_BUCKET", "CLOUDMAP_NAMESPACE_ID",
            "AWS_REGION", "COMMAND_OUTPUT_BUCKET", "COMMAND_OUTPUT_PREFIX", "NAMESPACE_ID"):
    os.environ.setdefault(var, "test")
os.environ["REGISTRY_TABLE"] = "registry"
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
    os.environ.setdefault(k, "testing")
sys.path.insert(0, os.path.join(HERE, "..", "service-api"))
sys.path.insert(0, os.path.join(HERE, "..", "xds-transformer"))
import graph  # noqa: E402
import handler  # noqa: E402
import status  # noqa: E402
import transformer  # noqa: E402
import aws_io  # noqa: E402

STACK_ID = "arn:aws:cloudformation:us-west-2:123456789012:stack/mesh-svc-mx-a/1111"
OTHER_ID = "arn:aws:cloudformation:us-west-2:123456789012:stack/mesh-svc-mx-a/2222"
OLD = datetime(2026, 11, 1, tzinfo=timezone.utc)


class FakeCfn:
    """The CloudFormation calls the API and status.py make, on a dict of stacks."""
    exceptions = types.SimpleNamespace(AlreadyExistsException=type("AlreadyExists", (Exception,), {}),
                                       ClientError=ClientError)

    def __init__(self):
        self.stacks, self.events, self.calls = {}, {}, []

    def create_stack(self, StackName, TemplateURL, Parameters, OnFailure):
        # A deleted stack's name is free again.
        if StackName in self.stacks and self.stacks[StackName]["StackStatus"] != "DELETE_COMPLETE":
            raise self.exceptions.AlreadyExistsException()
        self.calls.append(("create", StackName, {p["ParameterKey"]: p["ParameterValue"] for p in Parameters}))
        self.stacks[StackName] = {"StackName": StackName, "StackId": STACK_ID, "StackStatus": "CREATE_IN_PROGRESS",
                                  "CreationTime": datetime.now(timezone.utc),
                                  "Parameters": [{"ParameterKey": p["ParameterKey"],
                                                  "ParameterValue": p["ParameterValue"]} for p in Parameters]}
        return {"StackId": STACK_ID}

    def update_stack(self, StackName, TemplateURL, Parameters):
        stack = self.stacks[StackName]
        state = stack["StackStatus"]
        # The states CloudFormation refuses an update in.
        if state.endswith("_IN_PROGRESS") or state.startswith(("ROLLBACK_", "DELETE_")) or state in (
                "CREATE_FAILED", "UPDATE_ROLLBACK_FAILED"):
            message = f"Stack is in {stack['StackStatus']} state and can not be updated."
            raise ClientError({"Error": {"Code": "ValidationError", "Message": message}}, "UpdateStack")
        old = {p["ParameterKey"]: p["ParameterValue"] for p in stack["Parameters"]}
        new = {p["ParameterKey"]: old[p["ParameterKey"]] if p.get("UsePreviousValue") else p["ParameterValue"]
               for p in Parameters}
        self.calls.append(("update", StackName, {p["ParameterKey"]: p.get("ParameterValue", "<previous>")
                                                 for p in Parameters}))
        stack["previous"] = stack["Parameters"]
        stack["Parameters"] = [{"ParameterKey": k, "ParameterValue": v} for k, v in new.items()]
        stack["StackStatus"] = "UPDATE_IN_PROGRESS"

    def delete_stack(self, StackName):
        self.calls.append(("delete", StackName, {}))
        self.stacks[StackName]["StackStatus"] = "DELETE_IN_PROGRESS"

    def describe_stacks(self, StackName):
        found = [s for s in self.stacks.values() if StackName in (s["StackName"], s["StackId"])]
        if not found:
            raise ClientError({"Error": {"Code": "ValidationError", "Message": "does not exist"}}, "DescribeStacks")
        return {"Stacks": found}

    def get_template_summary(self, TemplateURL):
        return {"Parameters": [{"ParameterKey": k} for k in ("ServiceName", "ImageUri", "AppPort", "DesiredCount",
                                                             "Revision", "MeshclusterName")]}

    def get_paginator(self, op):
        assert op == "describe_stack_events"
        return types.SimpleNamespace(paginate=lambda StackName: [{"StackEvents": self.events.get(StackName, [])}])


@pytest.fixture
def mesh(monkeypatch):
    with mock_dynamodb():
        ddb = boto3.client("dynamodb")
        ddb.create_table(TableName="registry", KeySchema=[{"AttributeName": "name", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "name", "AttributeType": "S"}],
                         BillingMode="PAY_PER_REQUEST")
        cfn = FakeCfn()
        for module in (handler, status):
            monkeypatch.setattr(module, "ddb", ddb)
            monkeypatch.setattr(module, "cfn", cfn)
        monkeypatch.setattr(graph, "ddb", ddb)
        for module in (handler, status, transformer, graph):
            monkeypatch.setattr(module, "REGISTRY_TABLE", "registry")
        monkeypatch.setattr(handler, "_task_counts", lambda names: {})
        monkeypatch.setattr(handler, "NAMED_IMAGES", {"demo": "demo-uri", "perf": "perf-uri"})
        monkeypatch.setattr(aws_io, "dynamodb", ddb)
        yield types.SimpleNamespace(ddb=ddb, cfn=cfn)


def row(mesh, name="mx-a"):
    item = mesh.ddb.get_item(TableName="registry", Key={"name": {"S": name}}).get("Item")
    return item and {k: list(v.values())[0] for k, v in item.items()}


def api(method, path, body=None, name="mx-a"):
    resource = "/services/{name}" if path == "one" else "/services"
    resp = handler.handler({"httpMethod": method, "resource": resource, "pathParameters": {"name": name},
                            "body": json.dumps(body or {}),
                            "requestContext": {"identity": {"userArn": "arn:aws:iam::123456789012:user/tester"}}}, None)
    return resp["statusCode"], json.loads(resp["body"])


def stack_says(mesh, stack_status, events=()):
    """The stack moves to `stack_status`, and CloudFormation tells EventBridge.
    A rolled-back update is back on its previous parameters."""
    stack = mesh.cfn.stacks["mesh-svc-mx-a"]
    stack["StackStatus"] = stack_status
    if stack_status == "UPDATE_ROLLBACK_COMPLETE":
        stack["Parameters"] = stack["previous"]
    mesh.cfn.events[STACK_ID] = list(events)
    status.handler({"detail": {"stack-id": STACK_ID, "status-details": {"status": stack_status}}}, None)


def registry_entry_runs(mesh, proxy="envoy", address=None, action="Update"):
    """The stack's registry entry, exactly as the synthesized template has
    CloudFormation call it: its Update (READY) or its Delete (DELETING)."""
    template = {"envoy": "service-template.json", "nlb": "nlb-service-template.json"}[proxy]
    resources = json.load(open(os.path.join(HERE, "..", "service-api", template)))["Resources"]
    update = next(r for r in resources.values() if r["Type"] == "Custom::MeshRegistryEntry")["Properties"][action]
    params = {p["ParameterKey"]: p["ParameterValue"] for p in mesh.cfn.stacks["mesh-svc-mx-a"]["Parameters"]}
    refs = {"MeshregistryTable": "registry", **params}

    def resolve(x):
        if isinstance(x, dict) and "Fn::Join" in x:
            return x["Fn::Join"][0].join(resolve(p) for p in x["Fn::Join"][1])
        if isinstance(x, dict) and "Ref" in x:
            return refs[x["Ref"]]
        if isinstance(x, dict) and "Fn::GetAtt" in x:
            return address
        return x
    call = json.loads(resolve(update))
    assert call["action"] == "updateItem"
    try:
        mesh.ddb.update_item(**call["parameters"])
    except ClientError as e:
        if e.response["Error"]["Code"] not in call.get("ignoreErrorCodesMatching", ""):
            raise


def routed(mesh):
    """The services the transformer would write config for."""
    return sorted(n for n, s in aws_io.read_registry("registry").items() if transformer.routable(s))


# --------------------------------------------------------------------------- the API

def test_a_create_is_listed_creating_at_once_and_ready_when_its_stack_finishes(mesh):
    assert api("POST", "one", {"tasks": 2}) == (202, {"name": "mx-a", "hostname": "mx-a.test", "proxy": "envoy",
                                                      "status": "CREATING"})
    r = row(mesh)
    assert (r["status"], r["tasks"], r["image"], r["proxy"]) == ("CREATING", "2", "demo-uri", "envoy")
    assert r["stackId"] == STACK_ID
    assert r["by"] == "arn:aws:iam::123456789012:user/tester" and r["requestedAt"].endswith("Z")
    assert mesh.cfn.calls[0][2]["Revision"]
    assert api("GET", "one")[1]["status"] == "CREATING" and routed(mesh) == []

    stack_says(mesh, "CREATE_IN_PROGRESS")
    assert row(mesh)["status"] == "CREATING"
    registry_entry_runs(mesh)
    assert row(mesh)["status"] == "READY" and routed(mesh) == ["mx-a"]
    stack_says(mesh, "CREATE_COMPLETE")
    assert api("GET", "one")[1]["status"] == "READY"


def test_a_failed_create_is_failed_with_its_reason_and_never_routed(mesh):
    api("POST", "one", {"image": "not an image"})
    stack_says(mesh, "CREATE_FAILED", events=[
        {"ResourceType": "AWS::CloudFormation::Stack", "LogicalResourceId": "mesh-svc-mx-a",
         "ResourceStatus": "CREATE_FAILED",
         "ResourceStatusReason": "The following resource(s) failed to create: [ServiceTaskDef]."},
        {"ResourceType": "AWS::ECS::TaskDefinition", "LogicalResourceId": "ServiceTaskDef",
         "ResourceStatus": "CREATE_FAILED",
         "ResourceStatusReason": "Invalid request provided: Container.image repository should not be null or empty."},
        {"ResourceType": "AWS::CloudFormation::Stack", "LogicalResourceId": "mesh-svc-mx-a",
         "ResourceStatus": "CREATE_IN_PROGRESS", "ResourceStatusReason": "User Initiated"},
    ])
    code, body = api("GET", "one")
    assert (code, body["status"]) == (200, "FAILED")
    assert body["reason"] == ("ServiceTaskDef: Invalid request provided: "
                              "Container.image repository should not be null or empty.")
    assert routed(mesh) == []


def test_when_create_stack_fails_the_row_goes_too(mesh, monkeypatch):
    def refuse(**kw):
        raise ClientError({"Error": {"Code": "ValidationError", "Message": "bad"}}, "CreateStack")
    monkeypatch.setattr(mesh.cfn, "create_stack", refuse)
    with pytest.raises(ClientError):
        api("POST", "one")
    assert row(mesh) is None


def test_a_stack_still_being_deleted_is_a_409_and_leaves_no_row(mesh):
    mesh.cfn.stacks["mesh-svc-mx-a"] = {"StackName": "mesh-svc-mx-a", "StackId": OTHER_ID,
                                        "StackStatus": "DELETE_IN_PROGRESS", "Parameters": []}
    assert api("POST", "one")[0] == 409 and row(mesh) is None


def ready_service(mesh, **body):
    api("POST", "one", body)
    stack_says(mesh, "CREATE_IN_PROGRESS")
    registry_entry_runs(mesh)
    stack_says(mesh, "CREATE_COMPLETE")


def test_a_post_on_an_existing_name_updates_it(mesh):
    ready_service(mesh, tasks=1)
    code, body = api("POST", "one", {"tasks": 3, "image": "perf"})
    assert (code, body) == (202, {"name": "mx-a", "image": "perf-uri", "tasks": 3, "status": "UPDATING"})
    params = mesh.cfn.calls[-1][2]
    assert (params["DesiredCount"], params["ImageUri"], params["AppPort"]) == ("3", "perf-uri", "<previous>")
    assert params["Revision"] != mesh.cfn.calls[0][2]["Revision"]
    assert (row(mesh)["status"], row(mesh)["tasks"]) == ("UPDATING", "3") and routed(mesh) == ["mx-a"]

    stack_says(mesh, "UPDATE_IN_PROGRESS")
    registry_entry_runs(mesh)
    assert row(mesh)["status"] == "READY"
    # The update-in-progress event, delivered late, finds the change already reported.
    stack_says(mesh, "UPDATE_IN_PROGRESS")
    assert row(mesh)["status"] == "READY"
    stack_says(mesh, "UPDATE_COMPLETE")
    assert row(mesh)["status"] == "READY"


def test_a_post_that_changes_the_proxy_is_refused(mesh):
    ready_service(mesh)
    assert api("POST", "one", {"proxy": "nlb"})[0] == 409
    assert api("POST", "one", {})[1]["status"] == "UNCHANGED"


def test_scaling_is_updating_then_ready(mesh):
    ready_service(mesh)
    assert api("PATCH", "one", {"tasks": 4}) == (202, {"name": "mx-a", "tasks": 4, "status": "UPDATING"})
    assert mesh.cfn.calls[-1][2]["DesiredCount"] == "4"
    assert api("PATCH", "one", {"tasks": 5})[0] == 409  # its stack is still updating
    stack_says(mesh, "UPDATE_IN_PROGRESS")
    registry_entry_runs(mesh)
    stack_says(mesh, "UPDATE_COMPLETE")
    assert api("GET", "one")[1]["status"] == "READY"


def test_an_update_that_rolls_back_is_still_ready_and_says_why(mesh):
    ready_service(mesh)
    api("PATCH", "one", {"tasks": 4})
    stack_says(mesh, "UPDATE_ROLLBACK_IN_PROGRESS")
    assert row(mesh)["status"] == "UPDATING" and routed(mesh) == ["mx-a"]
    stack_says(mesh, "UPDATE_ROLLBACK_COMPLETE", events=[
        {"ResourceType": "AWS::ECS::Service", "LogicalResourceId": "Service", "ResourceStatus": "UPDATE_FAILED",
         "ResourceStatusReason": "tasks failed to start"},
        {"ResourceType": "AWS::CloudFormation::Stack", "LogicalResourceId": "mesh-svc-mx-a",
         "ResourceStatus": "UPDATE_IN_PROGRESS", "ResourceStatusReason": "User Initiated"}])
    body = api("GET", "one")[1]
    assert body["status"] == "READY" and body["reason"] == "the last change failed: Service: tasks failed to start"
    assert (row(mesh)["tasks"], row(mesh)["port"]) == ("1", "8080") and routed(mesh) == ["mx-a"]


def test_a_delete_is_deleting_until_the_stack_is_gone(mesh):
    ready_service(mesh)
    stack_says(mesh, "DELETE_IN_PROGRESS")
    assert row(mesh)["status"] == "DELETING" and routed(mesh) == []
    registry_entry_runs(mesh, action="Delete")  # the stack deletes its entry first, the ECS service after
    assert api("GET", "one")[1]["status"] == "DELETING"
    stack_says(mesh, "DELETE_COMPLETE")
    assert row(mesh) is None and api("GET", "one")[0] == 404


def test_a_lost_delete_complete_is_swept_up(mesh):
    ready_service(mesh)
    stack_says(mesh, "DELETE_IN_PROGRESS")
    mesh.cfn.stacks["mesh-svc-mx-a"]["StackStatus"] = "DELETE_COMPLETE"  # and its event never arrives
    status.handler({"source": "aws.events", "detail-type": "Scheduled Event"}, None)
    assert row(mesh) is None


def test_the_entry_s_delete_never_makes_a_row(mesh):
    api("POST", "one")
    mesh.ddb.delete_item(TableName="registry", Key={"name": {"S": "mx-a"}})
    registry_entry_runs(mesh, action="Delete")
    assert row(mesh) is None


def test_an_old_stack_s_late_delete_leaves_a_new_service_of_the_same_name(mesh):
    ready_service(mesh)
    mesh.cfn.stacks["old"] = {"StackName": "mesh-svc-mx-a-old", "StackId": OTHER_ID, "StackStatus": "DELETE_COMPLETE",
                              "Parameters": [], "CreationTime": OLD}
    status.handler({"detail": {"stack-id": OTHER_ID, "status-details": {"status": "DELETE_COMPLETE"}}}, None)
    assert row(mesh)["status"] == "READY"


def test_another_stack_is_ignored_and_a_row_from_before_statuses_is_ready(mesh):
    status.handler({"detail": {"stack-id": "arn:aws:cloudformation:us-west-2:1:stack/mesh-load-x/1",
                               "status-details": {"status": "CREATE_FAILED"}}}, None)
    mesh.ddb.put_item(TableName="registry", Item={"name": {"S": "old"}, "port": {"N": "8080"}})
    assert api("GET", "one", name="old")[1]["status"] == "READY" and routed(mesh) == ["old"]


# --------------------------------------------------------------------------- routing

@pytest.mark.parametrize("status_, routed_", [("CREATING", False), ("FAILED", False), ("DELETING", False),
                                              ("READY", True), ("UPDATING", True)])
def test_only_ready_and_updating_services_are_routed(status_, routed_):
    assert transformer.routable({"status": status_, "port": 8080, "proxy": "envoy", "address": None}) is routed_


def test_a_load_balanced_service_without_its_address_gets_no_cluster(mesh, monkeypatch):
    mesh.ddb.put_item(TableName="registry", Item={"name": {"S": "lb"}, "port": {"N": "8080"}, "proxy": {"S": "nlb"},
                                                  "status": {"S": "READY"}})
    mesh.ddb.put_item(TableName="registry", Item={"name": {"S": "lb2"}, "port": {"N": "8080"}, "proxy": {"S": "nlb"},
                                                  "status": {"S": "READY"}, "address": {"S": "lb2.elb.example"}})
    written = {}
    monkeypatch.setattr(transformer, "generate_and_upload", lambda services: written.update(services))
    transformer.handler({}, None)
    assert sorted(written) == ["lb2"]


# ------------------------------------------------------- port changes, rollbacks, refusals by status, late stack events

def nlb_ready(mesh):
    api("POST", "one", {"proxy": "nlb"})
    stack_says(mesh, "CREATE_IN_PROGRESS")
    registry_entry_runs(mesh, proxy="nlb", address="lb.example")
    stack_says(mesh, "CREATE_COMPLETE")


def balanced(mesh):
    services = {n: s for n, s in aws_io.read_registry("registry").items() if transformer.routable(s)}
    return transformer.load_balancer_addresses(services)


def test_a_port_change_routes_only_once_the_stack_has_moved_the_listener_and_a_failed_one_never(mesh):
    nlb_ready(mesh)
    assert balanced(mesh) == {"mx-a": ("lb.example", 8080)}
    api("POST", "one", {"port": 9090, "image": "perf"})
    stack_says(mesh, "UPDATE_IN_PROGRESS")
    assert balanced(mesh) == {"mx-a": ("lb.example", 8080)}  # the listener hasn't moved yet
    stack_says(mesh, "UPDATE_ROLLBACK_IN_PROGRESS")
    stack_says(mesh, "UPDATE_ROLLBACK_COMPLETE", events=[
        {"ResourceType": "AWS::ECS::Service", "LogicalResourceId": "Service", "ResourceStatus": "UPDATE_FAILED",
         "ResourceStatusReason": "ECS Deployment Circuit Breaker was triggered"},
        {"ResourceType": "AWS::CloudFormation::Stack", "LogicalResourceId": "mesh-svc-mx-a",
         "ResourceStatus": "UPDATE_IN_PROGRESS", "ResourceStatusReason": "User Initiated"}])
    r = row(mesh)
    assert (r["status"], r["port"], r["image"]) == ("READY", "8080", "demo-uri")
    assert balanced(mesh) == {"mx-a": ("lb.example", 8080)}

    api("POST", "one", {"port": 9090})
    stack_says(mesh, "UPDATE_IN_PROGRESS")
    registry_entry_runs(mesh, proxy="nlb", address="lb.example")
    stack_says(mesh, "UPDATE_COMPLETE")
    assert balanced(mesh) == {"mx-a": ("lb.example", 9090)}


def test_an_old_stack_s_delete_complete_during_a_re_create_leaves_the_new_row(mesh, monkeypatch):
    mesh.cfn.stacks["old"] = {"StackName": "old", "StackId": OTHER_ID, "StackStatus": "DELETE_COMPLETE",
                              "Parameters": [], "CreationTime": OLD}
    real = mesh.cfn.create_stack

    def create_while_the_old_delete_lands(**kw):
        status.handler({"detail": {"stack-id": OTHER_ID, "status-details": {"status": "DELETE_COMPLETE"}}}, None)
        return real(**kw)
    monkeypatch.setattr(mesh.cfn, "create_stack", create_while_the_old_delete_lands)
    assert api("POST", "one")[0] == 202
    r = row(mesh)
    assert (r["status"], r["stackId"], r["image"]) == ("CREATING", STACK_ID, "demo-uri")
    assert api("GET", "list")[0] == 200 and api("GET", "one")[0] == 200


def test_a_partial_row_lists_rather_than_failing(mesh):
    mesh.ddb.put_item(TableName="registry", Item={"name": {"S": "mx-a"}, "stackId": {"S": STACK_ID}})
    assert api("GET", "list")[0] == 200 and api("GET", "one")[1]["port"] is None


def test_a_post_while_the_first_is_starting_its_stack_is_told_to_wait(mesh, monkeypatch):
    real = mesh.cfn.create_stack
    second = {}

    def create_and_second_post(**kw):
        second["resp"] = api("POST", "one", {"tasks": 2})
        return real(**kw)
    monkeypatch.setattr(mesh.cfn, "create_stack", create_and_second_post)
    api("POST", "one")
    assert second["resp"][0] == 409 and "still being created" in second["resp"][1]["error"]


def test_a_failed_create_can_only_be_deleted(mesh):
    api("POST", "one")
    stack_says(mesh, "CREATE_FAILED")
    for body in ({}, {"tasks": 2}):
        code, out = api("POST", "one", body)
        assert code == 409 and "delete it and create it again" in out["error"]
    assert api("PATCH", "one", {"tasks": 2})[0] == 409


def test_a_post_on_a_deleting_service_is_refused(mesh):
    ready_service(mesh)
    stack_says(mesh, "DELETE_IN_PROGRESS")
    code, out = api("POST", "one", {})
    assert code == 409 and "being deleted" in out["error"]


def test_a_load_test_can_start_while_its_target_is_still_being_created(mesh):
    api("POST", "one")
    resp = handler.create_load("mx-a", {"tps": 10})
    body = json.loads(resp["body"])
    assert (resp["statusCode"], body["status"], body["targetStatus"]) == (202, "STARTING", "CREATING")
    assert mesh.cfn.calls[-1][2]["Target"] == "mx-a" and mesh.cfn.calls[-1][2]["TargetPort"] == "8080"


@pytest.mark.parametrize("stack_status, row_status", [("DELETE_IN_PROGRESS", "DELETING"), ("CREATE_FAILED", "FAILED")])
def test_a_load_test_against_a_service_going_or_failed_is_refused(mesh, stack_status, row_status):
    api("POST", "one")
    stack_says(mesh, stack_status)
    resp = handler.create_load("mx-a", {"tps": 10})
    assert (resp["statusCode"], json.loads(resp["body"])["error"]) == (
        409, f"service 'mx-a' is {row_status}; a load test needs it created or on its way")


def test_a_load_test_needs_its_target_in_the_registry_with_a_port(mesh):
    assert handler.create_load("mx-nope", {"tps": 10})["statusCode"] == 404
    mesh.ddb.put_item(TableName="registry", Item={"name": {"S": "mx-a"}, "status": {"S": "CREATING"}})
    assert handler.create_load("mx-a", {"tps": 10})["statusCode"] == 409


def test_the_row_s_image_is_what_the_stack_runs(mesh):
    api("POST", "one", {"image": "demo"})
    stack_says(mesh, "CREATE_IN_PROGRESS")
    registry_entry_runs(mesh)
    stack_says(mesh, "CREATE_COMPLETE")
    assert row(mesh)["image"] == "demo-uri"
    assert api("POST", "one", {"image": "perf"})[0] == 202 and row(mesh)["image"] == "perf-uri"
    stack_says(mesh, "UPDATE_IN_PROGRESS")
    registry_entry_runs(mesh)
    stack_says(mesh, "UPDATE_COMPLETE")
    assert api("POST", "one", {"image": ""})[1]["image"] == "demo-uri"


def test_an_upsert_whose_row_went_meanwhile_is_a_409(mesh):
    assert handler.update_service("mx-a", {"tasks": 2})["statusCode"] == 409


def test_a_rollback_with_no_failed_resource_still_says_why(mesh):
    ready_service(mesh)
    api("PATCH", "one", {"tasks": 4})
    stack_says(mesh, "UPDATE_ROLLBACK_COMPLETE", events=[])
    assert row(mesh)["reason"] == "the last change failed: rolled back"


# --------------------------------------------------------------------- older services, and writes that are lost or late

def legacy_service(mesh):
    """A service from before rows had a status: an older template's stack, and
    a row with no status, stackId or requestedAt."""
    mesh.cfn.stacks["mesh-svc-mx-a"] = {
        "StackName": "mesh-svc-mx-a", "StackId": STACK_ID, "StackStatus": "CREATE_COMPLETE", "CreationTime": OLD,
        "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in
                       {"ServiceName": "mx-a", "ImageUri": "demo-uri", "AppPort": "8080", "DesiredCount": "1"}.items()]}
    mesh.ddb.put_item(TableName="registry", Item={"name": {"S": "mx-a"}, "port": {"N": "8080"}})


def test_an_older_service_changed_through_the_api_is_still_followed_to_the_end(mesh):
    legacy_service(mesh)
    assert api("PATCH", "one", {"tasks": 2})[0] == 202
    stack_says(mesh, "UPDATE_IN_PROGRESS")
    stack_says(mesh, "UPDATE_ROLLBACK_COMPLETE", events=[
        {"ResourceType": "AWS::ECS::Service", "LogicalResourceId": "Service", "ResourceStatus": "UPDATE_FAILED",
         "ResourceStatusReason": "no capacity"},
        {"ResourceType": "AWS::CloudFormation::Stack", "LogicalResourceId": "mesh-svc-mx-a",
         "ResourceStatus": "UPDATE_IN_PROGRESS", "ResourceStatusReason": "User Initiated"}])
    r = row(mesh)
    assert (r["status"], r["reason"], r["stackId"], r["tasks"]) == (
        "READY", "the last change failed: Service: no capacity", STACK_ID, "1")
    stack_says(mesh, "DELETE_IN_PROGRESS")
    registry_entry_runs(mesh, action="Delete")
    stack_says(mesh, "DELETE_COMPLETE")
    assert row(mesh) is None
    assert api("POST", "one")[0] == 202


def test_a_create_whose_stack_id_never_landed_is_still_its_own_stack_s(mesh, monkeypatch):
    real = mesh.ddb.update_item

    def lose_the_stack_id_write(**kw):
        if "#stackId = :id" in kw.get("UpdateExpression", "") and "ConditionExpression" in kw \
                and kw["ConditionExpression"] == "#at = :at":
            raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}}, "UpdateItem")
        return real(**kw)
    monkeypatch.setattr(handler.ddb, "update_item", lose_the_stack_id_write)
    with pytest.raises(ClientError):
        api("POST", "one")
    monkeypatch.setattr(handler.ddb, "update_item", real)
    assert "stackId" not in row(mesh)
    stack_says(mesh, "CREATE_FAILED")
    assert (row(mesh)["status"], row(mesh)["stackId"]) == ("FAILED", STACK_ID)


def test_a_row_deleted_while_its_stack_starts_stays_deleted(mesh, monkeypatch):
    real = mesh.cfn.create_stack

    def create_after_the_row_went(**kw):
        mesh.ddb.delete_item(TableName="registry", Key={"name": {"S": "mx-a"}})
        return real(**kw)
    monkeypatch.setattr(mesh.cfn, "create_stack", create_after_the_row_went)
    api("POST", "one")
    assert row(mesh) is None


# ------------------------------------------------------------------------ the dashboard's graph while a service deploys

def graph_of(monkeypatch, tasks=(), stats=None):
    """/graph's nodes, {id: (status, tasks, kind)}, and its edges, given the
    tasks Cloud Map lists and what each task's Envoy has sent, by IP."""
    monkeypatch.setattr(graph, "_tasks", lambda: list(tasks))
    monkeypatch.setattr(graph, "_stats", lambda ip: {t: dict(v) for t, v in (stats or {}).get(ip, {}).items()})
    monkeypatch.setattr(graph, "_app_stats", lambda ip, port: {})
    body = json.loads(graph.handler({"resource": "/graph"}, None)["body"])
    return ({n["id"]: (n["status"], n["tasks"], n["kind"]) for n in body["nodes"]},
            [(c["source"], c["target"]) for c in body["counters"]])


EDGE = [("edge-proxy", "10.0.0.9")]
CALLS = {"10.0.0.9": {"mx-a": {"requests": 3, "errors": 0}}}


def test_a_create_is_on_the_graph_deploying_at_once_and_has_no_edges_until_it_has_a_task(mesh, monkeypatch):
    api("POST", "one")
    assert graph_of(monkeypatch, EDGE, CALLS) == (
        {"edge-proxy": ("READY", 1, "edge"), "mx-a": ("CREATING", 0, "service")}, [])
    # Cloud Map lists its first task, the transformer routes it, and so it is READY.
    assert graph_of(monkeypatch, EDGE + [("mx-a", "10.0.0.1")], CALLS) == (
        {"edge-proxy": ("READY", 1, "edge"), "mx-a": ("READY", 1, "service")}, [("edge-proxy", "mx-a")])
    stack_says(mesh, "CREATE_IN_PROGRESS")
    registry_entry_runs(mesh)
    assert graph_of(monkeypatch, [("mx-a", "10.0.0.1")])[0] == {"mx-a": ("READY", 1, "service")}


def test_a_load_balanced_service_is_deploying_until_its_stack_writes_its_address(mesh, monkeypatch):
    api("POST", "one", {"proxy": "nlb"})
    assert graph_of(monkeypatch)[0] == {"mx-a": ("CREATING", 0, "nlb")}
    assert graph_of(monkeypatch, [("mx-a", "10.0.0.1")])[0] == {"mx-a": ("CREATING", 1, "nlb")}
    stack_says(mesh, "CREATE_IN_PROGRESS")
    registry_entry_runs(mesh, proxy="nlb", address="lb.example")
    assert graph_of(monkeypatch, [("mx-a", "10.0.0.1")])[0] == {"mx-a": ("READY", 1, "nlb")}


def test_a_failed_create_stays_on_the_graph_failed_until_it_is_deleted(mesh, monkeypatch):
    api("POST", "one")
    stack_says(mesh, "CREATE_FAILED")
    assert graph_of(monkeypatch)[0] == {"mx-a": ("FAILED", 0, "service")}
    assert api("DELETE", "one") == (202, {"name": "mx-a", "status": "DELETING"})
    stack_says(mesh, "DELETE_IN_PROGRESS")
    assert graph_of(monkeypatch)[0] == {}
    stack_says(mesh, "DELETE_COMPLETE")
    assert row(mesh) is None


# --------------------------------------------------------------------------- deleting a service being created

def test_a_service_being_created_can_be_deleted(mesh):
    api("POST", "one")
    stack_says(mesh, "CREATE_IN_PROGRESS")
    assert api("DELETE", "one") == (202, {"name": "mx-a", "status": "DELETING"})
    assert mesh.cfn.calls[-1][:2] == ("delete", "mesh-svc-mx-a")
    stack_says(mesh, "DELETE_IN_PROGRESS")
    assert row(mesh)["status"] == "DELETING"
    stack_says(mesh, "DELETE_COMPLETE")
    assert row(mesh) is None


def test_a_delete_while_the_post_is_starting_the_stack_is_told_to_wait_and_loses_nothing(mesh, monkeypatch):
    real = mesh.cfn.create_stack
    during = {}

    def create_after_a_delete(**kw):
        during["delete"] = api("DELETE", "one")
        return real(**kw)
    monkeypatch.setattr(mesh.cfn, "create_stack", create_after_a_delete)
    assert api("POST", "one")[0] == 202
    code, out = during["delete"]
    assert code == 409 and "starting its stack" in out["error"]
    assert (row(mesh)["status"], row(mesh)["stackId"]) == ("CREATING", STACK_ID)
    assert api("DELETE", "one")[0] == 202


def lost_post(mesh, at):
    """The row a POST wrote before it died, without starting its stack."""
    mesh.ddb.put_item(TableName="registry", Item={
        "name": {"S": "mx-a"}, "status": {"S": "CREATING"}, "proxy": {"S": "envoy"}, "port": {"N": "8080"},
        "requestedAt": {"S": at}})


def test_a_row_whose_post_never_started_its_stack_can_be_deleted_and_the_name_used_again(mesh):
    lost_post(mesh, "2026-11-01T00:00:00Z")
    assert api("POST", "one")[0] == 409  # what the row says: still being created
    assert api("DELETE", "one") == (200, {"name": "mx-a", "status": "DELETED"}) and row(mesh) is None
    assert api("POST", "one")[0] == 202


def test_the_sweep_removes_a_row_whose_post_never_started_its_stack(mesh):
    lost_post(mesh, "2026-11-01T00:00:00Z")
    status.handler({"source": "aws.events", "detail-type": "Scheduled Event"}, None)
    assert row(mesh) is None


def test_the_sweep_leaves_a_create_still_starting_and_gives_a_started_one_its_stack(mesh):
    lost_post(mesh, handler._now())  # its POST may still be starting the stack
    status.handler({"source": "aws.events", "detail-type": "Scheduled Event"}, None)
    assert row(mesh)["status"] == "CREATING"

    lost_post(mesh, "2026-11-01T00:00:00Z")  # its stack started; its ID never reached the row
    mesh.cfn.stacks["mesh-svc-mx-a"] = {"StackName": "mesh-svc-mx-a", "StackId": STACK_ID, "Parameters": [],
                                        "StackStatus": "CREATE_FAILED", "CreationTime": datetime.now(timezone.utc)}
    status.handler({"source": "aws.events", "detail-type": "Scheduled Event"}, None)
    assert (row(mesh)["status"], row(mesh)["stackId"]) == ("FAILED", STACK_ID)


def test_a_room_s_burst_of_creates_writes_each_row_once(mesh, monkeypatch):
    names = [f"mx-{i}" for i in range(120)]
    for name in names:
        assert api("POST", "one", name=name)[0] == 202
    for name in names:  # a retried POST is told to wait, and writes nothing
        assert api("POST", "one", name=name)[0] == 409
    nodes = graph_of(monkeypatch)[0]
    assert len(nodes) == 120 and {s for s, _, _ in nodes.values()} == {"CREATING"}
    assert [c[0] for c in mesh.cfn.calls].count("create") == 120


# --------------------------------------------------------------------------- dependsOn

def test_depends_on_is_kept_in_the_row_and_changes_without_touching_the_stack(mesh):
    api("POST", "one", {"dependsOn": ["mx-c", "mx-b", "mx-b"]})
    assert aws_io.read_registry("registry")["mx-a"]["dependsOn"] == ["mx-b", "mx-c"]
    ready_service_after_post(mesh)
    assert api("GET", "one")[1]["dependsOn"] == ["mx-b", "mx-c"]  # the stack's READY leaves it alone
    calls = len(mesh.cfn.calls)
    assert api("PATCH", "one", {"dependsOn": ["mx-d"]}) == (200, {"name": "mx-a", "dependsOn": ["mx-d"],
                                                                  "status": "UPDATED"})
    assert api("POST", "one", {"dependsOn": None})[0] == 200
    assert len(mesh.cfn.calls) == calls and "dependsOn" not in api("GET", "one")[1]
    assert aws_io.read_registry("registry")["mx-a"]["dependsOn"] is None


def ready_service_after_post(mesh):
    stack_says(mesh, "CREATE_IN_PROGRESS")
    registry_entry_runs(mesh)
    stack_says(mesh, "CREATE_COMPLETE")


@pytest.mark.parametrize("value", ["mx-b", [1], ["Not A Name"], [f"mx-{i}" for i in range(51)]])
def test_a_bad_depends_on_is_a_400_and_writes_nothing(mesh, value):
    assert api("POST", "one", {"dependsOn": value})[0] == 400 and row(mesh) is None


def test_a_patch_with_a_bad_tasks_writes_no_depends_on(mesh):
    ready_service(mesh)
    assert api("PATCH", "one", {"dependsOn": ["mx-b"], "tasks": 0})[0] == 400
    assert "dependsOn" not in row(mesh)


def test_a_refused_change_leaves_depends_on_as_it_was(mesh):
    api("POST", "one")  # still CREATING, so a stack change is refused
    for method in ("PATCH", "POST"):
        assert api(method, "one", {"tasks": 3, "dependsOn": ["mx-b"]})[0] == 409
    assert "dependsOn" not in row(mesh)


def test_depends_on_is_refused_for_a_service_with_no_sidecar(mesh):
    assert api("POST", "one", {"proxy": "nlb", "dependsOn": ["mx-b"]})[0] == 400 and row(mesh) is None
    nlb_ready(mesh)
    assert api("PATCH", "one", {"dependsOn": ["mx-b"]})[0] == 400 and "dependsOn" not in row(mesh)


@pytest.mark.parametrize("name", ["local", "passthrough"])
def test_envoy_s_own_cluster_names_are_refused(mesh, name):
    assert api("POST", "one", name=name)[0] == 400


# --------------------------------------------------------------------------- CloudFormation throttling a room's creates

def throttled():
    return ClientError({"Error": {"Code": "Throttling", "Message": "Rate exceeded"}}, "CreateStack")


@pytest.fixture
def clock(monkeypatch):
    """time.monotonic that a sleep moves forward, instead of sleeping."""
    now = [1000.0]
    monkeypatch.setattr(handler.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(handler.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    return now


def test_a_throttled_create_is_tried_again_and_goes_through(mesh, monkeypatch, clock):
    real, refusals = mesh.cfn.create_stack, [3]

    def create_after_three_refusals(**kw):
        if refusals[0]:
            refusals[0] -= 1
            raise throttled()
        return real(**kw)
    monkeypatch.setattr(mesh.cfn, "create_stack", create_after_three_refusals)
    assert api("POST", "one")[0] == 202
    assert row(mesh)["status"] == "CREATING" and clock[0] - 1000 < handler.CFN_DEADLINE_SECONDS


def test_a_create_still_throttled_at_the_deadline_is_a_429_and_leaves_no_row(mesh, monkeypatch, clock):
    def always_throttled(**kw):
        raise throttled()
    monkeypatch.setattr(mesh.cfn, "create_stack", always_throttled)
    code, out = api("POST", "one")
    assert code == 429 and "try again" in out["error"] and row(mesh) is None
    assert clock[0] - 1000 <= handler.CFN_DEADLINE_SECONDS


@pytest.mark.parametrize("code", ["Throttling", "ThrottlingException", "TooManyRequestsException",
                                  "RequestLimitExceeded"])
def test_every_throttling_code_is_tried_again(clock, code):
    refusals = [1]

    def refused_once():
        if refusals[0]:
            refusals[0] -= 1
            raise ClientError({"Error": {"Code": code, "Message": "Rate exceeded"}}, "CreateStack")
        return "created"
    assert handler._cfn_write(refused_once) == "created"


def load_api(method, target="mx-a"):
    resp = handler.handler({"httpMethod": method, "resource": "/load/{target}", "pathParameters": {"target": target},
                            "body": "{}"}, None)
    return resp["statusCode"], json.loads(resp["body"])


def test_a_throttled_stack_read_is_tried_again_and_goes_through(mesh, monkeypatch, clock):
    ready_service(mesh)
    real, refusals = mesh.cfn.describe_stacks, [2]

    def read_after_two_refusals(**kw):
        if refusals[0]:
            refusals[0] -= 1
            raise throttled()
        return real(**kw)
    monkeypatch.setattr(mesh.cfn, "describe_stacks", read_after_two_refusals)
    assert api("PATCH", "one", {"tasks": 2})[0] == 202 and clock[0] - 1000 < handler.CFN_DEADLINE_SECONDS


def test_a_stack_read_still_throttled_is_a_429_never_a_404_or_a_409(mesh, monkeypatch, clock):
    ready_service(mesh)
    handler.create_load("mx-a", {"tps": 10})
    calls = len(mesh.cfn.calls)

    def always_throttled(**kw):
        raise throttled()
    monkeypatch.setattr(mesh.cfn, "describe_stacks", always_throttled)
    for request in (lambda: api("DELETE", "one"), lambda: api("PATCH", "one", {"tasks": 2}),
                    lambda: load_api("GET"), lambda: load_api("DELETE"),
                    lambda: (lambda r: (r["statusCode"], json.loads(r["body"])))(handler.handler(
                        {"httpMethod": "POST", "resource": "/load/{target}", "pathParameters": {"target": "mx-a"},
                         "body": json.dumps({"tps": 20})}, None))):
        start = clock[0]
        code, out = request()
        assert code == 429 and "try again" in out["error"]
        assert clock[0] - start <= handler.CFN_DEADLINE_SECONDS
    assert len(mesh.cfn.calls) == calls and row(mesh)["status"] == "READY"  # nothing was changed or removed


def test_a_stack_read_refused_for_another_reason_is_an_error_not_a_missing_stack(mesh, monkeypatch, clock):
    ready_service(mesh)
    refused = ClientError({"Error": {"Code": "AccessDenied", "Message": "not authorized"}}, "DescribeStacks")
    monkeypatch.setattr(mesh.cfn, "describe_stacks", lambda **kw: (_ for _ in ()).throw(refused))
    with pytest.raises(ClientError):
        api("DELETE", "one")
    assert row(mesh)["status"] == "READY"


def test_a_throttled_read_doesn_t_take_a_starting_service_for_one_with_no_stack(mesh, monkeypatch, clock):
    mesh.ddb.put_item(TableName="registry", Item={"name": {"S": "mx-a"}, "status": {"S": "CREATING"},
                                                  "port": {"N": "8080"}, "requestedAt": {"S": "2026-01-01T00:00:00Z"}})
    monkeypatch.setattr(mesh.cfn, "describe_stacks", lambda **kw: (_ for _ in ()).throw(throttled()))
    assert api("DELETE", "one")[0] == 429 and row(mesh) is not None


def unreachable(kind):
    """A connection error botocore raises, by kind: before the request left, or after it may have arrived."""
    import botocore.exceptions as be
    return {"endpoint": be.EndpointConnectionError, "connect": be.ConnectTimeoutError,
            "closed": be.ConnectionClosedError, "read": be.ReadTimeoutError}[kind](endpoint_url="https://cloudformation")


def server_error():
    return ClientError({"Error": {"Code": "InternalFailure", "Message": "internal"},
                        "ResponseMetadata": {"HTTPStatusCode": 500}}, "DescribeStacks")


@pytest.mark.parametrize("error", [lambda: unreachable("endpoint"), lambda: unreachable("connect"),
                                   lambda: unreachable("closed"), lambda: unreachable("read"), server_error])
def test_a_read_that_fails_in_transit_or_at_cloudformation_is_tried_again(clock, error):
    attempts = []

    def read_once_failed():
        attempts.append(1)
        if len(attempts) == 1:
            raise error()
        return "read"
    assert handler._cfn_read(read_once_failed) == "read" and len(attempts) == 2


@pytest.mark.parametrize("kind", ["endpoint", "connect"])
def test_a_change_that_never_reached_cloudformation_is_sent_again(clock, kind):
    attempts = []

    def sent_on_the_second_try():
        attempts.append(1)
        if len(attempts) == 1:
            raise unreachable(kind)
        return "deleted"
    assert handler._cfn_write(sent_on_the_second_try) == "deleted" and len(attempts) == 2


@pytest.mark.parametrize("error", [lambda: unreachable("closed"), lambda: unreachable("read"), server_error])
def test_a_change_that_may_have_arrived_is_not_sent_again_and_says_so(mesh, monkeypatch, clock, error):
    ready_service(mesh)
    sent = []
    monkeypatch.setattr(mesh.cfn, "delete_stack", lambda **kw: sent.append(kw) or (_ for _ in ()).throw(error()))
    code, out = api("DELETE", "one")
    assert (code, len(sent)) == (502, 1) and "may or may not have been made" in out["error"]


def test_a_create_in_doubt_keeps_its_row_for_the_sweep_to_settle(mesh, monkeypatch, clock):
    monkeypatch.setattr(mesh.cfn, "create_stack", lambda **kw: (_ for _ in ()).throw(unreachable("read")))
    assert api("POST", "one")[0] == 502 and row(mesh)["status"] == "CREATING"


def test_each_page_of_the_stack_list_is_tried_again_on_its_own(mesh, monkeypatch, clock):
    pages = {None: {"Stacks": [{"StackName": "mesh-load-a"}], "NextToken": "2"}, "2": {"Stacks": [{"StackName": "x"}]}}
    calls = []

    def describe_stacks(NextToken=None):
        calls.append(NextToken)
        if NextToken == "2" and calls.count("2") == 1:
            raise unreachable("closed")
        return pages[NextToken]
    monkeypatch.setattr(mesh.cfn, "describe_stacks", describe_stacks)
    monkeypatch.setattr(handler, "_listed_stacks", {"at": float("-inf"), "stacks": []})
    assert [s["StackName"] for s in handler._all_stacks()] == ["mesh-load-a", "x"] and calls == [None, "2", "2"]
    assert handler._all_stacks() and calls == [None, "2", "2"]  # within LIST_STACKS_SECONDS: no new listing


def changing(status):
    return ClientError({"Error": {"Code": "ValidationError",
                                  "Message": f"Stack [arn:aws:cloudformation:us-west-2:1:stack/x/1] cannot be deleted "
                                             f"while in status {status}"}}, "DeleteStack")


@pytest.mark.parametrize("status", ["UPDATE_IN_PROGRESS", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "CREATE_IN_PROGRESS"])
def test_a_delete_of_a_stack_in_the_middle_of_a_change_is_a_409(mesh, monkeypatch, clock, status):
    ready_service(mesh)
    monkeypatch.setattr(mesh.cfn, "delete_stack", lambda **kw: (_ for _ in ()).throw(changing(status)))
    code, out = api("DELETE", "one")
    assert code == 409 and out["error"] == f"service 'mx-a' is changing ({status}); try again in a minute"
    handler.create_load("mx-a", {"tps": 10})
    code, out = load_api("DELETE")
    assert code == 409 and out["error"] == f"the load test against 'mx-a' is changing ({status}); try again in a minute"


# API Gateway answers 504 at 29 s; the Handler's timeout is 30 s (cdk/lib/service-api/api.ts).
API_GATEWAY_SECONDS, LAMBDA_TIMEOUT_SECONDS = 29, 30


def test_a_request_that_spends_its_whole_cloudformation_budget_still_answers_well_inside_29_s():
    """No attempt starts after the deadline, the last one takes at most its
    connect and read timeouts, then the rest of the request."""
    worst = handler.CFN_DEADLINE_SECONDS + handler.CFN_ATTEMPT_SECONDS + handler.AFTER_CFN_SECONDS
    assert worst <= API_GATEWAY_SECONDS - 5 and worst <= LAMBDA_TIMEOUT_SECONDS - 6


def test_botocore_tries_each_cloudformation_call_once_so_the_deadline_is_ours():
    config = handler.cfn.meta.config
    assert config.retries == {"mode": "standard", "total_max_attempts": 1}
    assert (config.connect_timeout, config.read_timeout) == (handler.CFN_CONNECT_SECONDS, handler.CFN_READ_SECONDS)


@pytest.mark.parametrize("method, body, call", [("DELETE", None, "delete_stack"),
                                                ("PATCH", {"tasks": 2}, "update_stack"),
                                                ("POST", {}, "create_stack")])
def test_a_throttled_call_starts_no_attempt_past_the_request_s_deadline(mesh, monkeypatch, clock, method, body, call):
    if method != "POST":
        ready_service(mesh)
    attempts, start = [], clock[0]

    def always_throttled(**kw):
        attempts.append(clock[0])
        raise throttled()
    monkeypatch.setattr(mesh.cfn, call, always_throttled)
    code, out = api(method, "one", body)
    assert code == 429 and len(attempts) >= 3
    assert max(attempts) - start <= handler.CFN_DEADLINE_SECONDS and clock[0] - start <= handler.CFN_DEADLINE_SECONDS


def test_a_read_and_then_a_write_share_one_deadline(mesh, monkeypatch, clock):
    """DELETE reads the stack and then deletes it: a read that spends most of
    the budget leaves the write only the rest of it, not a budget of its own."""
    ready_service(mesh)
    real, refusals, attempts = mesh.cfn.describe_stacks, [3], []

    def read_after_three_refusals(**kw):
        if refusals[0]:
            refusals[0] -= 1
            raise throttled()
        return real(**kw)

    def delete_throttled(**kw):
        attempts.append(clock[0])
        raise throttled()
    monkeypatch.setattr(mesh.cfn, "describe_stacks", read_after_three_refusals)
    monkeypatch.setattr(mesh.cfn, "delete_stack", delete_throttled)
    start = clock[0]
    assert api("DELETE", "one")[0] == 429
    assert attempts and min(attempts) - start > 1.75 and max(attempts) - start <= handler.CFN_DEADLINE_SECONDS


def test_a_throttled_delete_or_scale_is_tried_again_then_is_a_429_that_changes_nothing(mesh, monkeypatch, clock):
    ready_service(mesh, tasks=1)
    for method, body, call in (("DELETE", None, "delete_stack"), ("PATCH", {"tasks": 2}, "update_stack")):
        real, refusals = getattr(mesh.cfn, call), [2]

        def twice_throttled(*a, real=real, refusals=refusals, **kw):
            if refusals[0]:
                refusals[0] -= 1
                raise throttled()
            return real(*a, **kw)
        monkeypatch.setattr(mesh.cfn, call, lambda **kw: (_ for _ in ()).throw(throttled()))
        code, out = api(method, "one", body)
        assert code == 429 and "try again" in out["error"], method
        assert mesh.cfn.stacks["mesh-svc-mx-a"]["StackStatus"] == "CREATE_COMPLETE" and row(mesh)["status"] == "READY"
        monkeypatch.setattr(mesh.cfn, call, twice_throttled)
        assert api(method, "one", body)[0] == 202, method
        stack_says(mesh, "UPDATE_COMPLETE" if method == "PATCH" else "CREATE_COMPLETE")


def test_any_other_create_error_is_not_retried(mesh, monkeypatch, clock):
    calls = []

    def refuse(**kw):
        calls.append(1)
        raise ClientError({"Error": {"Code": "ValidationError", "Message": "bad"}}, "CreateStack")
    monkeypatch.setattr(mesh.cfn, "create_stack", refuse)
    with pytest.raises(ClientError):
        api("POST", "one")
    assert calls == [1] and row(mesh) is None


# --------------------------------------------------------------------------- load generators' CPU

@pytest.mark.parametrize("task_tps, each", [(100, 256), (500, 256), (2000, 544), (4000, 992), (20000, 2016)])
def test_a_generator_reserves_cpu_in_step_with_its_tps(task_tps, each):
    assert handler._generator_cpu(task_tps) == each
    assert 2 * each + 64 <= 4096


def test_a_load_test_s_generators_reserve_what_their_tps_needs(mesh):
    ready_service(mesh)
    resp = handler.create_load("mx-a", {"tps": 8000})
    body = json.loads(resp["body"])
    params = mesh.cfn.calls[-1][2]
    assert (resp["statusCode"], body["tasks"], body["taskTps"]) == (202, 2, 4000.0)
    assert params["ContainerCpu"] == "992" and body["taskCpu"] == 2048
