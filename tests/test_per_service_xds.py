"""Sharded config: the transformer writes each service's endpoints, and its
cluster and route, as shards that change only when that service does, and a
manifest of every shard's version. A sidecar polls the manifest alone and
fetches only the shards that changed."""
import gzip
import hashlib
import io
import json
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
os.environ["SERVICE_NAME"] = "a"
sys.path.insert(0, os.path.join(HERE, "..", "xds-transformer"))
sys.path.insert(0, os.path.join(HERE, "..", "envoy-sidecar"))
import aws_io  # noqa: E402
import refresh  # noqa: E402
import transformer  # noqa: E402

XDS = "mesh/xds"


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

    def manifest(self, key=f"{XDS}/manifest.json.gz"):
        return json.loads(gzip.decompress(self.objects[key]))


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(aws_io, "s3", fake)
    monkeypatch.setattr(refresh, "s3", fake)
    return fake


def service(depends_on=None, proxy="envoy", address=None):
    return {"status": "READY", "port": 8080, "proxy": proxy, "address": address, "dependsOn": depends_on}


def task(ip, az="us-west-2a"):
    return {"ip": ip, "port": 8080, "az": az}


TASKS = {"a": [task("10.0.0.1")], "b": [task("10.0.0.2")], "c": [task("10.0.0.3", "us-west-2b")]}
MESH = {"a": service(), "b": service(), "c": service()}


@pytest.fixture(autouse=True)
def slept(monkeypatch):
    """The pass floor's sleeps, recorded rather than slept. These tests are of
    the mesh-wide layout alone, without per-service files (test_proxy_files)."""
    monkeypatch.setattr(transformer, "PER_SERVICE", False)
    sleeps = []
    monkeypatch.setattr(transformer.time, "sleep", sleeps.append)
    monkeypatch.setattr(transformer, "_last_publish", [float("-inf")])
    # The status snapshot has tests of its own (test_status_snapshot.py); these count xDS writes.
    monkeypatch.setattr(transformer.status_snapshot, "write", lambda *args: None)
    return sleeps


def run(monkeypatch, s3, services=MESH, tasks=TASKS, generators=()):
    monkeypatch.setattr(transformer.aws_io, "discover_endpoints",
                        lambda ns, names, cluster: {n: tasks.get(n, []) for n in names})
    monkeypatch.setattr(transformer.aws_io, "namespace_names", lambda ns: sorted(services) + list(generators))
    s3.calls.clear()
    transformer.generate_and_upload(services)


def shards(s3):
    return sorted(k[len(XDS) + 1:] for k in s3.objects if k.startswith(XDS + "/"))


# --------------------------------------------------------------------------- the transformer

def test_the_four_files_are_as_before_and_each_service_has_its_own_shards(s3, monkeypatch):
    run(monkeypatch, s3)
    assert s3.objects["mesh/eds.yaml"] == aws_io.dump(
        transformer.build_endpoints_config(TASKS, transformer.REGION))
    assert shards(s3) == ["base.yaml", "manifest.json.gz",
                          "services/a/cluster.yaml", "services/a/eds.yaml", "services/b/cluster.yaml",
                          "services/b/eds.yaml", "services/c/cluster.yaml", "services/c/eds.yaml"]
    manifest = s3.manifest()
    assert manifest["services"]["b"] == [md5(s3.objects[f"{XDS}/services/b/eds.yaml"])[:8],
                                         md5(s3.objects[f"{XDS}/services/b/cluster.yaml"])[:8]]
    assert s3.ops("put")[-1] == f"{XDS}/manifest.json.gz"  # after every shard it names


def test_a_change_to_one_service_rewrites_only_its_shard_and_the_manifest(s3, monkeypatch):
    run(monkeypatch, s3)
    run(monkeypatch, s3, tasks={**TASKS, "b": TASKS["b"] + [task("10.0.0.9", "us-west-2b")]})
    assert [k for k in s3.ops("put") if k.startswith(XDS)] == [f"{XDS}/services/b/eds.yaml", f"{XDS}/manifest.json.gz"]


def test_an_unchanged_pass_writes_nothing(s3, monkeypatch):
    run(monkeypatch, s3)
    run(monkeypatch, s3)
    assert s3.ops("put") == [] and s3.ops("list") == ["mesh/services/", f"{XDS}/"]


def test_a_service_that_declares_its_calls_gets_a_manifest_of_just_those_and_itself(s3, monkeypatch):
    mesh = {**MESH, "a": service(["b", "not-yet"])}
    run(monkeypatch, s3, mesh)
    assert sorted(s3.manifest(f"{XDS}/manifests/a.json.gz")["services"]) == ["a", "b"]
    assert s3.manifest()["scoped"] == ["a"] and sorted(s3.manifest()["services"]) == ["a", "b", "c"]
    run(monkeypatch, s3, mesh, {**TASKS, "c": [task("10.0.0.7")]})  # a doesn't call c
    assert f"{XDS}/manifests/a.json.gz" not in s3.ops("put")


def test_a_service_on_a_port_the_edge_doesn_t_serve_is_in_every_own_manifest(s3, monkeypatch):
    run(monkeypatch, s3, {**MESH, "a": service(["b"]), "x": {**service(), "port": 9000}}, {**TASKS, "x": [task("10.0.0.6")]})
    assert sorted(s3.manifest(f"{XDS}/manifests/a.json.gz")["services"]) == ["a", "b", "x"]


def test_a_service_that_goes_or_stops_declaring_takes_its_shards_and_manifest_with_it(s3, monkeypatch):
    run(monkeypatch, s3, {**MESH, "a": service(["b"])})
    run(monkeypatch, s3, {"a": service(), "b": service()})
    assert sorted(s3.ops("delete")) == [f"{XDS}/manifests/a.json.gz", f"{XDS}/services/c/cluster.yaml",
                                        f"{XDS}/services/c/eds.yaml"]
    assert s3.manifest()["scoped"] == []


def test_a_load_balanced_service_has_a_cluster_and_no_endpoints(s3, monkeypatch):
    run(monkeypatch, s3, {**MESH, "lb": service(proxy="nlb", address="lb.example")})
    assert s3.manifest()["services"]["lb"][0] is None and f"services/lb/cluster.yaml" in shards(s3)
    assert "services/lb/eds.yaml" not in shards(s3)


def test_a_load_generator_follows_a_manifest_of_its_target_alone(s3, monkeypatch):
    run(monkeypatch, s3, generators=["b-load", "gone-load"])
    assert sorted(s3.manifest(f"{XDS}/manifests/b-load.json.gz")["services"]) == ["b"]
    assert s3.manifest()["scoped"] == ["b-load"] and f"{XDS}/manifests/gone-load.json.gz" not in s3.objects


def test_the_shards_are_written_at_most_once_a_second(s3, monkeypatch, slept):
    clock = [100.0]
    monkeypatch.setattr(transformer.time, "monotonic", lambda: clock[0])
    run(monkeypatch, s3)
    clock[0] += 0.3
    run(monkeypatch, s3)
    assert slept == [pytest.approx(0.7)]
    clock[0] += 5
    run(monkeypatch, s3)
    assert slept == [pytest.approx(0.7)]


def test_a_task_listens_on_its_service_s_port_when_cloud_map_has_none(s3, monkeypatch):
    """ECS registers no AWS_INSTANCE_PORT for the mesh's services, so a
    service created with --port 9000 must get 9000 endpoints, not 8080."""
    run(monkeypatch, s3, {"x": {**service(), "port": 9000}}, {"x": [{"ip": "10.0.0.6", "port": None, "az": "us-west-2a"}]})
    for key in ("mesh/eds.yaml", f"{XDS}/services/x/eds.yaml"):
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


# --------------------------------------------------------------------------- the sidecar

@pytest.fixture
def proxy(s3, monkeypatch, tmp_path):
    for name, path in (("CONFIG_DIR", tmp_path), ("EDS_DIR", tmp_path / "eds"), ("SHARD_DIR", tmp_path / "shards")):
        os.makedirs(path, exist_ok=True)
        monkeypatch.setattr(refresh, name, str(path))
    monkeypatch.setattr(refresh, "followed", {"key": None, "body": None})

    def poll():
        s3.calls.clear()
        return refresh.refresh()
    return types.SimpleNamespace(dir=tmp_path, poll=poll, file=lambda name: (tmp_path / name).read_bytes())


def split(s3):
    """The per-service endpoint files a sidecar from before shards makes of eds.yaml."""
    return {a["cluster_name"] + ".yaml": aws_io.dump({"resources": [a]})
            for a in yaml.safe_load(s3.objects["mesh/eds.yaml"])["resources"]}


def test_from_the_shards_a_proxy_puts_together_exactly_the_files_it_had_before(s3, monkeypatch, proxy):
    run(monkeypatch, s3, {**MESH, "lb": service(proxy="nlb", address="lb.example")})
    proxy.poll()
    for name in ("cds.yaml", "lds.yaml", "rds.yaml"):
        assert proxy.file(name) == s3.objects[f"mesh/{name}"], name
    assert {n: proxy.file(f"eds/{n}") for n in os.listdir(proxy.dir / "eds")} == split(s3)


def test_a_poll_is_one_request_and_a_change_fetches_only_its_shard(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    proxy.poll()
    assert proxy.poll() == [] and s3.ops("get") == [f"{XDS}/manifest.json.gz"]
    run(monkeypatch, s3, tasks={**TASKS, "b": TASKS["b"] + [task("10.0.0.9", "us-west-2b")]})
    assert proxy.poll() == ["b/eds.yaml"]
    assert s3.ops("get") == [f"{XDS}/manifest.json.gz", f"{XDS}/services/b/eds.yaml"]
    assert proxy.file("eds/b.yaml") == split(s3)["b.yaml"]


def test_a_service_that_declares_its_calls_follows_its_own_manifest(s3, monkeypatch, proxy):
    mesh = {**MESH, "a": service(["b"])}
    run(monkeypatch, s3, mesh)
    proxy.poll()
    clusters = [c["name"] for c in yaml.safe_load(proxy.file("cds.yaml"))["resources"]]
    assert clusters == ["a", "b", "passthrough"]
    run(monkeypatch, s3, mesh, {**TASKS, "c": [task("10.0.0.7")]})  # a doesn't call c
    assert proxy.poll() == [] and s3.ops("get") == [f"{XDS}/manifests/a.json.gz"]
    run(monkeypatch, s3, MESH)  # a no longer says: back to every service
    proxy.poll()
    assert [c["name"] for c in yaml.safe_load(proxy.file("cds.yaml"))["resources"]] == ["a", "b", "c", "passthrough"]


def test_a_service_named_base_is_a_service_like_any_other(s3, monkeypatch, proxy):
    run(monkeypatch, s3, {**MESH, "base": service()}, {**TASKS, "base": [task("10.0.0.5")]})
    proxy.poll()
    assert proxy.file("cds.yaml") == s3.objects["mesh/cds.yaml"]
    assert proxy.poll() == []


def test_a_shard_that_doesn_t_match_its_manifest_is_not_installed(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    s3.objects[f"{XDS}/services/b/eds.yaml"] = b"resources: []\n"  # newer than the manifest
    with pytest.raises(refresh.Stale):
        proxy.poll()
    assert not (proxy.dir / "cds.yaml").exists() and "b.yaml" not in os.listdir(proxy.dir / "eds")
    run(monkeypatch, s3, tasks={**TASKS, "b": []})
    assert "cds.yaml" in proxy.poll()


def test_after_a_stale_shard_the_next_pass_fetches_only_what_is_still_behind(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    s3.objects[f"{XDS}/services/c/eds.yaml"] = b"resources: []\n"  # mid-write
    with pytest.raises(refresh.Stale):
        proxy.poll()
    assert sorted(os.listdir(proxy.dir / "eds")) == ["a.yaml", "b.yaml"]  # kept, not refetched below
    run(monkeypatch, s3, tasks={**TASKS, "c": [task("10.0.0.8")]})
    proxy.poll()
    assert [k for k in s3.ops("get") if "/services/" in k] == [f"{XDS}/services/c/eds.yaml"]
    assert proxy.file("cds.yaml") == s3.objects["mesh/cds.yaml"]


def test_with_no_manifest_the_four_files_are_fetched_whole_as_before(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    for key in [k for k in s3.objects if k.startswith(XDS)]:
        del s3.objects[key]  # a transformer from before shards
    assert sorted(proxy.poll()) == ["cds.yaml", "eds.yaml", "lds.yaml", "rds.yaml"]
    assert {n: proxy.file(f"eds/{n}") for n in os.listdir(proxy.dir / "eds")} == split(s3)


def test_a_refused_manifest_is_retried_not_taken_for_a_missing_one(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    proxy.poll()
    s3.refuse.add(f"{XDS}/manifest.json.gz")
    with pytest.raises(ClientError):
        proxy.poll()
    assert s3.ops("get") == [f"{XDS}/manifest.json.gz"]  # no fall back to the four files


def test_after_a_fall_back_to_the_four_files_a_manifest_that_is_back_is_installed(s3, monkeypatch, proxy):
    run(monkeypatch, s3)
    proxy.poll()
    saved = {k: v for k, v in s3.objects.items() if k.startswith(XDS)}
    for key in saved:
        del s3.objects[key]
    s3.objects["mesh/cds.yaml"] = b"resources: []\n"  # old files left behind, gone stale
    proxy.poll()
    s3.objects.update(saved)  # the same manifest as before
    assert "cds.yaml" in proxy.poll()
    assert proxy.file("cds.yaml") != b"resources: []\n"


def test_routes_go_before_the_clusters_they_name_and_come_after_new_ones(s3, monkeypatch, proxy):
    order = []
    real = refresh.install
    monkeypatch.setattr(refresh, "install", lambda path, body: order.append(os.path.basename(path)) or real(path, body))
    run(monkeypatch, s3)
    proxy.poll()
    assert order.index("cds.yaml") < order.index("rds.yaml")
    order.clear()
    run(monkeypatch, s3, {**MESH, "a": service(["b"])})  # narrows to a and b: c's cluster goes
    proxy.poll()
    assert order.index("rds.yaml") < order.index("cds.yaml")


def test_when_one_change_adds_and_removes_clusters_the_routes_never_name_a_missing_one(s3, monkeypatch, proxy):
    installed = []
    real = refresh.install
    monkeypatch.setattr(refresh, "install", lambda path, body: installed.append((os.path.basename(path), body))
                        or real(path, body))
    run(monkeypatch, s3)
    proxy.poll()
    installed.clear()
    run(monkeypatch, s3, {"a": service(), "b": service(), "d": service()}, {**TASKS, "d": [task("10.0.0.4")]})
    proxy.poll()
    files = [(n, yaml.safe_load(b)) for n, b in installed if n in ("cds.yaml", "rds.yaml")]
    clusters = lambda c: [r["name"] for r in c["resources"]]  # noqa: E731
    assert [n for n, _ in files] == ["cds.yaml", "rds.yaml", "cds.yaml"]
    assert set(clusters(files[0][1])) == {"a", "b", "c", "d", "passthrough"}  # old and new, while routes change
    assert clusters(files[2][1]) == ["a", "b", "d", "passthrough"]
    assert proxy.file("cds.yaml") == s3.objects["mesh/cds.yaml"]


def test_a_service_created_again_or_back_from_no_tasks_waits_for_its_routing_again(s3, monkeypatch):
    """The status snapshot's edsAt is when the service's eds shard was last written. The shard goes with its
    service and is rewritten whenever its tasks change, so a name created again, or a service whose tasks all
    went and came back, starts a fresh wait (GET /services: READY SIDECAR_POLL_SECONDS after edsAt)."""
    clock, written_at, seen = [100], {}, []
    monkeypatch.setattr(transformer, "datetime", types.SimpleNamespace(now=lambda tz=None: clock[0]))
    put = s3.put_object
    monkeypatch.setattr(s3, "put_object", lambda **kw: written_at.__setitem__(kw["Key"], clock[0]) or put(**kw))
    monkeypatch.setattr(transformer.aws_io, "list_objects", lambda bucket, prefix: {
        k: (md5(v), written_at.get(k)) for k, v in s3.objects.items() if k.startswith(prefix)})
    monkeypatch.setattr(transformer.status_snapshot, "write",
                        lambda bucket, cluster, endpoints, eds: seen.append(({n: len(t) for n, t in endpoints.items()}, eds)))
    steps = [(MESH, TASKS), (MESH, TASKS), ({"b": service(), "c": service()}, TASKS), (MESH, TASKS),
             (MESH, {**TASKS, "a": []}), (MESH, TASKS)]
    for when, (services, tasks) in zip((100, 150, 200, 300, 400, 500), steps):
        clock[0] = when
        run(monkeypatch, s3, services=services, tasks=tasks)
    a = [(endpoints.get("a"), eds.get("a")) for endpoints, eds in seen]
    assert a == [(1, 100), (1, 100), (None, None), (1, 300), (0, 400), (1, 500)]
