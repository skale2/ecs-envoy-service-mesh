"""The transformer writes one status snapshot a pass, and GET /services and
friends read it instead of asking ECS per request."""
import gzip
import io
import json
import os
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

for var in ("SERVICE_TEMPLATE_URL", "NLB_SERVICE_TEMPLATE_URL", "ALB_SERVICE_TEMPLATE_URL", "LOAD_TEMPLATE_URL",
            "DEMO_IMAGE", "LOAD_IMAGE", "REGISTRY_TABLE", "CLUSTER", "CLUSTER_ARN", "MESH_DOMAIN", "S3_BUCKET",
            "CLOUDMAP_NAMESPACE_ID", "AWS_REGION", "COMMAND_OUTPUT_BUCKET", "COMMAND_OUTPUT_PREFIX"):
    os.environ.setdefault(var, "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service-api"))
sys.path.insert(0, os.path.join(HERE, "..", "xds-transformer"))
import aws_io  # noqa: E402
import handler  # noqa: E402
import status_snapshot  # noqa: E402

THROTTLE = ClientError({"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}}, "DescribeServices")


# --------------------------------------------------------------------------- the writer

class FakeEcs:
    """ListServices and DescribeServices for services named service-<name>."""

    def __init__(self, names, fail=None):
        self.names, self.fail, self.describes = names, fail, []

    def get_paginator(self, op):
        assert op == "list_services"
        arns = [f"arn:aws:ecs:us-west-2:1:service/mesh/service-{n}" for n in self.names]
        return types.SimpleNamespace(paginate=lambda **kw: [{"serviceArns": arns}])

    def describe_services(self, cluster, services):
        assert len(services) <= 10, "ECS takes ten services a call"
        if self.fail:
            raise self.fail
        self.describes.append(services)
        return {"services": [{"serviceName": arn.rsplit("/", 1)[1], "desiredCount": 3, "runningCount": 2,
                              "pendingCount": 1, "deployments": [{"status": "PRIMARY", "rolloutState": "IN_PROGRESS"}]}
                             for arn in services]}


@pytest.fixture
def writer(monkeypatch):
    puts, clock = [], [1000.0]
    monkeypatch.setattr(status_snapshot.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(status_snapshot, "_counts", {"sweptAt": float("-inf"), "at": None, "ecs": {}})
    monkeypatch.setattr(aws_io, "put_if_changed", lambda bucket, key, body, etags: puts.append((key, body)) or True)

    def write(ecs, endpoints=None, eds=None):
        monkeypatch.setattr(aws_io, "ecs", ecs)
        status_snapshot.write("b", "cluster", endpoints or {}, eds or {})
        return json.loads(gzip.decompress(puts[-1][1]))
    write.clock, write.puts = clock, puts
    return write


def test_every_ecs_service_is_counted_ten_to_a_call(writer):
    names = [f"s{i}" for i in range(23)]
    ecs = FakeEcs(names)
    snap = writer(ecs)
    assert sorted(len(b) for b in ecs.describes) == [3, 10, 10]
    assert snap["ecs"]["s7"] == {"desired": 3, "running": 2, "pending": 1, "rollout": "IN_PROGRESS", "deployments": 1}
    assert writer.puts[-1][0] == "mesh/status/services.json.gz" and snap["countsAt"] == snap["at"]


def test_ecs_is_asked_at_most_every_two_seconds_and_the_snapshot_is_written_every_pass(writer):
    ecs = FakeEcs(["a"])
    first = writer(ecs)
    writer.clock[0] += 1
    second = writer(ecs)
    assert len(ecs.describes) == 1 and len(writer.puts) == 2 and second["countsAt"] == first["countsAt"]
    writer.clock[0] += 2
    writer(ecs)
    assert len(ecs.describes) == 2


def test_a_throttled_sweep_keeps_the_last_counts_and_their_time(writer):
    first = writer(FakeEcs(["a"]))
    writer.clock[0] += 5
    second = writer(FakeEcs(["a"], fail=THROTTLE))
    assert second["ecs"] == first["ecs"] and second["countsAt"] == first["countsAt"] and second["at"] >= first["at"]


def test_a_failed_write_does_not_fail_the_pass(writer, monkeypatch):
    def refuse(*args):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")
    monkeypatch.setattr(aws_io, "ecs", FakeEcs(["a"]))
    monkeypatch.setattr(aws_io, "put_if_changed", refuse)
    status_snapshot.write("b", "cluster", {}, {})  # no exception


def test_routing_says_how_many_tasks_each_service_has_and_when_the_files_took_them(writer):
    at = datetime(2026, 11, 25, 5, 0, tzinfo=timezone.utc)
    snap = writer(FakeEcs([]), endpoints={"a": [{}, {}], "b": [{}]}, eds={"a": at})
    assert snap["routing"] == {"a": {"endpoints": 2, "edsAt": at.isoformat()}}


# --------------------------------------------------------------------------- the readers

def row(name, status="READY"):
    return {"name": {"S": name}, "status": {"S": status}, "proxy": {"S": "envoy"}, "port": {"N": "8080"}}


class Bucket:
    """S3 holding the status snapshot only."""

    def __init__(self, snapshot):
        self.snapshot, self.reads = snapshot, 0

    def get_object(self, Bucket, Key):
        assert Key == "mesh/status/services.json.gz", f"read {Key}"
        self.reads += 1
        if self.snapshot is None:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(gzip.compress(json.dumps(self.snapshot).encode()))}


def snapshot(age=1, counts_age=None, routed_age=30):
    now = datetime.now(timezone.utc)
    return {"at": (now - timedelta(seconds=age)).isoformat(),
            "countsAt": (now - timedelta(seconds=age if counts_age is None else counts_age)).isoformat(),
            "ecs": {"web": {"desired": 3, "running": 3}, "new": {"desired": 1, "running": 1},
                    "idle": {"desired": 1, "running": 0}, "web-load": {"desired": 2, "running": 2}},
            "routing": {"web": {"endpoints": 3, "edsAt": (now - timedelta(seconds=300)).isoformat()},
                        "new": {"endpoints": 1, "edsAt": (now - timedelta(seconds=routed_age)).isoformat()}}}


@pytest.fixture
def api(monkeypatch):
    rows = [row("web"), row("new", "CREATING"), row("idle", "CREATING")]
    monkeypatch.setattr(handler, "XDS_BUCKET", "xds")
    monkeypatch.setattr(handler.ddb, "get_paginator",
                        lambda op: types.SimpleNamespace(paginate=lambda **kw: [{"Items": rows}]))
    monkeypatch.setattr(handler, "_list_counts", {"at": 0.0, "names": set(), "counts": {}})
    asked = []

    def use(snap, ecs=None):
        monkeypatch.setattr(handler, "s3", Bucket(snap))
        monkeypatch.setattr(handler, "_task_counts", lambda names: asked.append(names) or (ecs(names) if ecs else {
            "web": {"desired": 3, "running": 3}, "new": {"desired": 1, "running": 1}}))
        body = json.loads(handler.list_services()["body"])
        return {s["name"]: (s["status"], s["tasks"]) for s in body["services"]}, body.get("stale", False)
    use.asked = asked
    return use


def test_get_services_reads_counts_and_routing_from_a_current_snapshot_without_asking_ecs(api):
    services, stale = api(snapshot())
    assert api.asked == [] and not stale
    assert services == {"web": ("READY", {"desired": 3, "running": 3}), "new": ("READY", {"desired": 1, "running": 1}),
                        "idle": ("CREATING", {"desired": 1, "running": 0})}


def test_a_new_service_is_ready_only_once_its_endpoints_have_had_time_to_reach_every_caller(api):
    assert api(snapshot(routed_age=2))[0]["new"][0] == "CREATING"
    assert api(snapshot(routed_age=6))[0]["new"][0] == "READY"


def test_with_no_snapshot_or_an_old_one_get_services_asks_ecs_and_routes_nothing_early(api):
    for snap in (None, snapshot(age=120), snapshot(counts_age=120)):
        api.asked.clear()
        handler._list_counts.update(at=0.0, names=set(), counts={})  # the fallback's own 3 s cache
        services, stale = api(snap)
        # Counts from ECS; the starting service waits for its stack to make its row READY.
        assert api.asked and not stale and services["new"] == ("CREATING", {"desired": 1, "running": 1})


def test_stale_is_an_extra_field_only_when_stale(api, monkeypatch):
    api(snapshot())
    assert set(json.loads(handler.list_services()["body"])) == {"count", "services"}  # the answer as before

    def throttled(names):
        raise THROTTLE
    api(snapshot(age=120), ecs=throttled)
    assert set(json.loads(handler.list_services()["body"])) == {"count", "services", "stale"}


def test_when_ecs_throttles_the_fallback_the_last_snapshot_answers_marked_stale(api):
    def throttled(names):
        raise THROTTLE
    services, stale = api(snapshot(age=120), ecs=throttled)
    assert stale and services["web"] == ("READY", {"desired": 3, "running": 3})


def test_with_no_snapshot_at_all_a_throttle_is_still_an_error(api):
    def throttled(names):
        raise THROTTLE
    with pytest.raises(ClientError):
        api(None, ecs=throttled)


def test_get_service_and_a_load_test_s_generators_read_the_snapshot_too(monkeypatch):
    monkeypatch.setattr(handler, "XDS_BUCKET", "xds")
    monkeypatch.setattr(handler, "s3", Bucket(snapshot()))
    monkeypatch.setattr(handler, "_task_counts", lambda names: pytest.fail(f"asked ECS for {names}"))
    monkeypatch.setattr(handler, "_registry_row", lambda name: row("new", "CREATING"))
    body = json.loads(handler.get_service("new")["body"])
    assert body["status"] == "READY" and body["tasks"] == {"desired": 1, "running": 1}
    assert handler._running("web-load") == 2
