"""replicas reads a service's hosts out of every calling Envoy's /clusters."""
import json
import os
import sys

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("NAMESPACE_ID", "ns-test")
os.environ.setdefault("REGISTRY_TABLE", "registry-test")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service-api"))
import replicas  # noqa: E402

# The envoy-a, envoy-b and passthrough clusters from an edge proxy's /clusters,
# captured after ten requests to envoy-b through the edge.
with open(os.path.join(os.path.dirname(__file__), "fixtures", "edge-clusters.txt")) as f:
    CLUSTERS = f.read()

ENVOY_B = {
    "10.0.23.115:8080": 2,
    "10.0.23.151:8080": 1,
    "10.0.28.95:8080": 1,
    "10.0.44.47:8080": 2,
    "10.0.38.205:8080": 2,
    "10.0.34.239:8080": 2,
}


def test_every_host_of_the_cluster_with_its_request_count():
    hosts = replicas.parse_clusters(CLUSTERS, "envoy-b")
    assert {address: host["requests"] for address, host in hosts.items()} == ENVOY_B
    assert all(host["healthy"] for host in hosts.values())


def test_another_cluster_s_hosts_are_left_out():
    envoy_a = replicas.parse_clusters(CLUSTERS, "envoy-a")
    assert envoy_a and not set(envoy_a) & set(ENVOY_B)
    assert replicas.parse_clusters(CLUSTERS, "envoy") == {}


def test_a_cluster_with_no_hosts_has_no_replicas():
    assert replicas.parse_clusters(CLUSTERS, "passthrough") == {}


def test_any_health_flag_makes_a_host_unhealthy():
    body = CLUSTERS.replace("envoy-b::10.0.28.95:8080::health_flags::healthy",
                            "envoy-b::10.0.28.95:8080::health_flags::/failed_eds_health")
    hosts = replicas.parse_clusters(body, "envoy-b")
    assert hosts["10.0.28.95:8080"]["healthy"] is False
    assert sum(not host["healthy"] for host in hosts.values()) == 1


def test_edge_tasks_views_are_summed_per_replica():
    one = replicas.parse_clusters(CLUSTERS, "envoy-b")
    flagged = {**one, "10.0.23.115:8080": {"requests": 5, "healthy": False}}
    merged = {r["address"]: r for r in replicas.merge([one, flagged])}
    assert merged["10.0.23.115:8080"] == {"address": "10.0.23.115:8080", "requests": 7, "healthy": False}
    assert merged["10.0.23.151:8080"] == {"address": "10.0.23.151:8080", "requests": 2, "healthy": True}
    assert sum(r["requests"] for r in merged.values()) == 2 * sum(ENVOY_B.values()) + 3


def test_every_task_that_called_it_is_read_and_the_edge_proxy_always():
    tasks = [("edge-proxy", "10.0.0.1"), ("envoy-b-load", "10.0.0.2"), ("envoy-a", "10.0.0.3"),
             ("envoy-c", "10.0.0.4"), ("envoy-a", "10.0.0.5")]
    stats = [{}, {"envoy-b": {"requests": 4980}}, {"envoy-b": {"requests": 12}},
             {"envoy-b": {"requests": 0}}, {"envoy-c": {"requests": 7}}]
    assert replicas.viewers(tasks, stats, "envoy-b") == ["10.0.0.1", "10.0.0.2", "10.0.0.3"]


def test_a_load_test_s_requests_count_beside_the_edge_proxy_s():
    # A load generator's Envoy calls the service directly, never through the edge.
    load = CLUSTERS.replace("envoy-b::10.0.23.115:8080::rq_total::2", "envoy-b::10.0.23.115:8080::rq_total::4980")
    merged = {r["address"]: r["requests"] for r in replicas.merge(
        replicas.parse_clusters(body, "envoy-b") for body in (CLUSTERS, load))}
    assert merged["10.0.23.115:8080"] == 2 + 4980
    assert sum(merged.values()) == 2 * sum(ENVOY_B.values()) - 2 + 4980


def _call(monkeypatch, row, bodies):
    monkeypatch.setattr(replicas.ddb, "get_item", lambda **kw: {"Item": row} if row else {})
    monkeypatch.setattr(replicas, "_viewer_ips", lambda name: [str(i) for i in range(len(bodies))])
    monkeypatch.setattr(replicas, "_clusters", lambda ip: bodies[int(ip)])
    resp = replicas.handler({"pathParameters": {"name": "envoy-b"}}, None)
    return resp["statusCode"], json.loads(resp["body"])


def test_the_response_for_a_mesh_service(monkeypatch):
    code, body = _call(monkeypatch, {"name": {"S": "envoy-b"}}, [CLUSTERS, None])
    assert code == 200
    assert body["service"] == "envoy-b" and body["seenBy"] == "every caller"
    assert [r["address"] for r in body["replicas"]] == sorted(ENVOY_B)
    assert sum(r["requests"] for r in body["replicas"]) == 10
    assert body["at"].endswith("Z")


def test_an_unknown_service_is_a_404(monkeypatch):
    assert _call(monkeypatch, None, [CLUSTERS])[0] == 404


def test_no_answer_from_any_envoy_is_a_503(monkeypatch):
    assert _call(monkeypatch, {"name": {"S": "envoy-b"}}, [None, None])[0] == 503


def test_a_load_balanced_service_is_a_409(monkeypatch):
    assert _call(monkeypatch, {"name": {"S": "envoy-b"}, "proxy": {"S": "nlb"}}, [CLUSTERS])[0] == 409


def _graph(monkeypatch):
    graph = replicas._graph()
    monkeypatch.setattr(graph, "_tasks_seen", None)
    monkeypatch.setattr(graph, "_counters_seen", None)
    monkeypatch.setattr(graph, "_counters_at", 0.0)
    return graph


def test_cloud_map_throttling_backs_off_and_retries():
    retries = replicas._graph().sd.meta.config.retries
    # botocore counts the first try too: max_attempts 8 is 9 in all.
    assert retries["mode"] == "adaptive" and retries["total_max_attempts"] == 9


def test_two_calls_within_a_few_seconds_list_cloud_map_once(monkeypatch):
    graph, calls, now = _graph(monkeypatch), [], [1000.0]
    monkeypatch.setattr(graph.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(graph, "_list_tasks", lambda: calls.append(1) or [("envoy-b", "10.0.0.9")])
    assert graph._tasks() == graph._tasks() == [("envoy-b", "10.0.0.9")]
    assert len(calls) == 1
    now[0] += graph.TASKS_TTL + 1
    graph._tasks()
    assert len(calls) == 2


def test_the_last_graph_s_counters_stand_in_for_reading_every_task(monkeypatch):
    graph = _graph(monkeypatch)
    tasks = [("edge-proxy", "10.0.0.1"), ("envoy-b-load", "10.0.0.2"), ("envoy-a", "10.0.0.3")]
    monkeypatch.setattr(graph, "_tasks", lambda: tasks)
    monkeypatch.setattr(graph, "_stats", lambda ip: (_ for _ in ()).throw(AssertionError("read " + ip)))
    monkeypatch.setattr(graph, "_counters_seen", [
        {"source": "envoy-b-load", "task": "10.0.0.2", "target": "envoy-b", "requests": 4980},
        {"source": "envoy-a", "task": "10.0.0.3", "target": "envoy-c", "requests": 12}])
    monkeypatch.setattr(graph, "_counters_at", graph.time.monotonic())
    assert replicas._viewer_ips("envoy-b") == ["10.0.0.1", "10.0.0.2"]


class FakeSd:
    """Cloud Map's lookup API, as graph calls it."""

    def __init__(self, ips, calls, during=None):
        self.ips, self.calls, self.during = ips, calls, during

    def get_namespace(self, Id):
        self.calls.append("get_namespace")
        return {"Namespace": {"Name": "demo.mesh"}}

    def discover_instances(self, NamespaceName, ServiceName, HealthStatus, MaxResults):
        assert NamespaceName == "demo.mesh" and HealthStatus == "ALL"
        self.calls.append("discover_instances")
        if self.during:
            self.during()
        ip = self.ips.get(ServiceName)
        return {"Instances": [{"InstanceId": "t", "Attributes": {"AWS_INSTANCE_IPV4": ip}}] if ip else []}


def test_back_to_back_replicas_requests_list_cloud_map_once(monkeypatch):
    graph, calls, now = _graph(monkeypatch), [], [1000.0]
    services = [{"Name": "edge-proxy", "Id": "srv-edge"}, {"Name": "envoy-b", "Id": "srv-b"}]

    def paginate(operation, key, **kwargs):
        calls.append(operation)
        assert operation == "list_services"
        return iter(services)

    monkeypatch.setattr(graph.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(graph, "_paginate", paginate)
    monkeypatch.setattr(graph, "_namespace_name", None)
    monkeypatch.setattr(graph, "sd", FakeSd({"edge-proxy": "10.0.0.1", "envoy-b": "10.0.0.2"}, calls))
    monkeypatch.setattr(graph, "_stats", lambda ip: {})
    monkeypatch.setattr(replicas.ddb, "get_item", lambda **kw: {"Item": {"name": {"S": "envoy-b"}}})
    monkeypatch.setattr(replicas, "_clusters", lambda ip: CLUSTERS)
    request = {"pathParameters": {"name": "envoy-b"}}
    assert [replicas.handler(request, None)["statusCode"] for _ in range(2)] == [200, 200]
    assert calls.count("list_services") == 1 and calls.count("discover_instances") == 2
    now[0] += graph.TASKS_TTL + 1
    replicas.handler(request, None)
    assert calls.count("list_services") == 2 and calls.count("discover_instances") == 4
    assert calls.count("get_namespace") == 1  # the name never changes


def test_cloud_map_is_listed_a_few_services_at_a_time(monkeypatch):
    import threading
    import time
    graph, lock, live, peak = _graph(monkeypatch), threading.Lock(), [0], [0]
    services = [{"Name": f"svc-{i}", "Id": f"srv-{i}"} for i in range(40)]

    def lookup():
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.01)
        with lock:
            live[0] -= 1

    monkeypatch.setattr(graph, "_paginate", lambda operation, key, **kwargs: iter(services))
    monkeypatch.setattr(graph, "_namespace_name", None)
    monkeypatch.setattr(graph, "sd", FakeSd({}, [], during=lookup))
    graph._list_tasks()
    assert 1 < peak[0] <= 8
