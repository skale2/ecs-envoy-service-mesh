"""POST /load on a running test replaces it in place, and GET shows only the
new generators' results."""
import json
import os
import sys
import types
from datetime import datetime, timezone

import pytest
from botocore.exceptions import ClientError

for var in ("SERVICE_TEMPLATE_URL", "NLB_SERVICE_TEMPLATE_URL", "ALB_SERVICE_TEMPLATE_URL", "LOAD_TEMPLATE_URL",
            "DEMO_IMAGE", "LOAD_IMAGE", "REGISTRY_TABLE", "CLUSTER", "MESH_DOMAIN", "COMMAND_OUTPUT_BUCKET",
            "COMMAND_OUTPUT_PREFIX"):
    os.environ.setdefault(var, "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service-api"))
import handler  # noqa: E402

PARAMS = {"Tps": "50", "Tasks": "1", "TaskTps": "50.0", "DelayMs": "0", "ResponseBytes": "0", "RequestBytes": "0",
          "Path": "/", "ContainerCpu": "256"}


class FakeCfn:
    exceptions = types.SimpleNamespace(AlreadyExistsException=type("AlreadyExists", (Exception,), {}),
                                       ClientError=ClientError)

    def __init__(self, status, exists=True):
        self.status, self.exists, self.updates, self.creates = status, exists, [], []

    def create_stack(self, StackName, TemplateURL, Parameters, OnFailure):
        if self.exists:
            raise self.exceptions.AlreadyExistsException()
        self.creates.append(Parameters)
        return {"StackId": "id"}

    def describe_stacks(self, StackName):
        return {"Stacks": [{"StackId": "arn:stack/mesh-load-mx-a/1", "StackStatus": self.status,
                            "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in PARAMS.items()]}]}

    def update_stack(self, StackName, TemplateURL, Parameters):
        new = {p["ParameterKey"]: p["ParameterValue"] for p in Parameters}
        if all(PARAMS.get(k, v) == v for k, v in new.items() if k in PARAMS):
            raise ClientError({"Error": {"Code": "ValidationError", "Message": "No updates are to be performed."}},
                              "UpdateStack")
        self.updates.append((StackName, new))


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(handler, "_registry_row", lambda name: {
        "name": {"S": name}, "status": {"S": "READY"}, "port": {"N": "8080"}, "proxy": {"S": "envoy"}})
    monkeypatch.setattr(handler, "_task_counts", lambda names: {n: {"desired": 1, "running": 1} for n in names})

    def post(cfn, body):
        monkeypatch.setattr(handler, "cfn", cfn)
        resp = handler.create_load("mx-a", body)
        return resp["statusCode"], json.loads(resp["body"])
    return post


def test_a_running_test_is_replaced_with_the_new_settings(api):
    cfn = FakeCfn("CREATE_COMPLETE")
    code, body = api(cfn, {"tps": 120, "path": "/"})
    assert code == 202 and body["status"] == "REPLACING"
    assert body["previous"] == {"tps": 50, "tasks": 1, "delayMs": 0, "responseBytes": 0, "requestBytes": 0, "path": "/"}
    assert (body["tps"], body["tasks"], body["service"]) == (120, 1, "mx-a-load")
    stack, params = cfn.updates[0]
    assert stack == "arn:stack/mesh-load-mx-a/1" and params["Tps"] == "120" and params["TaskTps"] == "120.0"


@pytest.mark.parametrize("status", ["UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"])
def test_a_test_updated_before_can_be_replaced_again(api, status):
    assert api(FakeCfn(status), {"tps": 120})[0] == 202


@pytest.mark.parametrize("status", ["CREATE_IN_PROGRESS", "UPDATE_IN_PROGRESS", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS",
                                    "UPDATE_ROLLBACK_IN_PROGRESS", "DELETE_IN_PROGRESS"])
def test_a_test_in_the_middle_of_a_change_says_try_again(api, status):
    code, body = api(FakeCfn(status), {"tps": 120})
    assert code == 409 and "try again in a minute" in body["error"]


@pytest.mark.parametrize("status", ["ROLLBACK_COMPLETE", "CREATE_FAILED", "UPDATE_ROLLBACK_FAILED"])
def test_a_failed_test_has_to_be_deleted_first(api, status):
    code, body = api(FakeCfn(status), {"tps": 120})
    assert code == 409 and "delete it" in body["error"]


def test_the_same_settings_change_nothing(api):
    cfn = FakeCfn("CREATE_COMPLETE")
    code, body = api(cfn, {"tps": 50})
    assert code == 200 and body["status"] == "UNCHANGED" and cfn.updates == []


def test_no_running_test_is_created_as_before(api):
    cfn = FakeCfn("CREATE_COMPLETE", exists=False)
    code, body = api(cfn, {"tps": 120})
    assert code == 202 and body["status"] == "STARTING" and len(cfn.creates) == 1


class FakeLogs:
    exceptions = types.SimpleNamespace(ResourceNotFoundException=type("NotFound", (Exception,), {}))

    def __init__(self, streams, lines):
        self.streams, self.lines, self.asked = streams, lines, []

    def get_paginator(self, op):
        fake = self

        class P:
            def paginate(self, **kw):
                fake.asked.append((op, kw))
                if op == "describe_log_streams":
                    return [{"logStreams": [{"logStreamName": n, "creationTime": t} for n, t in fake.streams]}]
                names = kw.get("logStreamNames")
                return [{"events": [{"message": json.dumps(line)} for stream, line in fake.lines
                                    if names is None or stream in names]}]
        return P()


def line(start, qps):
    return {"StartTime": start, "ActualDuration": 30e9, "ActualQPS": qps, "RetCodes": {"200": int(qps * 30)},
            "Count": int(qps * 30), "Percentiles": [], "Buckets": []}


def test_after_a_replace_only_the_new_generators_count(monkeypatch):
    update = datetime(2026, 11, 19, 17, 0, 10, tzinfo=timezone.utc)
    old, new = "app/app/old", "app/app/new"
    fake = FakeLogs([(old, update.timestamp() * 1000 - 600000), (new, update.timestamp() * 1000 + 20000)],
                    [(old, line("2026-11-19T17:00:00Z", 50)), (old, line("2026-11-19T17:00:30Z", 50)),
                     (new, line("2026-11-19T17:00:30Z", 120))])
    monkeypatch.setattr(handler, "logs", fake)
    monkeypatch.setattr(handler.time, "time", lambda: update.timestamp() + 120)
    windows = handler._windows("mx-a", update, 1, replaced=True)
    assert [w["achievedTps"] for w in windows] == [120.0]
    assert fake.asked[-1][1]["logStreamNames"] == [new]


def test_after_a_replace_before_its_generators_start_there_are_no_windows(monkeypatch):
    update = datetime(2026, 11, 19, 17, 0, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(handler, "logs", FakeLogs([("app/app/old", 0)], [("app/app/old", line("2026-11-19T17:00:30Z", 50))]))
    assert handler._windows("mx-a", update, 1, replaced=True) == []


def test_the_edge_proxy_s_name_is_reserved():
    with pytest.raises(handler.BadRequest, match="edge proxy"):
        handler.create_service("edge-proxy", {}, "someone")
