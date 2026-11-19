"""GET /services/{name}/replicas: a service's replicas, as the edge proxy sees them.

Traffic from outside the mesh enters through the edge proxy, which balances
it across the service's replicas. Envoy's /clusters lists every host it can
send a cluster's requests to, with how many it has sent there (rq_total) and
any health flags set on it. This reads that off every edge proxy task and
sums the counts per replica.

A service behind its own load balancer has no replicas in the edge proxy's
view, only the balancer's addresses, so it gets a 409.

It runs in the VPC function that serves GET /graph, the one place the admin
endpoints can be reached from.
"""
import json
import os
import urllib.request
from datetime import datetime, timezone

import boto3

NAMESPACE_ID = os.environ["NAMESPACE_ID"]
REGISTRY_TABLE = os.environ["REGISTRY_TABLE"]
ADMIN_PORT = 9901
EDGE_SERVICE = "edge-proxy"

sd = boto3.client("servicediscovery")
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
    """One replica list from every edge task's view: requests summed, and
    healthy only if no edge task has a flag set on it."""
    replicas = {}
    for view in views:
        for address, host in view.items():
            replica = replicas.setdefault(address, {"address": address, "requests": 0, "healthy": True})
            replica["requests"] += host["requests"]
            replica["healthy"] = replica["healthy"] and host["healthy"]
    return sorted(replicas.values(), key=lambda r: r["address"])


def _edge_ips():
    services = [s for page in sd.get_paginator("list_services").paginate(
                    Filters=[{"Name": "NAMESPACE_ID", "Values": [NAMESPACE_ID]}])
                for s in page["Services"] if s["Name"] == EDGE_SERVICE]
    return [inst["Attributes"]["AWS_INSTANCE_IPV4"]
            for service in services
            for page in sd.get_paginator("list_instances").paginate(ServiceId=service["Id"])
            for inst in page["Instances"]
            if "AWS_INSTANCE_IPV4" in inst["Attributes"]]


def _clusters(ip):
    try:
        with urllib.request.urlopen(f"http://{ip}:{ADMIN_PORT}/clusters", timeout=2) as r:  # nosec B310 - fixed http URL to a task IP
            return r.read().decode()
    except OSError:
        return None  # starting or stopping


def _resp(code, body):
    return {"statusCode": code, "headers": {"Content-Type": "application/json"}, "body": json.dumps(body)}


def handler(event, context):
    name = event["pathParameters"]["name"]
    item = ddb.get_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}}).get("Item")
    if not item:
        return _resp(404, {"error": f"service '{name}' is not in the mesh"})
    proxy = item.get("proxy", {}).get("S", "envoy")
    if proxy in ("nlb", "alb"):
        return _resp(409, {"error": f"service '{name}' is behind its own {proxy.upper()}, "
                                    "so the edge proxy has no per-replica view of it"})

    bodies = [b for b in map(_clusters, _edge_ips()) if b is not None]
    if not bodies:
        return _resp(503, {"error": "no edge proxy task answered"})
    return _resp(200, {
        "service": name,
        "seenBy": EDGE_SERVICE,
        "replicas": merge(parse_clusters(body, name) for body in bodies),
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    })
