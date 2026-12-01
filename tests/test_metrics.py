"""metrics turns Envoy's CloudWatch stats into the node and edge series."""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("NAMESPACE_ID", "ns-test")
os.environ.setdefault("REGISTRY_TABLE", "registry-test")
os.environ.setdefault("MESH_ZONES", "us-west-2a,us-west-2b")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service-api"))
import metrics  # noqa: E402


@pytest.fixture(autouse=True)
def zones(monkeypatch):
    # Whichever test file imports metrics first reads MESH_ZONES, so set them here.
    monkeypatch.setattr(metrics, "ZONES", ["us-west-2a", "us-west-2b"])


BOTH = ["requests", "errors_4xx", "errors_5xx", "latency_p50", "latency_p99", "same_zone", "healthy_replicas"]
NOW = datetime(2026, 11, 19, 2, 10, 30, tzinfo=timezone.utc)


def returned(series):
    return {q["Id"]: q for _, _, _, qs in series for q in qs if q["ReturnData"]}


def test_the_node_and_edge_series_ids():
    assert [s[0] for s in metrics.queries("envoy-b", None, 60)] == BOTH + ["sent", "sent_5xx", "envoy_memory"]
    assert [s[0] for s in metrics.queries("envoy-a", "envoy-b", 60)] == \
        BOTH + ["connections", "in_flight", "connect_failures", "circuit_open"]


@pytest.mark.parametrize("target", [None, "envoy-b"])
def test_each_series_is_returned_once_and_every_id_is_unique(target):
    series = metrics.queries("envoy-a", target, 60)
    ids = [q["Id"] for _, _, _, qs in series for q in qs]
    assert len(ids) == len(set(ids))
    assert set(returned(series)) == {s[0] for s in series}


def test_the_node_counts_every_caller_and_the_edge_one():
    node = {q["Id"]: q["Expression"] for _, _, _, qs in metrics.queries("envoy-b", None, 60) for q in qs}
    edge = {q["Id"]: q["Expression"] for _, _, _, qs in metrics.queries("envoy-a", "envoy-b", 60) for q in qs}
    assert 'envoy.cluster_name="envoy-b"' in node["requests_s"] and 'mesh.service="' not in node["requests_s"]
    assert 'envoy.cluster_name="envoy-b" mesh.service="envoy-a"' in edge["requests_s"]
    assert 'mesh.service="envoy-b" envoy.http_conn_manager_prefix="mesh_http"' in node["sent_s"]
    assert node["requests"] == "requests_n / 60"


def test_a_counter_envoy_has_not_sent_reads_as_zero_where_there_is_traffic():
    edge = {q["Id"]: q["Expression"] for _, _, _, qs in metrics.queries("envoy-a", "envoy-b", 300) for q in qs}
    assert edge["errors_4xx_n"] == "SUM([SUM(errors_4xx_s), requests_n * 0])"
    assert edge["errors_4xx"] == "errors_4xx_n / 300"


def test_same_zone_is_answers_from_the_caller_s_own_zone_over_all_answers():
    qs = {q["Id"]: q["Expression"] for q in metrics._same_zone('envoy.cluster_name="envoy-b"', 60)[3]}
    assert "envoy_cluster_zone_us-west-2a_us-west-2b_upstream_rq_xx" in qs["z0_1_s"]
    assert qs["same_zone"] == "IF((z0_0 + z0_1 + z1_0 + z1_1) > 0, 100 * (z0_0 + z1_1) / (z0_0 + z0_1 + z1_0 + z1_1))"


def test_the_window_leaves_out_the_minutes_still_arriving():
    assert metrics.window(60, NOW, 60) == (datetime(2026, 11, 19, 1, 8, tzinfo=timezone.utc),
                                           datetime(2026, 11, 19, 2, 8, tzinfo=timezone.utc))
    assert metrics.window(720, NOW, 300)[1] == datetime(2026, 11, 19, 2, 5, tzinfo=timezone.utc)


class FakeCloudWatch:
    def __init__(self, values, dashboards=()):
        self.values, self.dashboards, self.calls = values, dashboards, []

    def get_metric_data(self, MetricDataQueries, StartTime, EndTime, ScanBy):
        self.calls.append((MetricDataQueries, StartTime, EndTime))
        return {"MetricDataResults": [
            {"Id": id, "Timestamps": [StartTime + timedelta(minutes=i) for i, _ in enumerate(vals)], "Values": vals}
            for id, vals in self.values.items()]}

    def list_dashboards(self, DashboardNamePrefix):
        names = [d for d in self.dashboards if d.startswith(DashboardNamePrefix)]
        return {"DashboardEntries": [{"DashboardName": d} for d in names]}


@pytest.fixture
def mesh(monkeypatch):
    monkeypatch.setattr(metrics, "_mesh_services", lambda: {"envoy-a", "envoy-b", "nlb-a", "edge-proxy"})
    monkeypatch.setattr(metrics, "_proxy", lambda name: "nlb" if name == "nlb-a" else "envoy")
    monkeypatch.setattr(metrics, "datetime", type("D", (datetime,), {"now": staticmethod(lambda tz=None: NOW)}))


def call(name, target=None, minutes=None):
    resp = metrics.handler({"pathParameters": {"name": name, **({"target": target} if target else {})},
                            "queryStringParameters": {"minutes": minutes} if minutes else None}, None)
    return resp["statusCode"], json.loads(resp["body"])


def test_the_response_is_the_contract_s_shape(mesh, monkeypatch):
    cw = FakeCloudWatch({"requests": [1990.4, 1992.0], "latency_p99": [11.07]}, dashboards=["mesh-envoy-b"])
    monkeypatch.setattr(metrics, "cw", cw)
    code, body = call("envoy-a", "envoy-b", "5")
    assert code == 200
    assert {k: body[k] for k in ("service", "target", "periodSeconds", "from", "to")} == {
        "service": "envoy-a", "target": "envoy-b", "periodSeconds": 60,
        "from": "2026-11-19T02:03:00Z", "to": "2026-11-19T02:08:00Z"}
    series = {s["id"]: s for s in body["series"]}
    assert series["requests"]["points"][:3] == [["2026-11-19T02:03:00Z", 1990.4], ["2026-11-19T02:04:00Z", 1992.0],
                                                ["2026-11-19T02:05:00Z", None]]
    assert len(series["requests"]["points"]) == 5
    assert series["errors_4xx"]["points"][0] == ["2026-11-19T02:03:00Z", None]
    assert series["latency_p99"]["unit"] == "ms"
    assert body["cloudwatchDashboard"] is None


def test_a_service_with_a_dashboard_links_it(mesh, monkeypatch):
    monkeypatch.setattr(metrics, "cw", FakeCloudWatch({}, dashboards=["mesh-envoy-b", "mesh-envoy-b-load"]))
    assert call("envoy-b")[1]["cloudwatchDashboard"] == (
        "https://us-west-2.console.aws.amazon.com/cloudwatch/home?region=us-west-2#dashboards/dashboard/mesh-envoy-b")


@pytest.mark.parametrize("minutes, period, points", [("1", 60, 5), ("100000", 300, 288), (None, 60, 60)])
def test_minutes_is_clamped(mesh, monkeypatch, minutes, period, points):
    monkeypatch.setattr(metrics, "cw", FakeCloudWatch({}))
    body = call("envoy-b", minutes=minutes)[1]
    assert body["periodSeconds"] == period and len(body["series"][0]["points"]) == points


def test_errors(mesh, monkeypatch):
    monkeypatch.setattr(metrics, "cw", FakeCloudWatch({}))
    assert call("nosuch")[0] == 404
    assert call("envoy-a", "nosuch")[0] == 404
    assert call("nlb-a", "envoy-b")[0] == 409
    assert call("envoy-a", "nlb-a")[0] == 200
    assert call("edge-proxy", "envoy-b")[0] == 200
    assert call("envoy-b", minutes="ten")[0] == 400
