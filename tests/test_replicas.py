"""replicas reads a service's hosts out of the edge proxy's /clusters."""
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


def _call(monkeypatch, row, bodies):
    monkeypatch.setattr(replicas.ddb, "get_item", lambda **kw: {"Item": row} if row else {})
    monkeypatch.setattr(replicas, "_edge_ips", lambda: [str(i) for i in range(len(bodies))])
    monkeypatch.setattr(replicas, "_clusters", lambda ip: bodies[int(ip)])
    resp = replicas.handler({"pathParameters": {"name": "envoy-b"}}, None)
    return resp["statusCode"], json.loads(resp["body"])


def test_the_response_for_a_mesh_service(monkeypatch):
    code, body = _call(monkeypatch, {"name": {"S": "envoy-b"}}, [CLUSTERS, None])
    assert code == 200
    assert body["service"] == "envoy-b" and body["seenBy"] == "edge-proxy"
    assert [r["address"] for r in body["replicas"]] == sorted(ENVOY_B)
    assert sum(r["requests"] for r in body["replicas"]) == 10
    assert body["at"].endswith("Z")


def test_an_unknown_service_is_a_404(monkeypatch):
    assert _call(monkeypatch, None, [CLUSTERS])[0] == 404


def test_a_load_balanced_service_is_a_409(monkeypatch):
    assert _call(monkeypatch, {"name": {"S": "envoy-b"}, "proxy": {"S": "nlb"}}, [CLUSTERS])[0] == 409
