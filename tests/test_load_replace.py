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
        self.kept = [p for p in Parameters if p.get("UsePreviousValue")]
        new = {p["ParameterKey"]: p["ParameterValue"] for p in Parameters if "ParameterValue" in p}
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


class FakeEcs:
    def __init__(self, running):
        self.running = running

    def get_paginator(self, op):
        running = self.running

        class P:
            def paginate(self, **kw):
                assert kw["serviceName"] == "service-mx-a-load" and kw["desiredStatus"] == "RUNNING"
                return [{"taskArns": [f"arn:aws:ecs:us-west-2:1:task/c/{t}" for t in running]}]
        return P()


UPDATE = datetime(2026, 11, 19, 17, 0, 10, tzinfo=timezone.utc)


def windows_after(monkeypatch, running, lines):
    fake = FakeLogs([], lines)
    monkeypatch.setattr(handler, "logs", fake)
    monkeypatch.setattr(handler, "ecs", FakeEcs(running))
    monkeypatch.setattr(handler.time, "time", lambda: UPDATE.timestamp() + 120)
    return [w["achievedTps"] for w in handler._windows("mx-a", UPDATE, len(running), replaced=True)], fake


def test_after_a_replace_only_the_generators_ecs_runs_now_count(monkeypatch):
    tps, fake = windows_after(monkeypatch, ["new"], [
        ("app/app/old", line("2026-11-19T17:00:00Z", 50)), ("app/app/old", line("2026-11-19T17:00:30Z", 50)),
        ("app/app/new", line("2026-11-19T17:00:30Z", 120))])
    assert tps == [120.0] and fake.asked[-1][1]["logStreamNames"] == ["app/app/new"]


def test_a_replace_that_only_adds_tasks_counts_the_one_it_kept(monkeypatch):
    # 4000 -> 8000 TPS is one task -> two at the same 4000 each: ECS keeps the first task.
    tps, _ = windows_after(monkeypatch, ["kept", "added"], [
        ("app/app/kept", line("2026-11-19T17:00:30Z", 4000)), ("app/app/added", line("2026-11-19T17:00:30Z", 4000))])
    assert tps == [8000.0]


def test_after_a_replace_before_its_generators_start_there_are_no_windows(monkeypatch):
    assert windows_after(monkeypatch, [], [("app/app/old", line("2026-11-19T17:00:30Z", 50))])[0] == []


def test_a_replace_keeps_the_parameters_this_api_does_not_set(api):
    cfn = FakeCfn("CREATE_COMPLETE")
    PARAMS["ViaEdge"] = "true"
    try:
        api(cfn, {"tps": 120})
    finally:
        del PARAMS["ViaEdge"]
    assert cfn.kept == [{"ParameterKey": "ViaEdge", "UsePreviousValue": True}]


def test_the_edge_proxy_s_name_is_reserved():
    with pytest.raises(handler.BadRequest, match="edge proxy"):
        handler.create_service("edge-proxy", {}, "someone")


class StrictLogs(FakeLogs):
    """FilterLogEvents as AWS answers it: one named stream that doesn't exist fails the whole call."""

    def get_paginator(self, op):
        inner, fake = FakeLogs.get_paginator(self, op), self

        class P:
            def paginate(self, **kw):
                known = {stream for stream, _ in fake.lines}
                if any(name not in known for name in kw.get("logStreamNames", [])):
                    fake.asked.append((op, kw))
                    raise fake.exceptions.ResourceNotFoundException("The specified log stream does not exist.")
                return inner.paginate(**kw)
        return P()


def test_a_generator_that_has_not_logged_yet_leaves_the_others_shown(monkeypatch):
    # A replace that adds a generator: the new task runs, but its stream doesn't exist yet.
    monkeypatch.setattr(handler, "logs", StrictLogs([], [("app/app/kept", line("2026-11-19T17:00:30Z", 4000))]))
    monkeypatch.setattr(handler, "ecs", FakeEcs(["kept", "added"]))
    monkeypatch.setattr(handler.time, "time", lambda: UPDATE.timestamp() + 120)
    assert [w["achievedTps"] for w in handler._windows("mx-a", UPDATE, 2, replaced=True)] == [4000.0]


def test_a_test_whose_service_is_gone_has_no_windows_rather_than_an_error(monkeypatch):
    class GoneEcs:
        exceptions = types.SimpleNamespace(ServiceNotFoundException=type("ServiceNotFound", (Exception,), {}))

        def get_paginator(self, op):
            gone = self.exceptions.ServiceNotFoundException

            class P:
                def paginate(self, **kw):
                    raise gone()
            return P()
    monkeypatch.setattr(handler, "logs", StrictLogs([], [("app/app/old", line("2026-11-19T17:00:30Z", 50))]))
    monkeypatch.setattr(handler, "ecs", GoneEcs())
    monkeypatch.setattr(handler.time, "time", lambda: UPDATE.timestamp() + 120)
    assert handler._windows("mx-a", UPDATE, 1, replaced=True) == []


@pytest.mark.parametrize("status, code", [("UPDATE_IN_PROGRESS", 409), ("UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", 409),
                                          ("UPDATE_COMPLETE", 202), ("CREATE_IN_PROGRESS", 202)])
def test_a_test_mid_replace_is_not_deleted_but_asked_again(monkeypatch, status, code):
    cfn = FakeCfn(status)
    cfn.deleted = []
    cfn.delete_stack = lambda StackName: cfn.deleted.append(StackName)
    monkeypatch.setattr(handler, "cfn", cfn)
    resp = handler.delete_load("mx-a")
    assert resp["statusCode"] == code
    assert cfn.deleted == ([] if code == 409 else ["mesh-load-mx-a"])
    if code == 409:
        assert "try again in a minute" in json.loads(resp["body"])["error"]


def test_a_throttled_load_delete_or_replace_is_a_429(api, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(handler.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(handler.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    cfn = FakeCfn("CREATE_COMPLETE")

    def throttled(**kw):
        raise ClientError({"Error": {"Code": "Throttling", "Message": "Rate exceeded"}}, "UpdateStack")
    cfn.update_stack = cfn.delete_stack = throttled
    monkeypatch.setattr(handler, "cfn", cfn)
    for method, body in (("POST", {"tps": 100}), ("DELETE", None)):  # a replace, then a delete
        resp = handler.handler({"httpMethod": method, "resource": "/load/{target}",
                                "pathParameters": {"target": "mx-a"},
                                "body": json.dumps(body) if body else None}, None)
        assert resp["statusCode"] == 429 and "try again" in json.loads(resp["body"])["error"], method
