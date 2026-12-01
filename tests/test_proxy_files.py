"""Per-service files: each proxy gets four files of its own,
mesh/services/<proxy>/{cds,eds,lds,rds}.yaml, with only the services it
calls, and polls those. Until it has any, it reads mesh/{cds,eds,lds,rds}.yaml."""
import hashlib
import io
import os
import sys
import types

import pytest
import yaml
from botocore.exceptions import ClientError

HERE = os.path.dirname(__file__)
for var in ("S3_BUCKET", "CLOUDMAP_NAMESPACE_ID", "REGISTRY_TABLE", "MESH_DOMAIN", "CLUSTER_ARN"):
    os.environ.setdefault(var, "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
sys.path.insert(0, os.path.join(HERE, "..", "xds-transformer"))
sys.path.insert(0, os.path.join(HERE, "..", "envoy-sidecar"))
import aws_io  # noqa: E402
import envoy_config  # noqa: E402
import refresh  # noqa: E402
import transformer  # noqa: E402


def md5(body):
    return hashlib.md5(body).hexdigest()


class FakeS3:
    """A bucket in a dict, with S3's ETags (the MD5) and conditional GETs."""
    exceptions = types.SimpleNamespace(ClientError=ClientError)

    def __init__(self):
        self.objects, self.calls, self.refuse = {}, [], set()

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.calls.append(("put", Key))
        self.objects[Key] = Body

    def delete_object(self, Bucket, Key):
        self.calls.append(("delete", Key))
        self.objects.pop(Key, None)

    def head_object(self, Bucket, Key):
        self.calls.append(("head", Key))
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ETag": f'"{md5(self.objects[Key])}"'}

    def get_object(self, Bucket, Key, IfNoneMatch=None):
        self.calls.append(("get", Key))
        if Key in self.refuse:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        if IfNoneMatch == f'"{md5(self.objects[Key])}"':
            raise ClientError({"Error": {"Code": "304"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def get_paginator(self, op):
        assert op == "list_objects_v2"

        def paginate(Bucket, Prefix):
            self.calls.append(("list", Prefix))
            return [{"Contents": [{"Key": k, "ETag": f'"{md5(v)}"'}
                                  for k, v in sorted(self.objects.items()) if k.startswith(Prefix)]}]
        return types.SimpleNamespace(paginate=paginate)

    def ops(self, kind):
        return [key for op, key in self.calls if op == kind]


def service(depends_on=None, proxy="envoy", address=None):
    return {"status": "READY", "port": 8080, "proxy": proxy, "address": address, "dependsOn": depends_on}


def task(ip, az="us-west-2a"):
    return {"ip": ip, "port": 8080, "az": az}


TASKS = {"a": [task("10.0.0.1")], "b": [task("10.0.0.2")], "c": [task("10.0.0.3", "us-west-2b")]}
MESH = {"a": service(), "b": service(), "c": service()}
OWN = "mesh/services"
FOUR = ("eds.yaml", "cds.yaml", "lds.yaml", "rds.yaml")


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(aws_io, "s3", fake)
    monkeypatch.setattr(refresh, "s3", fake)
    return fake


@pytest.fixture(autouse=True)
def slept(monkeypatch):
    """Sleeps recorded rather than slept, and both sides on per-service files."""
    sleeps = []
    monkeypatch.setattr(transformer.time, "sleep", sleeps.append)
    monkeypatch.setattr(transformer, "_written_at", {})
    monkeypatch.setattr(transformer, "_built", {})
    monkeypatch.setattr(transformer, "_endpoints_at", {})
    monkeypatch.setattr(transformer, "PER_SERVICE", True)
    monkeypatch.setattr(transformer.status_snapshot, "write", lambda *args: None)
    monkeypatch.setattr(refresh, "PER_SERVICE", True)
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
    mesh = {**MESH, "a": service(["b"]), "x": {**service(), "port": 9000}}
    run(monkeypatch, s3, mesh, {**TASKS, "x": [task("10.0.0.6")]})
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
    assert [k for k in s3.ops("put") if not k.startswith(OWN)] == ["mesh/eds.yaml"]  # and the whole mesh's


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
    assert sorted(s3.ops("delete")) == sorted([f"{OWN}/c/{n}" for n in FOUR] + [f"{OWN}/c-load/{n}" for n in FOUR])
    assert proxies(s3) == ["a", "b", "edge-proxy"] and clusters(files(s3, "a")["cds.yaml"]) == ["a", "b", "passthrough"]


def test_turned_off_the_transformer_removes_every_proxy_s_files(s3, monkeypatch):
    run(monkeypatch, s3, generators=["b-load"])
    monkeypatch.setattr(transformer, "PER_SERVICE", False)
    run(monkeypatch, s3, generators=["b-load"])
    assert proxies(s3) == [] and own_puts(s3) == []
    assert all(f"mesh/{name}" in s3.objects for name in FOUR)  # what the proxies fall back to


def test_the_whole_mesh_s_files_are_the_same_with_per_service_files_or_without(s3, monkeypatch):
    mesh = {**MESH, "a": service(["b"]), "lb": service(proxy="nlb", address="lb.example")}
    run(monkeypatch, s3, mesh, generators=["b-load"])
    on = {k: v for k, v in s3.objects.items() if not k.startswith(OWN + "/")}
    monkeypatch.setattr(transformer, "PER_SERVICE", False)
    s3.objects.clear()
    run(monkeypatch, s3, mesh, generators=["b-load"])
    assert s3.objects == on and sorted(on) == [f"mesh/{name}" for name in sorted(FOUR)]


def test_a_task_listens_on_its_service_s_port_when_cloud_map_has_none(s3, monkeypatch):
    """ECS registers no AWS_INSTANCE_PORT for the mesh's services, so a
    service created with --port 9000 must get 9000 endpoints, not 8080."""
    no_port = {"ip": "10.0.0.6", "port": None, "az": "us-west-2a"}
    run(monkeypatch, s3, {"x": {**service(), "port": 9000}}, {"x": [no_port]})
    for key in ("mesh/eds.yaml", f"{OWN}/x/eds.yaml"):
        lb = yaml.safe_load(s3.objects[key])["resources"][0]["endpoints"][0]["lb_endpoints"][0]
        assert lb["endpoint"]["address"]["socket_address"] == {"address": "10.0.0.6", "port_value": 9000}, key


def test_the_registry_row_s_depends_on_is_read():
    item = {"name": {"S": "a"}, "port": {"N": "8080"}, "dependsOn": {"L": [{"S": "b"}]}}
    other = {"name": {"S": "b"}, "port": {"N": "8080"}}
    pages = types.SimpleNamespace(paginate=lambda **kw: [{"Items": [item, other]}])
    real, aws_io.dynamodb = aws_io.dynamodb, types.SimpleNamespace(get_paginator=lambda op: pages)
    try:
        registry = aws_io.read_registry("t")
    finally:
        aws_io.dynamodb = real
    assert registry["a"]["dependsOn"] == ["b"] and registry["b"]["dependsOn"] is None


def test_a_service_created_again_or_back_from_no_tasks_waits_for_its_routing_again(s3, monkeypatch):
    """The status snapshot's edsAt is when the files first carried the
    service's endpoints as they are now, so a name created again, or a service
    whose tasks all went and came back, starts a fresh wait (GET /services:
    READY SIDECAR_POLL_SECONDS after edsAt)."""
    clock, seen = [100], []
    monkeypatch.setattr(transformer, "datetime", types.SimpleNamespace(now=lambda tz=None: clock[0]))
    monkeypatch.setattr(transformer.status_snapshot, "write", lambda bucket, cluster, endpoints, eds: seen.append(
        ({n: len(t) for n, t in endpoints.items()}, eds)))
    steps = [(MESH, TASKS), (MESH, TASKS), ({"b": service(), "c": service()}, TASKS), (MESH, TASKS),
             (MESH, {**TASKS, "a": []}), (MESH, TASKS)]
    for when, (services, tasks) in zip((100, 150, 200, 300, 400, 500), steps):
        clock[0] = when
        run(monkeypatch, s3, services=services, tasks=tasks)
    a = [(endpoints.get("a"), eds.get("a")) for endpoints, eds in seen]
    assert a == [(1, 100), (1, 100), (None, None), (1, 300), (0, 400), (1, 500)]


def test_no_file_is_written_twice_in_a_second(s3, monkeypatch, slept):
    clock = [100.0]
    monkeypatch.setattr(transformer.time, "monotonic", lambda: clock[0])
    run(monkeypatch, s3)
    clock[0] += 5
    run(monkeypatch, s3, tasks={**TASKS, "b": []})
    clock[0] += 0.3
    run(monkeypatch, s3, tasks=TASKS)
    assert slept == [pytest.approx(0.7)]
    clock[0] += 5
    run(monkeypatch, s3, tasks={**TASKS, "b": []})
    assert slept == [pytest.approx(0.7)]


# --------------------------------------------------------------------------- the sidecar

@pytest.fixture
def proxy(s3, monkeypatch, tmp_path):
    os.makedirs(tmp_path / "eds")
    monkeypatch.setattr(refresh, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(refresh, "EDS_DIR", str(tmp_path / "eds"))
    monkeypatch.setattr(refresh, "OWN_FILES", f"{OWN}/a")

    def poll():
        s3.calls.clear()
        return refresh.refresh()
    return types.SimpleNamespace(dir=tmp_path, poll=poll, file=lambda name: (tmp_path / name).read_bytes())


def split(body):
    """The per-service endpoint files Envoy reads, from an eds.yaml."""
    return {x["cluster_name"] + ".yaml": aws_io.dump({"resources": [x]}) for x in yaml.safe_load(body)["resources"]}


def endpoint_files(proxy):
    return {n: proxy.file(f"eds/{n}") for n in os.listdir(proxy.dir / "eds")}


GETS = [f"{OWN}/a/{n}" for n in ("cds.yaml", "eds.yaml", "lds.yaml", "rds.yaml")]


def test_a_proxy_installs_its_own_files_as_they_are_in_s3(s3, monkeypatch, proxy):
    run(monkeypatch, s3, {**MESH, "a": service(["b"])})
    assert proxy.poll() == ["eds.yaml", "cds.yaml", "lds.yaml", "rds.yaml"] and s3.ops("get") == GETS
    for name in FOUR:
        assert proxy.file(name) == s3.objects[f"{OWN}/a/{name}"], name
    assert endpoint_files(proxy) == split(s3.objects[f"{OWN}/a/eds.yaml"])
    assert clusters(proxy.file("cds.yaml")) == ["a", "b", "passthrough"]


def test_a_quiet_poll_is_four_304s_and_a_change_moves_one_file(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    proxy.poll()
    assert proxy.poll() == [] and s3.ops("get") == GETS
    run(monkeypatch, s3, tasks={**TASKS, "b": TASKS["b"] + [task("10.0.0.9")]})
    assert proxy.poll() == ["eds.yaml"]
    assert endpoint_files(proxy) == split(s3.objects[f"{OWN}/a/eds.yaml"])


def test_with_no_files_of_its_own_a_proxy_reads_the_mesh_s_four_files_then_moves_to_its_own(s3, monkeypatch, proxy):
    monkeypatch.setattr(transformer, "PER_SERVICE", False)  # a transformer from before per-service files
    run(monkeypatch, s3, {**MESH, "a": service(["b"])})
    proxy.poll()
    assert s3.ops("get") == [f"{OWN}/a/cds.yaml"] + [f"mesh/{n}" for n in ("cds.yaml", "eds.yaml", "lds.yaml",
                                                                          "rds.yaml")]
    for name in FOUR:
        assert proxy.file(name) == s3.objects[f"mesh/{name}"], name
    assert endpoint_files(proxy) == split(s3.objects["mesh/eds.yaml"])
    monkeypatch.setattr(transformer, "PER_SERVICE", True)
    run(monkeypatch, s3, {**MESH, "a": service(["b"])})
    proxy.poll()
    assert clusters(proxy.file("cds.yaml")) == ["a", "b", "passthrough"]
    assert proxy.poll() == [] and s3.ops("get") == GETS


def test_moving_from_the_mesh_s_files_to_the_same_files_of_its_own_reloads_nothing(s3, monkeypatch, proxy):
    monkeypatch.setattr(transformer, "PER_SERVICE", False)
    run(monkeypatch, s3)
    proxy.poll()
    monkeypatch.setattr(transformer, "PER_SERVICE", True)
    run(monkeypatch, s3)
    assert proxy.poll() == [] and s3.ops("get") == GETS  # four 304s: the files are the same bytes


def test_when_its_files_go_a_proxy_falls_back_to_the_mesh_s_in_full(s3, monkeypatch, proxy):
    run(monkeypatch, s3, {**MESH, "a": service(["b"])})
    proxy.poll()
    monkeypatch.setattr(transformer, "PER_SERVICE", False)
    run(monkeypatch, s3, {**MESH, "a": service(["b"])})  # turned off: the transformer removes them
    proxy.poll()
    for name in FOUR:
        assert proxy.file(name) == s3.objects[f"mesh/{name}"], name


def test_per_service_xds_0_reads_the_mesh_s_files_even_with_its_own_there(s3, monkeypatch, proxy):
    run(monkeypatch, s3, {**MESH, "a": service(["b"])})
    monkeypatch.setattr(refresh, "PER_SERVICE", False)
    proxy.poll()
    assert s3.ops("get") == [f"mesh/{n}" for n in ("cds.yaml", "eds.yaml", "lds.yaml", "rds.yaml")]
    assert proxy.file("cds.yaml") == s3.objects["mesh/cds.yaml"]


def test_with_no_files_anywhere_the_first_fetch_fails(s3, proxy):
    with pytest.raises(FileNotFoundError):
        proxy.poll()


def test_a_route_to_a_cluster_cds_yaml_doesn_t_have_yet_waits_for_the_next_pass(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    proxy.poll()
    before = proxy.file("rds.yaml")
    run(monkeypatch, s3, {**MESH, "d": service()}, {**TASKS, "d": [task("10.0.0.4")]})
    new_cds = s3.objects[f"{OWN}/a/cds.yaml"]
    s3.objects[f"{OWN}/a/cds.yaml"] = proxy.file("cds.yaml")  # read before the pass wrote cds.yaml, rds after
    with pytest.raises(refresh.Stale):
        proxy.poll()
    assert proxy.file("rds.yaml") == before
    s3.objects[f"{OWN}/a/cds.yaml"] = new_cds
    proxy.poll()
    assert hosts(proxy.file("rds.yaml"))[-2:] == ["d", "passthrough"] and "d" in clusters(proxy.file("cds.yaml"))


def test_a_cluster_whose_endpoints_aren_t_here_waits_for_the_next_pass(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    proxy.poll()
    run(monkeypatch, s3, {**MESH, "d": service()}, {**TASKS, "d": [task("10.0.0.4")]})
    s3.objects[f"{OWN}/a/eds.yaml"] = proxy.file("eds.yaml")  # still the one from before d
    with pytest.raises(refresh.Stale):
        proxy.poll()
    assert "d" not in clusters(proxy.file("cds.yaml"))


def recorded(monkeypatch):
    installed = []
    real = refresh.install
    monkeypatch.setattr(refresh, "install", lambda path, body: installed.append((os.path.basename(path), body))
                        or real(path, body))
    return installed


def test_endpoints_go_in_first_and_routes_after_the_clusters_they_name(s3, monkeypatch, proxy):
    installed = recorded(monkeypatch)
    run(monkeypatch, s3)
    proxy.poll()
    order = [name for name, _ in installed]
    assert order.index("eds.yaml") < order.index("cds.yaml") < order.index("rds.yaml")
    assert all(order.index(f"{n}.yaml") < order.index("cds.yaml") for n in ("a", "b", "c"))


def test_narrowing_removes_routes_before_their_clusters(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    proxy.poll()
    installed = recorded(monkeypatch)
    run(monkeypatch, s3, {**MESH, "a": service(["b"])})
    proxy.poll()
    order = [name for name, _ in installed]
    assert order.index("rds.yaml") < order.index("cds.yaml")
    assert clusters(proxy.file("cds.yaml")) == ["a", "b", "passthrough"]


def test_when_one_change_adds_and_removes_clusters_the_routes_never_name_a_missing_one(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    proxy.poll()
    installed = recorded(monkeypatch)
    run(monkeypatch, s3, {"a": service(), "b": service(), "d": service()}, {**TASKS, "d": [task("10.0.0.4")]})
    proxy.poll()
    files = [(n, yaml.safe_load(b)) for n, b in installed if n in ("cds.yaml", "rds.yaml")]
    assert [n for n, _ in files] == ["cds.yaml", "rds.yaml", "cds.yaml"]
    assert set(clusters(aws_io.dump(files[0][1]))) == {"a", "b", "c", "d", "passthrough"}  # old and new, meanwhile
    assert proxy.file("cds.yaml") == s3.objects[f"{OWN}/a/cds.yaml"]


def test_a_refused_file_is_retried_not_taken_for_a_missing_one(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    proxy.poll()
    s3.refuse.add(f"{OWN}/a/cds.yaml")
    with pytest.raises(ClientError):
        proxy.poll()
    assert s3.ops("get") == [f"{OWN}/a/cds.yaml"]  # no fall back to the mesh's files
