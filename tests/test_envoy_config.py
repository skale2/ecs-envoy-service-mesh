"""envoy_config builds the four files every proxy reads."""
import os
import sys

import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "xds-transformer"))
import envoy_config as cfg  # noqa: E402

BALANCED = {"legacy": ("internal-legacy.elb.amazonaws.com", 8080)}
TASKS = {
    "predict": [
        {"ip": "10.0.36.198", "port": 4000, "az": "us-west-2b"},
        {"ip": "10.0.17.44", "port": 4000, "az": "us-west-2a"},
    ],
    "idle": [],
}


def test_a_mesh_service_reads_its_endpoints_from_its_own_file():
    cluster = cfg.build_clusters_config(["predict"], {})["resources"][0]
    assert cluster["type"] == "EDS"
    source = cluster["eds_cluster_config"]["eds_config"]["path_config_source"]
    assert source["path"] == "/etc/envoy/eds/predict.yaml"
    assert cluster["common_lb_config"]["zone_aware_lb_config"]["min_cluster_size"] == 1


def test_a_balanced_service_is_reached_through_its_load_balancer():
    cluster = cfg.build_clusters_config(["legacy"], BALANCED)["resources"][0]
    assert cluster["type"] == "STRICT_DNS"
    endpoint = cluster["load_assignment"]["endpoints"][0]["lb_endpoints"][0]["endpoint"]
    assert endpoint["address"]["socket_address"] == {
        "address": "internal-legacy.elb.amazonaws.com", "port_value": 8080}


def test_a_balancer_cluster_closes_idle_connections_before_an_alb_does():
    cluster = cfg.build_clusters_config(["legacy"], BALANCED)["resources"][0]
    options = cluster["typed_extension_protocol_options"]["envoy.extensions.upstreams.http.v3.HttpProtocolOptions"]
    assert options["common_http_protocol_options"]["idle_timeout"] == "50s"
    assert "http_protocol_options" in options["explicit_http_config"]


def test_a_mesh_cluster_keeps_envoys_default_idle_timeout():
    cluster = cfg.build_clusters_config(["predict"], {})["resources"][0]
    assert "typed_extension_protocol_options" not in cluster


def test_passthrough_comes_last_in_clusters_and_routes():
    clusters = cfg.build_clusters_config(["predict", "legacy"], BALANCED)["resources"]
    assert [c["name"] for c in clusters] == ["predict", "legacy", "passthrough"]
    hosts = cfg.build_routes_config(["predict"], "demo.mesh")["resources"][0]["virtual_hosts"]
    assert hosts[0]["domains"] == ["predict.demo.mesh", "predict.demo.mesh:*"]
    assert hosts[-1]["domains"] == ["*"]


def test_endpoints_are_grouped_by_zone_with_the_region():
    assignments = cfg.build_endpoints_config(TASKS, "us-west-2")["resources"]
    assert [a["cluster_name"] for a in assignments] == ["idle", "predict"]
    assert assignments[0]["endpoints"] == []
    localities = [e["locality"] for e in assignments[1]["endpoints"]]
    assert localities == [{"region": "us-west-2", "zone": "us-west-2a"},
                          {"region": "us-west-2", "zone": "us-west-2b"}]


def test_the_files_serialize_without_yaml_aliases():
    clusters = cfg.build_clusters_config(["predict", "legacy"], BALANCED)
    text = yaml.safe_dump(clusters, sort_keys=False, indent=4)
    assert "&id" not in text and "*id" not in text
