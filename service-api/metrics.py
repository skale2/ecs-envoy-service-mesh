"""GET /services/{name}/metrics[/{target}]: Envoy's own metrics, as time series.

Every Envoy sends its stats to the CloudWatch agent beside it, which
publishes them each minute in /ecs/envoy-mesh/StatsD. A cluster's stats
carry two dimensions: mesh.service, the Envoy's own service, and
envoy.cluster_name, the service it calls. So one pair of values is an edge
of the mesh, and a service's callers are every mesh.service whose
envoy.cluster_name is that service.

The node view is a service as the mesh's Envoys see it: what every caller's
Envoy (the edge proxy's included) sends it, and what it sends through its
own Envoy. A callee's own Envoy never sees its inbound traffic, because
iptables hands Envoy outbound connections only. The edge view is one
service's Envoys calling one target. Every series is one of Envoy's own
stats; nothing here is a metric of its own.
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import boto3

NAMESPACE_ID = os.environ["NAMESPACE_ID"]
REGISTRY_TABLE = os.environ["REGISTRY_TABLE"]
ZONES = [z for z in os.environ.get("MESH_ZONES", "").split(",") if z]
REGION = os.environ.get("AWS_REGION", "us-west-2")
NS = "/ecs/envoy-mesh/StatsD"
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
# The newest minutes are still arriving from the agents, and a partial
# minute would read as a drop in traffic.
SETTLE = timedelta(minutes=2)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

sd = boto3.client("servicediscovery")
ddb = boto3.client("dynamodb")
cw = boto3.client("cloudwatch")

# The dimension sets the agent publishes, as SEARCH schemas.
EDGE = "envoy.cluster_name,mesh.service,metric_type"
EDGE_BY_CLASS = "envoy.cluster_name,envoy.response_code_class,mesh.service,metric_type"
LISTENER = "envoy.http_conn_manager_prefix,mesh.service,metric_type"
LISTENER_BY_CLASS = "envoy.http_conn_manager_prefix,envoy.response_code_class,mesh.service,metric_type"
SERVER = "mesh.service,metric_type"


def _search(schema, name, where, stat, period):
    return f"SEARCH('{{{NS},{schema}}} MetricName=\"{name}\" {where}', '{stat}', {period})"


def queries(source, target, period):
    """[(id, label, unit, [MetricDataQuery])] for one view, where the query
    whose Id is the series id is the series. `target` None is the node view."""
    node = target is None
    calls = f'envoy.cluster_name="{source}"' if node else f'envoy.cluster_name="{target}" mesh.service="{source}"'
    sends = f'mesh.service="{source}" envoy.http_conn_manager_prefix="mesh_http"'
    c4, c5 = 'envoy.response_code_class="4"', 'envoy.response_code_class="5"'

    def agg(id, label, unit, fn, schema, name, stat, where, then=""):
        return (id, label, unit, [
            {"Id": f"{id}_s", "Expression": _search(schema, name, where, stat, period), "ReturnData": False},
            {"Id": id, "Expression": f"{fn}({id}_s) {then}".strip(), "ReturnData": True}])

    # Envoy sends a counter only once it has counted something. Summed with
    # zeros at the timestamps of a basis that does report (this edge's or
    # node's request counter), a counter with no metric yet reads as zero
    # wherever there is traffic. (FILL on an empty SEARCH can fail instead.)
    def rate(id, label, schema, name, where, basis=None, unit="req/s"):
        total = f"SUM([SUM({id}_s), {basis} * 0])" if basis else f"SUM({id}_s)"
        return (id, label, unit, [
            {"Id": f"{id}_s", "Expression": _search(schema, name, where, "Sum", period), "ReturnData": False},
            {"Id": f"{id}_n", "Expression": total, "ReturnData": False},
            {"Id": id, "Expression": f"{id}_n / {period}", "ReturnData": True}])

    worst = " (slowest caller)" if node else ""
    series = [
        rate("requests", "Requests from all callers" if node else "Requests", EDGE,
             "envoy_cluster_upstream_rq_total", calls),
        rate("errors_4xx", "4xx responses", EDGE_BY_CLASS, "envoy_cluster_upstream_rq_xx", f"{calls} {c4}",
             "requests_n"),
        rate("errors_5xx", "5xx responses", EDGE_BY_CLASS, "envoy_cluster_upstream_rq_xx", f"{calls} {c5}",
             "requests_n"),
        agg("latency_p50", f"Latency p50{worst}", "ms", "MAX", EDGE, "envoy_cluster_upstream_rq_time", "p50", calls),
        agg("latency_p99", f"Latency p99{worst}", "ms", "MAX", EDGE, "envoy_cluster_upstream_rq_time", "p99", calls),
        _same_zone(calls, period),
        # MAX, not AVG: every Envoy in the mesh reports this gauge for every
        # service, and AVG counts the series of services gone quiet as zeros.
        agg("healthy_replicas", "Healthy replicas", "replicas", "MAX", EDGE,
            "envoy_cluster_membership_healthy", "Average", calls),
    ]
    if node:
        return series + [
            rate("sent", "Requests it sends", LISTENER, "envoy_http_downstream_rq_total", sends),
            rate("sent_5xx", "5xx on requests it sends", LISTENER_BY_CLASS, "envoy_http_downstream_rq_xx",
                 f"{sends} {c5}", "sent_n"),
            agg("envoy_memory", "Envoy memory per task", "MB", "AVG", SERVER, "envoy_server_memory_allocated",
                "Average", f'mesh.service="{source}"', then="/ 1048576"),
        ]
    breakers = [q for kind in ("rq", "rq_pending", "cx") for q in (
        {"Id": f"cb_{kind}_s", "ReturnData": False, "Expression": _search(
            EDGE, f"envoy_cluster_circuit_breakers_default_{kind}_open", calls, "Maximum", period)},
        {"Id": f"cb_{kind}", "ReturnData": False, "Expression": f"MAX(cb_{kind}_s)"})]
    return series + [
        agg("connections", "Open connections per caller task", "connections", "AVG", EDGE,
            "envoy_cluster_upstream_cx_active", "Average", calls),
        agg("in_flight", "Requests in flight per caller task", "requests", "AVG", EDGE,
            "envoy_cluster_upstream_rq_active", "Average", calls),
        rate("connect_failures", "Connection failures", EDGE, "envoy_cluster_upstream_cx_connect_fail", calls,
             "requests_n", unit="per s"),
        ("circuit_open", "Circuit breaker open", "0/1",
         breakers + [{"Id": "circuit_open", "Expression": "MAX([cb_rq, cb_rq_pending, cb_cx])", "ReturnData": True}]),
    ]


def _same_zone(calls, period):
    """The share of answers that came from a replica in the caller's own zone.

    Envoy counts every answer under zone.<caller's zone>.<replica's zone>, so
    this is where requests landed, not where Envoy meant to send them."""
    pairs = [(f"z{i}_{j}", a, b) for i, a in enumerate(ZONES) for j, b in enumerate(ZONES)]
    qs = [q for id, a, b in pairs for q in (
        {"Id": f"{id}_s", "ReturnData": False, "Expression": _search(
            EDGE_BY_CLASS, f"envoy_cluster_zone_{a}_{b}_upstream_rq_xx", calls, "Sum", period)},
        {"Id": id, "ReturnData": False, "Expression": f"SUM([SUM({id}_s), requests_n * 0])"})]
    same = " + ".join(f"z{i}_{i}" for i in range(len(ZONES))) or "0"
    total = " + ".join(id for id, _, _ in pairs) or "0"
    qs.append({"Id": "same_zone", "ReturnData": True,
               "Expression": f"IF(({total}) > 0, 100 * ({same}) / ({total}))"})
    return ("same_zone", "Answered in the caller's zone", "%", qs)


def window(minutes, now, period):
    """(start, end) of the last `minutes` that have settled, ending on a period boundary."""
    end = now - SETTLE
    end = end.replace(second=0, microsecond=0) - timedelta(minutes=end.minute % (period // 60))
    return end - timedelta(minutes=minutes), end


def assemble(series, results, start, end, period):
    """The contract's series list: a point for every period from start to
    end, None where CloudWatch has none."""
    values = {}
    for r in results:
        values.setdefault(r["Id"], {}).update(
            (int(ts.timestamp()), v) for ts, v in zip(r["Timestamps"], r["Values"]))
    grid = range(int(start.timestamp()), int(end.timestamp()), period)
    return [{"id": id, "label": label, "unit": unit,
             "points": [[_iso(datetime.fromtimestamp(t, timezone.utc)), _round(values.get(id, {}).get(t))]
                        for t in grid]}
            for id, label, unit, _ in series]


def _round(v):
    return None if v is None else round(v, 3)


def _iso(t):
    return t.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _resp(code, body):
    return {"statusCode": code, "headers": {"Content-Type": "application/json"}, "body": json.dumps(body)}


def _mesh_services():
    """Every service Cloud Map has in the mesh's namespace."""
    return {s["Name"] for page in sd.get_paginator("list_services").paginate(
                Filters=[{"Name": "NAMESPACE_ID", "Values": [NAMESPACE_ID]}])
            for s in page["Services"]}


def _proxy(name):
    """The service's proxy, from its registry row: envoy, nlb or alb."""
    item = ddb.get_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}}).get("Item") or {}
    return item.get("proxy", {}).get("S", "envoy")


def _dashboard(name):
    """The console URL of the service's CloudWatch dashboard, or None if it has none."""
    dashboard = f"mesh-{name}"
    entries = cw.list_dashboards(DashboardNamePrefix=dashboard)["DashboardEntries"]
    if not any(e["DashboardName"] == dashboard for e in entries):
        return None
    return f"https://{REGION}.console.aws.amazon.com/cloudwatch/home?region={REGION}#dashboards/dashboard/{dashboard}"


def _metric_data(metric_queries, start, end):
    """Every page of GetMetricData's results; a query CloudWatch has messages about is logged."""
    results, kw = [], {}
    while True:
        page = cw.get_metric_data(MetricDataQueries=metric_queries,
                                  StartTime=start, EndTime=end, ScanBy="TimestampAscending", **kw)
        results += page["MetricDataResults"]
        for r in page["MetricDataResults"]:
            if r.get("Messages"):
                logger.warning(json.dumps({"query": r["Id"], "messages": r["Messages"]}))
        if not page.get("NextToken"):
            return results
        kw["NextToken"] = page["NextToken"]


def handler(event, context):
    """GET /services/{name}/metrics[/{target}]?minutes=: the node view, or the edge view to `target`."""
    params = event.get("pathParameters") or {}
    name, target = params.get("name", ""), params.get("target")
    try:
        minutes = min(max(int((event.get("queryStringParameters") or {}).get("minutes", 60)), 5), 1440)
    except ValueError:
        return _resp(400, {"error": "minutes must be a whole number"})

    known = _mesh_services()
    for svc in filter(None, (name, target)):
        if not NAME_RE.match(svc) or svc not in known:
            return _resp(404, {"error": f"service '{svc}' is not in the mesh"})
    if target is not None and _proxy(name) in ("nlb", "alb"):
        return _resp(409, {"error": f"service '{name}' is behind its own load balancer, "
                                    "so no Envoy measures its calls"})

    period = 60 if minutes <= 360 else 300
    start, end = window(minutes, datetime.now(timezone.utc), period)
    series = queries(name, target, period)
    results = _metric_data([q for _, _, _, qs in series for q in qs], start, end)
    return _resp(200, {
        "service": name, "target": target, "periodSeconds": period,
        "from": _iso(start), "to": _iso(end),
        "series": assemble(series, results, start, end, period),
        "cloudwatchDashboard": _dashboard(name),
    })
