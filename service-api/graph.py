"""GET /graph: every service in the mesh, and the calls between them.

Every Envoy counts the requests it sends to each upstream
(cluster.<target>.upstream_rq_total) and how many came back as 4xx or 5xx,
and keeps a histogram of how long they took (upstream_rq_time). Those are the
edges of the graph. This reads them off each task's Envoy admin endpoint and
returns them per task: the counts as running totals, the latency as Envoy's
p50 and p99 over its last stats interval.

The dashboard turns two successive polls into rates. It diffs per task, not
per service: a counter lives in one Envoy process and restarts from zero with
its task, so during a deploy a per-service sum would go backwards.

A service fronted by a load balancer has no Envoy to read. Its app counts its
own calls in the same shape and serves them at /stats on its port, so those
tasks are read there instead, and their nodes are marked "nlb" or "alb".

Each edge also carries how often the answer came back from the caller's own
zone. For a service with no sidecar that count is the app's, which compares
every answer's X-Zone header with its own zone. For a mesh service it is
Envoy's own zone-routing counters for that upstream, which cost nothing extra
to read.

Each node carries its registry status. A service is a node from the moment
the API is asked for it, before it has a task: its row goes in, CREATING, as
the API starts its stack, and so the dashboard shows it deploying, with no
edges, until its first task is up. A mesh service is READY from then on, the
moment the mesh routes it; one behind a load balancer once its stack is done.
A create that fails stays a node, FAILED, until the service is deleted.

It runs in the VPC because that is the only place the admin endpoints can be
reached from.
"""
import json
import os
import re
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import boto3
from botocore.config import Config

import metrics
import replicas

NAMESPACE_ID = os.environ["NAMESPACE_ID"]
REGISTRY_TABLE = os.environ["REGISTRY_TABLE"]
ADMIN_PORT = 9901
STAT = re.compile(r"^cluster\.([^.]+)\."
                  r"(upstream_rq_(?:total|4xx|5xx|time)"
                  r"|lb_zone_routing_(?:all_directly|sampled|cross_zone))$")
STATS_URL = "http://{}:%d/stats?usedonly&format=json&filter=%s" % (
    ADMIN_PORT, urllib.parse.quote(STAT.pattern))

# Envoy's zone-routing counters per upstream. all_directly: every request may
# stay in its own zone, and this one did. sampled: only a share may, and this
# one was picked to. cross_zone: it was not, and went to another zone.
_COUNTER = {
    "upstream_rq_total": "requests",
    "upstream_rq_4xx": "errors",
    "upstream_rq_5xx": "errors",
    "lb_zone_routing_all_directly": "sameZone",
    "lb_zone_routing_sampled": "sameZone",
    "lb_zone_routing_cross_zone": "offZone",
}

# Cloud Map throttles, and every caller of /graph and of /replicas shares
# its budget, so throttled calls back off and retry.
sd = boto3.client("servicediscovery", config=Config(retries={"mode": "adaptive", "max_attempts": 8}))
ddb = boto3.client("dynamodb")
pool = ThreadPoolExecutor(max_workers=64)
# Cloud Map gets a few calls at a time: a burst of one lookup per service
# is what it throttles.
cloud_map = ThreadPoolExecutor(max_workers=8)


def _add_same_zone_pct(edge):
    """What share of this edge's routing decisions stayed in the caller's zone."""
    zoned = edge["sameZone"] + edge["offZone"]
    if zoned:
        edge["sameZonePct"] = round(edge["sameZone"] * 100 / zoned, 1)


def _paginate(operation, key, **kwargs):
    for page in sd.get_paginator(operation).paginate(**kwargs):
        yield from page[key]


# The task list, and the last /graph's counters, are kept for a few seconds
# per warm container: the dashboard polls /graph every 3 s and /replicas
# needs the same list, so Cloud Map is listed once for both. Each warm
# container lists every service once per TTL, and every open dashboard keeps
# containers warm, so the TTL sets how much of Cloud Map's budget they take.
TASKS_TTL = 10
_tasks_at, _tasks_seen = 0.0, None
_counters_at, _counters_seen = 0.0, None


def _tasks():
    """(service, task IP) for every task in the mesh, load generators included."""
    global _tasks_at, _tasks_seen
    if _tasks_seen is None or time.monotonic() - _tasks_at > TASKS_TTL:
        _tasks_seen, _tasks_at = _list_tasks(), time.monotonic()
    return _tasks_seen


def recent_counters():
    """The last /graph answer's counters, if it is under TASKS_TTL old."""
    return _counters_seen if time.monotonic() - _counters_at <= TASKS_TTL else None


def _remember_counters(counters):
    """Keep this answer's counters, which /replicas reads (recent_counters)."""
    global _counters_at, _counters_seen
    _counters_seen, _counters_at = counters, time.monotonic()


_namespace_name = None


def _list_tasks():
    """DiscoverInstances, Cloud Map's lookup API: its budget is far larger than
    ListInstances', and ECS doesn't register tasks out of it."""
    global _namespace_name
    if _namespace_name is None:
        _namespace_name = sd.get_namespace(Id=NAMESPACE_ID)["Namespace"]["Name"]
    services = list(_paginate("list_services", "Services",
                              Filters=[{"Name": "NAMESPACE_ID", "Values": [NAMESPACE_ID]}]))
    instances = cloud_map.map(lambda s: sd.discover_instances(NamespaceName=_namespace_name, ServiceName=s["Name"],
                                                              HealthStatus="ALL", MaxResults=1000)["Instances"],
                              services)
    return [
        (service["Name"], inst["Attributes"]["AWS_INSTANCE_IPV4"])
        for service, insts in zip(services, instances)
        for inst in insts
        if "AWS_INSTANCE_IPV4" in inst["Attributes"]
    ]


def _stats(ip):
    """{target: {requests, errors, p50Ms, p99Ms, measuredBy}} from one task's Envoy.

    Envoy times from itself to the upstream, so its latency leaves out the hop
    the app makes to reach it. An app times its whole call. The two are not
    comparable, so each edge says which measured it."""
    try:
        with urllib.request.urlopen(STATS_URL.format(ip), timeout=2) as r:  # nosec B310 - fixed http URL to a task IP
            stats = json.load(r)["stats"]
    except (OSError, ValueError):
        return {}  # starting or stopping; it will be read on the next poll

    by_target = defaultdict(lambda: {"requests": 0, "errors": 0, "p50Ms": None, "p99Ms": None,
                                     "sameZone": 0, "offZone": 0})
    for stat in stats:
        if "histograms" not in stat:
            target, kind = STAT.match(stat["name"]).groups()
            # upstream_rq_time matches too, and arrives as a histogram below.
            if kind in _COUNTER:
                by_target[target][_COUNTER[kind]] += stat["value"]
            continue
        quantiles = stat["histograms"]["supported_quantiles"]
        p50, p99 = quantiles.index(50), quantiles.index(99)
        for histogram in stat["histograms"]["computed_quantiles"]:
            target = STAT.match(histogram["name"])[1]
            by_target[target]["p50Ms"] = histogram["values"][p50]["interval"]
            by_target[target]["p99Ms"] = histogram["values"][p99]["interval"]
    for edge in by_target.values():
        _add_same_zone_pct(edge)
    return by_target


def _app_stats(ip, port):
    """The same shape from an app with no sidecar, which counts its own calls.

    This covers the whole call, including reaching the load balancer."""
    url = f"http://{ip}:{port}/stats"
    try:
        with urllib.request.urlopen(url, timeout=2) as r:  # nosec B310 - fixed http URL to a task IP
            return json.load(r)
    except (OSError, ValueError):
        return {}


def _mark(by_target, measured_by):
    """Say which side timed each edge, so the dashboard never implies that an
    Envoy's number and an app's number are the same measurement."""
    for edge in by_target.values():
        edge["measuredBy"] = measured_by
    return by_target


def _registry():
    """{service: (app port or None, proxy, status)} for every row in the registry."""
    return {
        item["name"]["S"]: (int(item["port"]["N"]) if "port" in item else None,
                            item.get("proxy", {}).get("S", "envoy"),
                            # A row without a status is READY: older templates write none.
                            item.get("status", {}).get("S", "READY"))
        for page in ddb.get_paginator("scan").paginate(TableName=REGISTRY_TABLE)
        for item in page["Items"]
    }


# Rows that are nodes even with no task: a service being created, and one
# whose create failed, so it can be seen until it is deleted.
SHOWN_WITHOUT_TASKS = ("CREATING", "FAILED")


def _status(name, rows, tasks):
    """The node's status: its row's, except that a mesh service being created
    is READY once Cloud Map lists a task of it, as the transformer then routes
    it. Edge proxy and load generators have no row, and are READY."""
    _, proxy, status = rows.get(name, (None, "envoy", "READY"))
    return "READY" if status == "CREATING" and proxy == "envoy" and tasks else status


def _kind(name, balanced):
    """What the node is: the edge proxy, a service behind an nlb or an alb, a load generator, or a service."""
    if name == "edge-proxy":
        return "edge"
    if name in balanced:
        return balanced[name][1]
    return "load" if name.endswith("-load") else "service"


def _read(task, balanced):
    """One task's {target: counters}: its Envoy's, or its app's if a load balancer fronts it."""
    service, ip = task
    if service in balanced:
        return _mark(_app_stats(ip, balanced[service][0]), "app")
    return _mark(_stats(ip), "envoy")


def _counters(tasks, balanced, nodes):
    """Every task's counters for each target that is a node, the tasks read side by side."""
    return [
        {"source": source, "task": ip, "target": target, **values}
        for (source, ip), by_target in zip(tasks, pool.map(lambda task: _read(task, balanced), tasks))
        for target, values in by_target.items()
        # "passthrough" is traffic leaving the mesh; a target that is not a
        # node is a service that was just deleted.
        if target in nodes
    ]


def handler(event, context):
    """GET /graph: every service in the mesh as a node, and each task's counters."""
    # This function also serves GET /services/{name}/replicas, which reads
    # the calling Envoys' admin endpoints and so has to run in the VPC too, and
    # the metrics routes, which sit beside it for the same callers.
    if event.get("resource") == "/services/{name}/replicas":
        return replicas.handler(event, context)
    if event.get("resource", "").startswith("/services/{name}/metrics"):
        return metrics.handler(event, context)
    tasks, rows = _tasks(), _registry()
    balanced = {name: (port, proxy) for name, (port, proxy, _) in rows.items()
                if proxy in ("nlb", "alb") and port is not None}
    tasks_per_service = Counter(service for service, _ in tasks)
    waiting = {name: 0 for name, (_, _, status) in rows.items()
               if status in SHOWN_WITHOUT_TASKS and name not in tasks_per_service}
    counters = _counters(tasks, balanced, tasks_per_service)
    _remember_counters(counters)

    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({
            "at": int(time.time() * 1000),
            "nodes": [{"id": name, "kind": _kind(name, balanced), "tasks": n, "status": _status(name, rows, n)}
                      for name, n in sorted({**waiting, **tasks_per_service}.items())],
            "counters": counters,
        }),
    }
