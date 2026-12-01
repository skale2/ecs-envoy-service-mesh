"""GET /services/{name}/replicas: a service's replicas, as every caller's Envoy sees them.

Every Envoy that calls a service balances its own requests across that
service's replicas: the edge proxy's for traffic from outside the mesh, a
load generator's for a load test, a mesh service's for its own calls.
Envoy's /clusters lists every host it can send a cluster's requests to, with
how many it has sent there (rq_total) and any health flags set on it. This
reads that off every task that has called the service, and off the edge
proxy, which lists every replica even before anything calls it, and sums
the counts per replica.

A service behind its own load balancer has no replicas in any Envoy's view,
only the balancer's addresses, so it gets a 409.

It runs in the VPC function that serves GET /graph, the one place the admin
endpoints can be reached from.
"""
import json
import os
import urllib.request
from datetime import datetime, timezone

import boto3

REGISTRY_TABLE = os.environ["REGISTRY_TABLE"]
ADMIN_PORT = 9901
EDGE_SERVICE = "edge-proxy"

ddb = boto3.client("dynamodb")


def parse_clusters(body, cluster):
    """{address: {"requests", "healthy"}} for one cluster's hosts in a /clusters body.

    Each host line reads "<cluster>::<address>::<stat>::<value>". The
    cluster's own lines (its name, circuit breakers) carry neither stat.
    "healthy" is Envoy's word for a host with no health flag set."""
    hosts = {}
    for line in body.splitlines():
        name, _, rest = line.partition("::")
        parts = rest.rsplit("::", 2)
        if name != cluster or len(parts) != 3:
            continue
        address, stat, value = parts
        if stat == "rq_total":
            hosts.setdefault(address, {"requests": 0, "healthy": True})["requests"] = int(value)
        elif stat == "health_flags":
            hosts.setdefault(address, {"requests": 0, "healthy": True})["healthy"] = value == "healthy"
    return hosts


def merge(views):
    """One replica list from every task's view: requests summed, and
    healthy only if no task has a flag set on it."""
    replicas = {}
    for view in views:
        for address, host in view.items():
            replica = replicas.setdefault(address, {"address": address, "requests": 0, "healthy": True})
            replica["requests"] += host["requests"]
            replica["healthy"] = replica["healthy"] and host["healthy"]
    return sorted(replicas.values(), key=lambda r: r["address"])


def viewers(tasks, stats, name):
    """The IPs whose /clusters to read: every task whose Envoy has sent
    `name` a request, and every edge proxy task. `stats` is graph._stats's
    answer for each of `tasks`, in order."""
    return [ip for (service, ip), by_target in zip(tasks, stats)
            if service == EDGE_SERVICE or by_target.get(name, {}).get("requests")]


def _graph():
    # graph imports this module, so this one imports graph when it runs.
    import graph
    return graph


def _viewer_ips(name):
    """viewers() among the mesh's tasks, from the last /graph's counters if
    they are recent, or else from every task's stats, read now."""
    graph = _graph()
    tasks = graph._tasks()
    counters = graph.recent_counters()
    if counters is None:
        stats = list(graph.pool.map(lambda task: graph._stats(task[1]), tasks))
    else:
        # The last /graph read the same stats seconds ago; use those.
        by_ip = {}
        for c in counters:
            by_ip.setdefault(c["task"], {})[c["target"]] = {"requests": c["requests"]}
        stats = [by_ip.get(ip, {}) for _, ip in tasks]
    return viewers(tasks, stats, name)


def _clusters(ip):
    """One task's Envoy /clusters, or None if it doesn't answer."""
    url = f"http://{ip}:{ADMIN_PORT}/clusters"
    try:
        with urllib.request.urlopen(url, timeout=2) as r:  # nosec B310 - fixed http URL to a task IP
            return r.read().decode()
    except OSError:
        return None  # starting or stopping


def _resp(code, body):
    return {"statusCode": code, "headers": {"Content-Type": "application/json"}, "body": json.dumps(body)}


def handler(event, context):
    """GET /services/{name}/replicas."""
    name = event["pathParameters"]["name"]
    item = ddb.get_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}}).get("Item")
    if not item:
        return _resp(404, {"error": f"service '{name}' is not in the mesh"})
    proxy = item.get("proxy", {}).get("S", "envoy")
    if proxy in ("nlb", "alb"):
        return _resp(409, {"error": f"service '{name}' is behind its own {proxy.upper()}, "
                                    "so no Envoy has a per-replica view of it"})

    bodies = [b for b in _graph().pool.map(_clusters, _viewer_ips(name)) if b is not None]
    if not bodies:
        return _resp(503, {"error": "no Envoy that calls it answered"})
    return _resp(200, {
        "service": name,
        "seenBy": "every caller",
        "replicas": merge(parse_clusters(body, name) for body in bodies),
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    })
