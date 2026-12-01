"""The mesh's control plane: one AWS Lambda function.

It reads which services exist (the registry, in DynamoDB) and where their tasks
are (AWS Cloud Map), turns that into Envoy's clusters, endpoints, listener and
routes, and writes them to the S3 bucket, where every proxy in the mesh picks
up its share.

It writes the config three ways. Each proxy has four files of its own, with
only the services it calls, and it polls those:

  mesh/services/<proxy>/{eds,cds,lds,rds}.yaml

A service's proxy gets what its row says it calls (dependsOn), or the whole
mesh if it says nothing; a load generator, its target; the edge proxy, the
whole mesh. mesh/{cds,eds,lds,rds}.yaml is the whole mesh in four files, for
proxies from before per-service files. Under mesh/xds/ it is in shards that
change only when their own service does, and a manifest names every shard's
version, for proxies from before per-service files too:

  mesh/xds/manifest.json.gz          every service, for any proxy
  mesh/xds/manifests/<name>.json.gz  only what <name> calls, if its row says (dependsOn)
  mesh/xds/base.yaml                 the listener, and what leaves the mesh
  mesh/xds/services/<name>/eds.yaml      its endpoints
  mesh/xds/services/<name>/cluster.yaml  its cluster, and the route to it
"""

import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import aws_io
import status_snapshot
from envoy_config import (
    build_clusters_config,
    build_endpoints_config,
    build_listeners_config,
    build_passthrough_cluster,
    build_routes_config,
    passthrough_host,
    route_configuration,
    service_cluster,
    service_host,
)

REGISTRY_TABLE = os.environ["REGISTRY_TABLE"]
NAMESPACE_ID = os.environ["CLOUDMAP_NAMESPACE_ID"]
CLUSTER = os.environ["CLUSTER_ARN"]
BUCKET = os.environ["S3_BUCKET"]
MESH_DOMAIN = os.environ["MESH_DOMAIN"]
REGION = os.environ["AWS_REGION"]

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def handler(event, context):
    """Re-derive the whole mesh, whatever woke the function up.

    A task starting or stopping, a registry write and a one-minute schedule all
    land here, and the event is never read: deriving everything makes the
    function idempotent, so a missed event costs only latency.
    """
    registry = aws_io.read_registry(REGISTRY_TABLE)
    services = {name: s for name, s in registry.items() if routable(s) or starting(s)}
    generate_and_upload(services)
    return {"statusCode": 200, "body": f"generated config for {len(services)} services"}


def routable(service):
    """Whether callers can be sent to the service now.

    It is READY, or UPDATING and still serving, and its row holds what a route
    needs: a port, and an address if a load balancer fronts it. FAILED and
    DELETING services are never routed; a CREATING one may be, see starting.
    """
    return (service["status"] in ("READY", "UPDATING") and service["port"] is not None
            and (service["proxy"] == "envoy" or service["address"] is not None))


def starting(service):
    """Whether the service is a mesh service still being created.

    It is routed as soon as Cloud Map lists one of its tasks, without waiting
    for its stack to finish.
    """
    return (service["status"] == "CREATING" and service["port"] is not None
            and service["proxy"] == "envoy")


def generate_and_upload(services):
    """Write the four files to the S3 bucket, eds.yaml first.

    Envoy rejects a cds.yaml that names a cluster whose endpoints aren't there
    yet, so a new service's endpoints go up before its cluster does.
    """
    balanced = load_balancer_addresses(services)
    mesh_services = [name for name in sorted(services) if name not in balanced]
    tasks = aws_io.discover_endpoints(NAMESPACE_ID, mesh_services, CLUSTER)
    # Cloud Map has no port for these tasks, so each listens on its service's.
    tasks = {name: [{**t, "port": t["port"] or services[name]["port"]} for t in found]
             for name, found in tasks.items()}
    # A starting service gets no cluster until it has a task to send callers to.
    # One that has an address is no mesh service, so it has no tasks here at all.
    names = [name for name in sorted(services) if not starting(services[name]) or tasks.get(name)]
    endpoints = {name: tasks[name] for name in names if name in tasks}

    # The whole mesh's four files: those of a proxy that calls every service.
    for name, body in proxy_files(tuple(names), endpoints, balanced).items():
        if aws_io.upload_if_changed(BUCKET, f"mesh/{name}", body):
            logger.info("uploaded mesh/%s", name)
    try:
        publish_proxy_files(services, names, endpoints, balanced)
    finally:  # proxies from before per-service files get every change regardless
        publish_shards(services, names, endpoints, balanced)


PROXY_FILES = "mesh/services"
EDGE_PROXY = "edge-proxy"
# "0" turns the per-service files off: the transformer removes them, and every
# proxy falls back to the mesh-wide config on its next poll.
PER_SERVICE = os.environ.get("PER_SERVICE_XDS", "1") != "0"
# When each per-service file was last written, so none is written twice in a second.
_written_at = {}


def publish_proxy_files(services, names, endpoints, balanced):
    """Each proxy's own four files, with only what it calls (see calls).

    Only files whose bytes changed are written, so a change to one service
    rewrites the files of the proxies that call it and no others. Endpoints go
    up before the clusters that name them, and clusters before the routes.
    Files that no proxy needs any more, a deleted service's, are removed.
    """
    proxies = proxy_names(services) if PER_SERVICE else []
    files = {}
    for proxy in proxies:
        for name, body in proxy_files(tuple(calls(proxy, services, names)), endpoints, balanced).items():
            files[f"{PROXY_FILES}/{proxy}/{name}"] = body
    for scope in set(_built) - {tuple(calls(proxy, services, names)) for proxy in proxies} - {tuple(names)}:
        del _built[scope]
    etags = aws_io.list_etags(BUCKET, PROXY_FILES + "/")
    for kind in ("eds.yaml", "cds.yaml", "lds.yaml", "rds.yaml"):
        put_paced({key: body for key, body in files.items() if key.endswith("/" + kind)}, etags)
    for key in sorted(set(etags) - set(files)):
        aws_io.delete(BUCKET, key)
        logger.info("removed %s", key)


def proxy_names(services):
    """Every proxy that reads the mesh's config: each mesh service's sidecars,
    each load generator's (<target>-load, which has no row of its own), and
    the edge proxy."""
    sidecars = [name for name in sorted(services) if services[name]["proxy"] == "envoy"]
    generators = [name for name in aws_io.namespace_names(NAMESPACE_ID)
                  if name.endswith("-load") and name[:-len("-load")] in services]
    return sidecars + sorted(generators) + [EDGE_PROXY]


def calls(proxy, services, names):
    """The services a proxy gets the config of, in the mesh's order.

    A load generator calls its target alone, even one still starting, whose
    cluster is then empty. A service that says nothing gets the whole mesh, as
    the edge proxy does. One that says gets those services and itself (its
    own endpoints are its zone-aware local cluster); a call to any other takes
    the passthrough route to the edge proxy, which has every service. That
    holds only on the edge's ports, so a service on another port is in every
    service's scope, declared or not.
    """
    if proxy.endswith("-load"):
        return [proxy[:-len("-load")]]
    declared = None if proxy == EDGE_PROXY else services[proxy].get("dependsOn")
    if declared is None:
        return names
    wanted = set(declared) | {proxy} | {name for name in names if services[name]["port"] not in EDGE_PORTS}
    return [name for name in names if name in wanted]


# Each scope's four files as last built, and what they were built from: most
# passes change few services, and YAML is slow to write, so a scope whose
# services are as they were isn't built again. Most proxies share one scope,
# the whole mesh.
_built = {}


def proxy_files(scope, endpoints, balanced):
    """The four files for the services in `scope`, as bytes, endpoints first."""
    inputs = json.dumps([[name, endpoints.get(name), balanced.get(name)] for name in scope], sort_keys=True)
    if _built.get(scope, (None,))[0] != inputs:
        _built[scope] = (inputs, {
            "eds.yaml": aws_io.dump(build_endpoints_config(
                {name: endpoints.get(name, []) for name in scope if name not in balanced}, REGION)),
            "cds.yaml": aws_io.dump(build_clusters_config(scope, balanced)),
            "lds.yaml": aws_io.dump(build_listeners_config()),
            "rds.yaml": aws_io.dump(build_routes_config(scope, MESH_DOMAIN)),
        })
    return _built[scope][1]


def put_paced(batch, etags):
    """Write the files whose bytes changed, 8 at a time, waiting first until
    none of them was written less than a second ago."""
    changed = {key: body for key, body in batch.items() if etags.get(key) != aws_io.md5(body)}
    last = max((_written_at.get(key, float("-inf")) for key in changed), default=float("-inf"))
    wait = last + MIN_PASS_SECONDS - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda kv: aws_io.put_if_changed(BUCKET, *kv, etags), changed.items()))
    for key in changed:
        _written_at[key] = time.monotonic()
        logger.info("uploaded %s", key)


XDS = "mesh/xds"
# The sharded layout is written at most once a second: a busy minute's
# events, each a pass, still write any one manifest no more often than that.
MIN_PASS_SECONDS = 1.0
_last_publish = [float("-inf")]
# The ports the edge proxy's load balancer listens on. A call a service didn't
# declare reaches the edge only on these, so a service on any other port is in
# every service's own manifest, declared or not. The CDK app sets it from
# the edge NLB's listeners (edgeProxyPorts in cdk/lib/mesh/mesh.ts).
EDGE_PORTS = {int(p) for p in os.environ.get("EDGE_PORTS", "8080").split(",")}


def publish_shards(services, names, endpoints, balanced):
    """The same config as shards, then the manifests that name them.

    Shards go up before any manifest names them, and a proxy checks every
    shard it fetches against its manifest, so it never installs half a change.
    A service whose row says what it calls gets a manifest of its own, of those
    services and itself (its own endpoints are its zone-aware local cluster);
    a call to any other service takes the passthrough route to the edge proxy,
    which has every service, so a missing dependency costs a hop, not the call.
    """
    wait = _last_publish[0] + MIN_PASS_SECONDS - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_publish[0] = time.monotonic()
    listing = aws_io.list_objects(BUCKET, XDS + "/")
    etags = {key: etag for key, (etag, _) in listing.items()}
    shards = {f"{XDS}/base.yaml": aws_io.dump({
        "listeners": build_listeners_config(),
        "routes": route_configuration(),
        "passthrough": {"cluster": build_passthrough_cluster(), "route": passthrough_host()},
    })}
    versions = {}
    for name in names:
        cluster = aws_io.dump({"cluster": service_cluster(name, balanced), "route": service_host(name, MESH_DOMAIN)})
        shards[f"{XDS}/services/{name}/cluster.yaml"] = cluster
        eds = None
        if name in endpoints:
            eds = aws_io.dump(build_endpoints_config({name: endpoints[name]}, REGION))
            shards[f"{XDS}/services/{name}/eds.yaml"] = eds
        versions[name] = [eds and aws_io.version(eds), aws_io.version(cluster)]
    base = aws_io.version(shards[f"{XDS}/base.yaml"])

    off_edge = {name for name in names if services[name]["port"] not in EDGE_PORTS}
    scoped = {name: set(s["dependsOn"]) | {name} | off_edge for name, s in services.items()
              if s.get("dependsOn") is not None and s["proxy"] == "envoy"}
    # A load generator, <target>-load, calls its target and nothing else, so
    # only the edge proxy and services that say nothing read every shard.
    for name in aws_io.namespace_names(NAMESPACE_ID):
        if name.endswith("-load") and name[:-len("-load")] in names:
            scoped[name] = {name[:-len("-load")]}
    manifests = {f"{XDS}/manifests/{name}.json.gz": aws_io.pack(
        {"base": base, "services": {n: v for n, v in versions.items() if n in scope}})
        for name, scope in sorted(scoped.items())}
    mesh = {f"{XDS}/manifest.json.gz": aws_io.pack({"base": base, "services": versions, "scoped": sorted(scoped)})}

    # Shards, then each service's own manifest, then the mesh-wide one, which
    # is what tells a proxy that it has a manifest of its own.
    written = set()
    for batch in (shards, manifests, mesh):
        with ThreadPoolExecutor(max_workers=8) as pool:
            for key, put in zip(batch, pool.map(lambda kv: aws_io.put_if_changed(BUCKET, *kv, etags), batch.items())):
                if put:
                    written.add(key)
                    logger.info("uploaded %s", key)
    for key in sorted(set(etags) - set(shards) - set(manifests) - set(mesh)):
        aws_io.delete(BUCKET, key)
        logger.info("removed %s", key)
    now = datetime.now(timezone.utc)
    eds_written = {name: now if key in written else listing[key][1]
                   for name in endpoints for key in [f"{XDS}/services/{name}/eds.yaml"]
                   if key in written or (key in listing and listing[key][1])}
    status_snapshot.write(BUCKET, CLUSTER, endpoints, eds_written)


def load_balancer_addresses(services):
    """{name: (DNS name, port)} for the services behind a load balancer.

    A service without a sidecar sits behind an NLB or an ALB of its own, whose
    DNS name its row holds. The mesh reaches both kinds the same way, by that
    name, so they need no telling apart here.
    """
    balanced = {}
    for name, service in services.items():
        if service["address"]:
            balanced[name] = (service["address"], service["port"])
    return balanced
