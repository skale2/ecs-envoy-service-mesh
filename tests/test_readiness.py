"""A new service is READY, and routed, once one of its tasks is up, without
waiting the ~40 s more its stack takes to finish; a load test is RUNNING once
a generator task runs."""
import io
import os
import sys
from datetime import datetime, timedelta, timezone

from botocore.exceptions import ClientError

for var in ("SERVICE_TEMPLATE_URL", "NLB_SERVICE_TEMPLATE_URL", "ALB_SERVICE_TEMPLATE_URL", "LOAD_TEMPLATE_URL",
            "DEMO_IMAGE", "LOAD_IMAGE", "REGISTRY_TABLE", "CLUSTER", "CLUSTER_ARN", "MESH_DOMAIN", "S3_BUCKET",
            "CLOUDMAP_NAMESPACE_ID", "AWS_REGION", "COMMAND_OUTPUT_BUCKET", "COMMAND_OUTPUT_PREFIX"):
    os.environ.setdefault(var, "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service-api"))
sys.path.insert(0, os.path.join(HERE, "..", "xds-transformer"))
import handler  # noqa: E402
import transformer  # noqa: E402


def row(status, proxy="envoy", port=True):
    item = {"name": {"S": "mx-a"}, "status": {"S": status}, "proxy": {"S": proxy}}
    if port:
        item["port"] = {"N": "8080"}
    return item


def test_a_service_being_created_is_ready_once_a_task_runs_and_the_mesh_routes_it():
    running = {"mx-a": {"desired": 3, "running": 1}}
    assert handler._status(row("CREATING"), {"mx-a": {"desired": 3, "running": 0}}, {"mx-a"}) == "CREATING"
    assert handler._status(row("CREATING"), running) == "CREATING"  # a task, but no route to it yet
    assert handler._status(row("CREATING"), running, {"mx-a"}) == "READY"
    assert handler._status(row("CREATING"), {}, {"mx-a"}) == "CREATING"


def test_only_a_mesh_service_with_a_port_goes_ready_early():
    running = {"mx-a": {"desired": 1, "running": 1}}
    assert handler._status(row("CREATING", proxy="nlb"), running, {"mx-a"}) == "CREATING"  # its stack writes the address
    assert handler._status(row("CREATING", port=False), running, {"mx-a"}) == "CREATING"


def test_other_statuses_are_the_row_s():
    running = {"mx-a": {"desired": 1, "running": 1}}
    for status in ("FAILED", "DELETING", "UPDATING", "READY"):
        assert handler._status(row(status), running, {"mx-a"}) == status


WITH_TASK = b"resources:\n-   cluster_name: x\n    endpoints:\n    -   lb_endpoints:\n        -   endpoint:\n                address:\n                    socket_address: {address: 10.0.0.1, port_value: 8080}\n"
NO_TASK = b"resources:\n-   cluster_name: x\n    endpoints: []\n"


class Shards:
    """S3 holding mesh/xds/services/<name>/eds.yaml for some names: (body, age in seconds)."""

    def __init__(self, shards):
        self.shards, self.read = shards, []

    def get_object(self, Bucket, Key):
        name = Key.split("/")[3]
        self.read.append(name)
        if name not in self.shards:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "no such key"}}, "GetObject")
        body, age = self.shards[name]
        return {"Body": io.BytesIO(body), "LastModified": datetime.now(timezone.utc) - timedelta(seconds=age)}


def test_a_service_is_routed_once_its_endpoints_have_had_time_to_reach_every_caller(monkeypatch):
    monkeypatch.setattr(handler, "s3", Shards({"old": (WITH_TASK, 30), "young": (WITH_TASK, 2), "empty": (NO_TASK, 30)}))
    assert handler._routed(["old", "young", "empty", "unwritten"]) == {"old"}


def test_get_services_reads_the_routing_of_starting_services_only(monkeypatch):
    rows = [row("READY"), {**row("CREATING"), "name": {"S": "mx-new"}}, {**row("CREATING"), "name": {"S": "mx-idle"}}]
    shards = Shards({"mx-new": (WITH_TASK, 30)})
    monkeypatch.setattr(handler, "s3", shards)
    monkeypatch.setattr(handler.ddb, "get_paginator", lambda op: type("P", (), {"paginate": lambda self, **kw: [{"Items": rows}]})())
    monkeypatch.setattr(handler, "_task_counts", lambda names: {"mx-a": {"desired": 1, "running": 1},
                                                                  "mx-new": {"desired": 1, "running": 1}})
    monkeypatch.setattr(handler, "_list_counts", {"at": 0.0, "names": set(), "counts": {}})
    body = __import__("json").loads(handler.list_services()["body"])
    assert {s["name"]: s["status"] for s in body["services"]} == {"mx-a": "READY", "mx-new": "READY", "mx-idle": "CREATING"}
    assert shards.read == ["mx-new"]  # mx-idle has no task running, mx-a is READY already


def test_a_load_test_runs_once_a_generator_task_does():
    assert handler._load_status("CREATE_IN_PROGRESS") == "STARTING"
    assert handler._load_status("CREATE_IN_PROGRESS", running=1) == "RUNNING"
    assert handler._load_status("ROLLBACK_IN_PROGRESS", running=1) == "FAILED"


def service(status, proxy="envoy", address=None):
    return {"status": status, "port": 8080, "proxy": proxy, "address": address}


def generate(monkeypatch, services, endpoints):
    written = {}
    monkeypatch.setattr(transformer.aws_io, "discover_endpoints", lambda ns, names, cluster: {
        n: endpoints.get(n, []) for n in names})
    monkeypatch.setattr(transformer.aws_io, "upload_if_changed",
                        lambda bucket, key, content: written.__setitem__(key, content) or True)
    monkeypatch.setattr(transformer, "publish_shards", lambda *args: None)  # see test_per_service_xds
    transformer.generate_and_upload({n: s for n, s in services.items()
                                     if transformer.routable(s) or transformer.starting(s)})
    clusters = [c["name"] for c in written["mesh/cds.yaml"]["resources"] if c["name"] != "passthrough"]
    endpoint_files = [c["cluster_name"] for c in written["mesh/eds.yaml"]["resources"]]
    return clusters, endpoint_files


TASK = [{"ip": "10.0.0.1", "port": 8080, "az": "us-west-2a"}]


def test_a_starting_service_is_routed_once_cloud_map_lists_a_task(monkeypatch):
    services = {"ready": service("READY"), "new": service("CREATING")}
    assert generate(monkeypatch, services, {"ready": TASK}) == (["ready"], ["ready"])
    assert generate(monkeypatch, services, {"ready": TASK, "new": TASK}) == (["new", "ready"], ["new", "ready"])


def test_a_starting_balanced_service_waits_for_its_stack(monkeypatch):
    services = {"lb": service("CREATING", proxy="nlb")}
    assert generate(monkeypatch, services, {"lb": TASK}) == ([], [])


def test_a_starting_mesh_service_with_an_address_waits_without_failing_the_pass(monkeypatch):
    services = {"ready": service("READY"), "odd": service("CREATING", address="odd.elb.example")}
    assert generate(monkeypatch, services, {"ready": TASK}) == (["ready"], ["ready"])


def test_a_deploying_row_with_no_tasks_gets_no_route(monkeypatch):
    services = {"ready": service("READY"), "new": service("CREATING")}
    written = {}
    monkeypatch.setattr(transformer.aws_io, "discover_endpoints", lambda ns, names, cluster: {n: [] for n in names})
    monkeypatch.setattr(transformer.aws_io, "upload_if_changed",
                        lambda bucket, key, content: written.__setitem__(key, content) or True)
    monkeypatch.setattr(transformer, "publish_shards", lambda *args: None)  # see test_per_service_xds
    transformer.generate_and_upload(services)
    hosts = [h["name"] for h in written["mesh/rds.yaml"]["resources"][0]["virtual_hosts"]]
    clusters = [c["name"] for c in written["mesh/cds.yaml"]["resources"]]
    assert hosts == ["ready", "passthrough"] and clusters == ["ready", "passthrough"]


def test_get_services_reuses_task_counts_for_a_few_seconds(monkeypatch):
    calls = []
    rows = [row("READY")]
    monkeypatch.setattr(handler.ddb, "get_paginator", lambda op: type("P", (), {"paginate": lambda self, **kw: [{"Items": rows}]})())
    monkeypatch.setattr(handler, "_task_counts", lambda names: calls.append(list(names)) or {n: {"desired": 1, "running": 1} for n in names})
    monkeypatch.setattr(handler, "_list_counts", {"at": 0.0, "names": set(), "counts": {}})
    clock = [1000.0]
    monkeypatch.setattr(handler.time, "time", lambda: clock[0])
    handler.list_services(); handler.list_services()
    assert len(calls) == 1
    rows.append({"name": {"S": "mx-b"}, "status": {"S": "CREATING"}, "proxy": {"S": "envoy"}, "port": {"N": "8080"}})
    handler.list_services()  # a new service is counted at once
    clock[0] += handler.LIST_COUNTS_SECONDS + 1
    handler.list_services()
    assert len(calls) == 3


def test_a_row_ecs_has_no_service_for_yet_doesn_t_defeat_the_cache(monkeypatch):
    calls = []
    rows = [row("READY"), {"name": {"S": "mx-new"}, "status": {"S": "CREATING"}, "proxy": {"S": "envoy"}}]
    monkeypatch.setattr(handler.ddb, "get_paginator",
                        lambda op: type("P", (), {"paginate": lambda self, **kw: [{"Items": rows}]})())
    # ECS returns nothing for a service its stack hasn't made yet.
    monkeypatch.setattr(handler, "_task_counts", lambda names: calls.append(1) or {"mx-a": {"desired": 1, "running": 1}})
    monkeypatch.setattr(handler, "_list_counts", {"at": 0.0, "names": set(), "counts": {}})
    for _ in range(5):
        handler.list_services()
    assert len(calls) == 1
