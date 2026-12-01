"""Per-service files: each proxy gets four files of its own,
mesh/services/<proxy>/{eds,cds,lds,rds}.yaml, with only the services it calls."""
import pytest
import yaml

from test_per_service_xds import MESH, TASKS, XDS, FakeS3, service, task  # sets up the path and environment

import aws_io  # noqa: E402
import envoy_config  # noqa: E402
import transformer  # noqa: E402

OWN = "mesh/services"
FOUR = ("eds.yaml", "cds.yaml", "lds.yaml", "rds.yaml")


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(aws_io, "s3", fake)
    return fake


@pytest.fixture(autouse=True)
def slept(monkeypatch):
    """Sleeps recorded rather than slept, and the transformer writing per-service files."""
    sleeps = []
    monkeypatch.setattr(transformer.time, "sleep", sleeps.append)
    monkeypatch.setattr(transformer, "_last_publish", [float("-inf")])
    monkeypatch.setattr(transformer, "_written_at", {})
    monkeypatch.setattr(transformer, "_built", {})
    monkeypatch.setattr(transformer, "PER_SERVICE", True)
    monkeypatch.setattr(transformer.status_snapshot, "write", lambda *args: None)
    return sleeps


def run(monkeypatch, s3, services=MESH, tasks=TASKS, generators=()):
    monkeypatch.setattr(transformer.aws_io, "discover_endpoints",
                        lambda ns, names, cluster: {n: tasks.get(n, []) for n in names})
    monkeypatch.setattr(transformer.aws_io, "namespace_names", lambda ns: sorted(services) + list(generators))
    s3.calls.clear()
    transformer.generate_and_upload(services)


def files(s3, proxy):
    return {name: s3.objects.get(f"{OWN}/{proxy}/{name}") for name in FOUR}


def clusters(body):
    return [c["name"] for c in yaml.safe_load(body)["resources"]]


def hosts(body):
    return [h["name"] for h in yaml.safe_load(body)["resources"][0]["virtual_hosts"]]


def proxies(s3):
    return sorted({k.split("/")[2] for k in s3.objects if k.startswith(OWN + "/")})


def own_puts(s3):
    return [k for k in s3.ops("put") if k.startswith(OWN + "/")]


# --------------------------------------------------------------------------- the transformer

def test_a_service_that_says_nothing_gets_the_mesh_wide_files_byte_for_byte(s3, monkeypatch):
    mesh = {**MESH, "lb": service(proxy="nlb", address="lb.example"), "x": {**service(), "port": 9000}}
    run(monkeypatch, s3, mesh, {**TASKS, "x": [task("10.0.0.6")]})
    for proxy in ("a", "b", "c", "x"):
        assert files(s3, proxy) == {name: s3.objects[f"mesh/{name}"] for name in FOUR}, proxy
    assert proxies(s3) == ["a", "b", "c", "edge-proxy", "x"]  # an nlb or alb service has no sidecar


def test_a_service_that_says_what_it_calls_gets_those_itself_and_passthrough(s3, monkeypatch):
    run(monkeypatch, s3, {**MESH, "a": service(["b", "not-yet"])})
    a = files(s3, "a")
    assert clusters(a["cds.yaml"]) == ["a", "b", "passthrough"]
    assert hosts(a["rds.yaml"]) == ["a", "b", "passthrough"]
    assert [x["cluster_name"] for x in yaml.safe_load(a["eds.yaml"])["resources"]] == ["a", "b"]
    assert a["lds.yaml"] == s3.objects["mesh/lds.yaml"]
    assert files(s3, "b") == {name: s3.objects[f"mesh/{name}"] for name in FOUR}  # b says nothing


def test_a_service_that_says_it_calls_nothing_gets_itself_and_passthrough(s3, monkeypatch):
    run(monkeypatch, s3, {**MESH, "a": service([])})
    assert clusters(files(s3, "a")["cds.yaml"]) == ["a", "passthrough"]


def test_a_service_on_a_port_the_edge_doesn_t_serve_is_in_every_scope(s3, monkeypatch):
    run(monkeypatch, s3, {**MESH, "a": service(["b"]), "x": {**service(), "port": 9000}}, {**TASKS, "x": [task("10.0.0.6")]})
    assert clusters(files(s3, "a")["cds.yaml"]) == ["a", "b", "x", "passthrough"]


def test_a_load_generator_gets_its_target_alone(s3, monkeypatch):
    run(monkeypatch, s3, {**MESH, "lb": service(proxy="alb", address="lb.example")},
        generators=["b-load", "lb-load", "gone-load"])
    assert clusters(files(s3, "b-load")["cds.yaml"]) == ["b", "passthrough"]
    assert hosts(files(s3, "b-load")["rds.yaml"]) == ["b", "passthrough"]
    assert clusters(files(s3, "lb-load")["cds.yaml"]) == ["lb", "passthrough"]
    assert yaml.safe_load(files(s3, "lb-load")["eds.yaml"])["resources"] == []
    assert "gone-load" not in proxies(s3)


def test_a_load_generator_of_a_service_still_starting_gets_its_cluster_empty(s3, monkeypatch):
    mesh = {**MESH, "new": {**service(), "status": "CREATING"}}
    run(monkeypatch, s3, mesh, generators=["new-load"])
    assert "new" not in clusters(s3.objects["mesh/cds.yaml"])  # not routed until a task is up
    gen = files(s3, "new-load")
    assert clusters(gen["cds.yaml"]) == ["new", "passthrough"]
    assert yaml.safe_load(gen["eds.yaml"])["resources"] == [
        {"@type": envoy_config.LOAD_ASSIGNMENT, "cluster_name": "new", "endpoints": []}]  # present, and empty: a 503
    run(monkeypatch, s3, mesh, {**TASKS, "new": [task("10.0.0.9")]}, generators=["new-load"])
    assert yaml.safe_load(files(s3, "new-load")["eds.yaml"])["resources"][0]["endpoints"] != []


def test_the_edge_proxy_gets_the_whole_mesh(s3, monkeypatch):
    run(monkeypatch, s3, {**MESH, "a": service(["b"])}, generators=["b-load"])
    assert files(s3, "edge-proxy") == {name: s3.objects[f"mesh/{name}"] for name in FOUR}


def test_a_change_to_one_service_rewrites_only_the_files_that_include_it(s3, monkeypatch):
    mesh = {**MESH, "a": service(["b"])}
    run(monkeypatch, s3, mesh, generators=["b-load", "c-load"])
    run(monkeypatch, s3, mesh, {**TASKS, "c": TASKS["c"] + [task("10.0.0.8")]}, generators=["b-load", "c-load"])
    assert sorted(own_puts(s3)) == sorted(f"{OWN}/{p}/eds.yaml" for p in ("b", "c", "c-load", "edge-proxy"))
    assert "mesh/eds.yaml" in s3.ops("put") and f"{XDS}/services/c/eds.yaml" in s3.ops("put")  # and the mesh-wide


def test_an_unchanged_pass_writes_nothing(s3, monkeypatch):
    run(monkeypatch, s3, {**MESH, "a": service(["b"])}, generators=["b-load"])
    run(monkeypatch, s3, {**MESH, "a": service(["b"])}, generators=["b-load"])
    assert s3.ops("put") == [] and s3.ops("delete") == []


def test_a_scope_whose_services_are_as_they_were_is_not_built_again(s3, monkeypatch):
    mesh = {**MESH, "a": service(["b"])}
    run(monkeypatch, s3, mesh, generators=["b-load", "c-load"])
    before = {scope: id(built) for scope, (_, built) in transformer._built.items()}
    run(monkeypatch, s3, mesh, {**TASKS, "c": [task("10.0.0.8")]}, generators=["b-load", "c-load"])
    rebuilt = sorted(scope for scope, (_, built) in transformer._built.items() if before.get(scope) != id(built))
    assert rebuilt == [("a", "b", "c"), ("c",)]  # the whole mesh, and c-load's; not a's (a, b), nor b-load's
    assert sorted(own_puts(s3)) == sorted(f"{OWN}/{p}/eds.yaml" for p in ("b", "c", "c-load", "edge-proxy"))
    run(monkeypatch, s3, {**mesh, "lb": service(proxy="alb", address="lb.example")}, {**TASKS, "c": [task("10.0.0.8")]},
        generators=["b-load", "c-load"])
    assert "lb" in clusters(files(s3, "b")["cds.yaml"]) and "lb" not in clusters(files(s3, "a")["cds.yaml"])


def test_endpoints_go_up_before_clusters_and_clusters_before_routes(s3, monkeypatch):
    run(monkeypatch, s3)
    run(monkeypatch, s3, {**MESH, "d": service()}, {**TASKS, "d": [task("10.0.0.4")]})
    kinds = [k.rsplit("/", 1)[1] for k in own_puts(s3)]
    assert kinds == sorted(kinds, key=["eds.yaml", "cds.yaml", "lds.yaml", "rds.yaml"].index)
    assert kinds.index("rds.yaml") > kinds.index("cds.yaml") > kinds.index("eds.yaml")
    assert sorted(own_puts(s3)[:5]) == [f"{OWN}/{p}/eds.yaml" for p in ("a", "b", "c", "d", "edge-proxy")]


def test_a_deleted_service_s_files_go_and_its_callers_lose_it(s3, monkeypatch):
    run(monkeypatch, s3, generators=["c-load"])
    run(monkeypatch, s3, {"a": service(), "b": service()}, generators=["c-load"])
    assert sorted(s3.ops("delete")) == sorted([f"{OWN}/c/{n}" for n in FOUR] + [f"{OWN}/c-load/{n}" for n in FOUR]
                                              + [f"{XDS}/services/c/cluster.yaml", f"{XDS}/services/c/eds.yaml",
                                                 f"{XDS}/manifests/c-load.json.gz"])
    assert proxies(s3) == ["a", "b", "edge-proxy"] and clusters(files(s3, "a")["cds.yaml"]) == ["a", "b", "passthrough"]


def test_turned_off_the_transformer_removes_every_proxy_s_files(s3, monkeypatch):
    run(monkeypatch, s3, generators=["b-load"])
    monkeypatch.setattr(transformer, "PER_SERVICE", False)
    run(monkeypatch, s3, generators=["b-load"])
    assert proxies(s3) == [] and own_puts(s3) == []
    assert s3.objects["mesh/cds.yaml"] and f"{XDS}/manifest.json.gz" in s3.objects  # what the proxies fall back to


def test_the_mesh_wide_files_and_shards_are_the_same_with_per_service_files_or_without(s3, monkeypatch):
    mesh = {**MESH, "a": service(["b"]), "lb": service(proxy="nlb", address="lb.example")}
    run(monkeypatch, s3, mesh, generators=["b-load"])
    on = {k: v for k, v in s3.objects.items() if not k.startswith(OWN + "/")}
    monkeypatch.setattr(transformer, "PER_SERVICE", False)
    s3.objects.clear()
    run(monkeypatch, s3, mesh, generators=["b-load"])
    assert s3.objects == on


def test_a_failed_write_of_these_files_still_lets_the_shards_through(s3, monkeypatch):
    run(monkeypatch, s3)
    monkeypatch.setattr(transformer, "publish_proxy_files", lambda *args: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        run(monkeypatch, s3, tasks={**TASKS, "b": []})
    assert f"{XDS}/services/b/eds.yaml" in s3.ops("put") and f"{XDS}/manifest.json.gz" in s3.ops("put")


def test_no_file_is_written_twice_in_a_second(s3, monkeypatch, slept):
    clock = [100.0]
    monkeypatch.setattr(transformer.time, "monotonic", lambda: clock[0])
    run(monkeypatch, s3)
    clock[0] += 5
    run(monkeypatch, s3, tasks={**TASKS, "b": []})
    clock[0] += 0.3
    run(monkeypatch, s3, tasks=TASKS)
    assert slept == [pytest.approx(0.7), pytest.approx(0.7)]  # these files' wait, then the shards' floor
    clock[0] += 5
    run(monkeypatch, s3, tasks={**TASKS, "b": []})
    assert len(slept) == 2
