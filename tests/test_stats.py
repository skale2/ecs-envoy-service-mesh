"""bootstrap-extra.yaml keeps every Envoy stat the mesh reads, and little else.

What reads them:
  graph.py:52-54           STAT, off each Envoy's /stats (requests, 4xx/5xx, latency, zone routing)
  metrics.py:80-127        CloudWatch SEARCHes (the node and edge views, every caller and zone pair)
  cdk/lib/mesh/dashboard.ts:54-74   each service's CloudWatch dashboard
  DIAGNOSTICS below        the stats read through /stats to diagnose the ALB
                           idle-timeout race (dropped requests on the ALB path),
                           kept for the next 503 or p99 investigation
replicas.py reads /clusters, whose per-host counts are not stats, so the list
leaves it alone. No alarm reads Envoy's metrics (the mesh's 4 alarms are ECS
capacity), and the probes and load tests time themselves in Fortio.

fixtures/envoy-stats.txt is every stat Envoy creates for one service it calls,
so each name a reader asks for is checked to be one Envoy really creates.
"""
import os
import re
import sys

import pytest
import yaml

HERE = os.path.dirname(__file__)
ROOT = os.path.join(HERE, "..")
for var, value in (("NAMESPACE_ID", "ns-test"), ("REGISTRY_TABLE", "registry-test"),
                   ("AWS_DEFAULT_REGION", "us-west-2")):
    os.environ.setdefault(var, value)
sys.path.insert(0, os.path.join(ROOT, "service-api"))
import graph  # noqa: E402
import metrics  # noqa: E402

ZONES = ["us-west-2a", "us-west-2b"]
CLUSTER = "predict"  # the service fixtures/envoy-stats.txt holds the stats of


def _patterns():
    with open(os.path.join(ROOT, "envoy-sidecar", "bootstrap-extra.yaml")) as f:
        return yaml.safe_load(f)["stats_config"]["stats_matcher"]["inclusion_list"]["patterns"]


def kept(name):
    """Whether Envoy creates the stat: a full match of an RE2 pattern, or an exact name."""
    return any(re.fullmatch(p["safe_regex"]["regex"], name) if "safe_regex" in p else p["exact"] == name
               for p in _patterns())


def _fixture():
    with open(os.path.join(HERE, "fixtures", "envoy-stats.txt")) as f:
        return [line.strip() for line in f if line.strip() and not line.startswith("#")]


def _family(name):
    """A name with its response class and zone pair generalised: the fixture
    has the classes and zones its requests happened to produce."""
    name = re.sub(r"\.zone\.[^.]+\.[^.]+\.", ".zone.A.B.", name)
    return re.sub(r"_rq_[1-5]xx$", "_rq_Nxx", name)


def envoy_names(metric, classes):
    """The Envoy stats behind a CloudWatch metric. Envoy's default tag
    extractors take the cluster name, the HTTP prefix and the response class
    out of a stat's name, and the agent turns the dots into underscores."""
    zone = re.fullmatch(r"envoy_cluster_zone_(.+)_(.+)_upstream_rq_xx", metric)
    if zone:
        return [f"cluster.{CLUSTER}.zone.{zone[1]}.{zone[2]}.upstream_rq_{c}xx" for c in classes]
    for cw, envoy in (("envoy_cluster_circuit_breakers_default_", f"cluster.{CLUSTER}.circuit_breakers.default."),
                      ("envoy_cluster_", f"cluster.{CLUSTER}."), ("envoy_http_", "http.mesh_http."),
                      ("envoy_server_", "server.")):
        if metric.startswith(cw):
            stat = envoy + metric[len(cw):]
            return [stat[:-len("xx")] + f"{c}xx" for c in classes] if stat.endswith("_xx") else [stat]
    raise AssertionError(f"no Envoy stat known for {metric}")


def _searches(expressions):
    """(metric, classes) for each SEARCH. With no class asked for, a SEARCH
    of a by-class metric sums every class."""
    found = []
    for expression in expressions:
        for metric in re.findall(r'MetricName=\\?"(envoy_[a-z0-9_-]+)\\?"', expression):
            classes = re.findall(r'envoy\.response_code_class=\\?"(\d)\\?"', expression) or list("12345")
            found.append((metric, classes))
    return found


def _metrics_searches(monkeypatch):
    monkeypatch.setattr(metrics, "ZONES", ZONES)
    views = [metrics.queries("caller", None, 60), metrics.queries("caller", CLUSTER, 60)]
    return _searches(q["Expression"] for view in views for _, _, _, qs in view for q in qs if "Expression" in q)


def _dashboard_searches():
    with open(os.path.join(ROOT, "cdk", "lib", "mesh", "dashboard.ts")) as f:
        source = f.read()
    # Each search() call's second argument, the SEARCH's terms, is a template string.
    found = _searches(re.findall(r"search\(\w+, `([^`]*)`", source))
    # dashboard.ts:63 finds the zone pairs by free text, the 2xx of each.
    assert "zone upstream_rq_xx" in source
    found += [(f"envoy_cluster_zone_{a}_{b}_upstream_rq_xx", ["2"]) for a in ZONES for b in ZONES]
    return found


def test_every_stat_the_graph_reads_is_kept():
    read = [name for name in _fixture() if graph.STAT.match(name)]
    # total, 4xx, 5xx, time and the three zone-routing counters (4xx: no
    # request to predict came back 4xx, so the fixture has only 2xx and 5xx).
    assert len(read) >= 6
    assert all(kept(name) for name in read), [name for name in read if not kept(name)]
    assert kept(f"cluster.{CLUSTER}.upstream_rq_4xx")


@pytest.mark.parametrize("source", ["metrics", "dashboard"])
def test_every_cloudwatch_metric_read_comes_from_a_kept_stat(source, monkeypatch):
    searches = _metrics_searches(monkeypatch) if source == "metrics" else _dashboard_searches()
    assert len(searches) >= 8
    families = {_family(name) for name in _fixture()}
    for metric, classes in searches:
        for name in envoy_names(metric, classes):
            assert _family(name) in families, f"{metric}: Envoy has no stat {name}"
            assert kept(name), f"{metric} reads {name}, which bootstrap-extra.yaml drops"


# What the next 503 or p99 investigation reads through /stats: every stat read
# in the work that proved the ALB idle-timeout race.
DIAGNOSTICS = [f"cluster.{CLUSTER}.{stat}" for stat in (
    "upstream_cx_total", "upstream_cx_destroy", "upstream_cx_destroy_local", "upstream_cx_destroy_remote",
    "upstream_cx_destroy_local_with_active_rq", "upstream_cx_destroy_remote_with_active_rq", "upstream_cx_close_notify",
    "upstream_cx_idle_timeout", "upstream_cx_connect_fail", "upstream_cx_connect_timeout", "upstream_cx_none_healthy",
    "upstream_rq_completed", "upstream_rq_503", "upstream_rq_pending_total", "upstream_rq_pending_failure_eject",
    "upstream_rq_pending_overflow", "upstream_rq_timeout", "upstream_rq_rx_reset", "upstream_rq_tx_reset",
    "upstream_rq_retry", "upstream_rq_retry_success", "upstream_rq_retry_limit_exceeded",
    "upstream_cx_connect_ms", "upstream_cx_length_ms", "upstream_rq_per_cx",
)] + ["server.uptime", "server.concurrency", "server.main_thread.watchdog_miss", "server.worker_0.watchdog_miss",
      "http.mesh_http.downstream_rq_completed", "http.mesh_http.downstream_rq_time",
      "http.mesh_http.downstream_cx_active", "http.mesh_http.downstream_rq_active"]


def test_the_diagnostics_an_investigation_reads_are_kept():
    names = set(_fixture())
    for name in DIAGNOSTICS:
        assert name in names and kept(name), name
    assert kept("server.worker_3.watchdog_miss")
    # Sent for every cluster on every flush; /clusters lists the hosts instead.
    assert not kept(f"cluster.{CLUSTER}.membership_total") and not kept(f"cluster.{CLUSTER}.membership_change")


def test_envoy_s_verdict_on_each_config_file_is_kept():
    """refresh.py assembles cds.yaml and rds.yaml itself, so a file Envoy
    rejects has to show in /stats and CloudWatch, not only in Envoy's log."""
    names = set(_fixture())
    for manager in ("cluster_manager.cds", "listener_manager.lds", "http.mesh_http.rds.egress_route"):
        for verdict in ("success", "rejected", "failure"):
            assert f"{manager}.update_{verdict}" in names and kept(f"{manager}.update_{verdict}")
    for verdict in ("rejected", "failure"):
        assert kept(f"cluster.{CLUSTER}.update_{verdict}")
    # One per endpoints change of every cluster: too many series for what it says.
    assert not kept(f"cluster.{CLUSTER}.update_success") and not kept(f"cluster.{CLUSTER}.update_attempt")


def test_the_stats_nothing_reads_are_dropped():
    names = _fixture()
    dropped = [name for name in names if not kept(name)]
    # 288 stats for one upstream and the proxy itself; the readers, the
    # diagnostics and Envoy's verdicts on its config files need under 70.
    assert len(names) - len(dropped) <= 70
    for name in (f"cluster.{CLUSTER}.membership_degraded", f"cluster.{CLUSTER}.upstream_rq_200",
                 f"cluster.{CLUSTER}.upstream_cx_rx_bytes_total", f"cluster.{CLUSTER}.external.upstream_rq_5xx",
                 f"cluster.{CLUSTER}.zone.us-west-2a.us-west-2a.upstream_rq_time", "server.live",
                 "http.mesh_http.downstream_cx_total", "http.mesh_http.downstream_rq_2xx"):
        assert name in names and not kept(name), name


def test_it_merges_into_the_bootstrap_beside_admin_yaml():
    """entrypoint.sh hands Envoy admin.yaml and this file as one YAML document,
    which Envoy merges into envoy.yaml: so no top-level key of admin.yaml, and
    under stats_config only the matcher, leaving envoy.yaml's stats_tags."""
    sidecar = os.path.join(ROOT, "envoy-sidecar")
    with open(os.path.join(sidecar, "admin.yaml")) as a, open(os.path.join(sidecar, "bootstrap-extra.yaml")) as e:
        admin, extra = a.read(), e.read()
    assert admin.endswith("\n")
    merged = yaml.safe_load(admin + extra)
    assert set(merged) == set(yaml.safe_load(admin)) | {"stats_config"}
    assert list(merged["stats_config"]) == ["stats_matcher"]
    with open(os.path.join(sidecar, "Dockerfile")) as f:
        assert re.search(r"^COPY admin\.yaml bootstrap-extra\.yaml /etc/envoy/$", f.read(), re.M)
