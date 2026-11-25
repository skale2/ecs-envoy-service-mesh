"""Envoy's config, as plain dicts in its v3 API.

transformer.py builds it from the registry and Cloud Map, and aws_io writes it
to the S3 bucket as YAML: as the four whole-mesh files below, and as the
per-service shards under mesh/xds/ that the same pieces make up. A proxy puts
its own copy of these files together from the shards its manifest names:

    cds.yaml   the clusters, one per service, and the passthrough
    eds.yaml   each service's tasks, grouped by zone; a proxy keeps them as
               eds/<service>.yaml, the file each cluster points at
    lds.yaml   the listener on :15000
    rds.yaml   the routes, from Host header to cluster
"""

ENVOY_PORT = 15000
CONFIG_DIR = "/etc/envoy"

CLUSTER = "type.googleapis.com/envoy.config.cluster.v3.Cluster"
LOAD_ASSIGNMENT = "type.googleapis.com/envoy.config.endpoint.v3.ClusterLoadAssignment"
LISTENER = "type.googleapis.com/envoy.config.listener.v3.Listener"
ROUTES = "type.googleapis.com/envoy.config.route.v3.RouteConfiguration"
HTTP_CONNECTION_MANAGER = ("type.googleapis.com/envoy.extensions.filters.network."
                           "http_connection_manager.v3.HttpConnectionManager")
ROUTER = "type.googleapis.com/envoy.extensions.filters.http.router.v3.Router"
HTTP_PROTOCOL_OPTIONS = "type.googleapis.com/envoy.extensions.upstreams.http.v3.HttpProtocolOptions"
# Under an ALB's default idle timeout of 60 s; see build_balancer_cluster.
BALANCER_IDLE_TIMEOUT = "50s"


# ---------------------------------------------------------------------------
# cds.yaml: the clusters
# ---------------------------------------------------------------------------

def build_clusters_config(names, balanced):
    """One cluster per service, plus a passthrough for everything outside the mesh.

    A service in `balanced`, {name: (DNS name, port)}, has no sidecar and is
    reached through the load balancer in front of it.
    """
    clusters = [service_cluster(name, balanced) for name in names]
    clusters.append(build_passthrough_cluster())
    return {"resources": clusters}


def service_cluster(name, balanced):
    if name in balanced:
        address, port = balanced[name]
        return build_balancer_cluster(name, address, port)
    return build_cluster(name)


def build_cluster(name):
    """A mesh service. Its endpoints live in a file of their own, so a deploy
    changes only that file and Envoy updates the hosts in place."""
    return {
        "@type": CLUSTER,
        "name": name,
        "type": "EDS",
        "eds_cluster_config": {"eds_config": from_file(f"eds/{name}.yaml")},
        "connect_timeout": "0.25s",
        "lb_policy": "ROUND_ROBIN",
        "circuit_breakers": circuit_breakers(),
        # Envoy routes zone-aware only for upstreams of 6 hosts or more by
        # default, and a service here often has 2.
        "common_lb_config": {"zone_aware_lb_config": {"min_cluster_size": 1}},
    }


def build_balancer_cluster(name, address, port):
    """A service behind a load balancer of its own. Envoy re-resolves the
    balancer's DNS name (STRICT_DNS), and the balancer picks the task."""
    return {
        "@type": CLUSTER,
        "name": name,
        "type": "STRICT_DNS",
        "dns_lookup_family": "V4_ONLY",
        "connect_timeout": "0.25s",
        "lb_policy": "ROUND_ROBIN",
        "circuit_breakers": circuit_breakers(),
        # A load balancer closes a keep-alive connection once it has been idle
        # for its idle timeout, 60 s on an ALB by default, while Envoy keeps an
        # idle upstream connection for an hour. A request sent on a connection
        # the balancer is closing at that moment fails with a 503. Envoy closes
        # idle connections itself at 50 s, before the balancer does.
        "typed_extension_protocol_options": {
            "envoy.extensions.upstreams.http.v3.HttpProtocolOptions": {
                "@type": HTTP_PROTOCOL_OPTIONS,
                "common_http_protocol_options": {"idle_timeout": BALANCER_IDLE_TIMEOUT},
                "explicit_http_config": {"http_protocol_options": {}},
            },
        },
        "load_assignment": {
            "cluster_name": name,
            "endpoints": [{"lb_endpoints": [endpoint(address, port)]}],
        },
    }


def build_passthrough_cluster():
    """Anything outside the mesh goes to the address the app dialed, which
    iptables recorded before redirecting the connection (ORIGINAL_DST)."""
    return {
        "@type": CLUSTER,
        "name": "passthrough",
        "type": "ORIGINAL_DST",
        "connect_timeout": "5s",
        "lb_policy": "CLUSTER_PROVIDED",
    }


def circuit_breakers():
    """Limits well past anything one task generates. Envoy's defaults (1,024
    requests in flight per upstream) answer a busy load test with 503s."""
    return {"thresholds": [{
        "max_connections": 100000,
        "max_pending_requests": 100000,
        "max_requests": 100000,
    }]}


# ---------------------------------------------------------------------------
# eds.yaml: the endpoints
# ---------------------------------------------------------------------------

def build_endpoints_config(endpoints, region):
    """Every service's tasks, from {service: [{ip, port, az}, ...]}.

    A service with no tasks still gets an entry, so its callers get a clean 503.
    """
    assignments = []
    for name in sorted(endpoints):
        assignments.append(build_load_assignment(name, endpoints[name], region))
    return {"resources": assignments}


def build_load_assignment(name, tasks, region):
    """One service's tasks, grouped by zone for zone-aware routing.

    The localities must match the proxies' own exactly, region included.
    """
    by_zone = {}
    for task in tasks:
        by_zone.setdefault(task["az"], []).append(endpoint(task["ip"], task["port"]))

    localities = []
    for zone in sorted(by_zone):
        localities.append({
            "locality": {"region": region, "zone": zone},
            "lb_endpoints": by_zone[zone],
        })
    return {"@type": LOAD_ASSIGNMENT, "cluster_name": name, "endpoints": localities}


# ---------------------------------------------------------------------------
# lds.yaml: the listener
# ---------------------------------------------------------------------------

def build_listeners_config():
    """0.0.0.0:15000, where iptables sends a sidecar's outbound traffic and the
    edge NLB sends traffic from outside the mesh."""
    listener = {
        "@type": LISTENER,
        "name": "mesh_listener",
        # nosec B104: Envoy binds all interfaces to receive intercepted traffic.
        "address": {"socket_address": {"address": "0.0.0.0", "port_value": ENVOY_PORT}},
        # Recovers the address the app dialed, for the passthrough cluster.
        "use_original_dst": True,
        "filter_chains": [{"filters": [{
            "name": "envoy.filters.network.http_connection_manager",
            "typed_config": {
                "@type": HTTP_CONNECTION_MANAGER,
                "stat_prefix": "mesh_http",
                "rds": {
                    "config_source": from_file("rds.yaml"),
                    "route_config_name": "egress_route",
                },
                "http_filters": [{
                    "name": "envoy.filters.http.router",
                    "typed_config": {"@type": ROUTER},
                }],
            },
        }]}],
    }
    return {"resources": [listener]}


# ---------------------------------------------------------------------------
# rds.yaml: the routes
# ---------------------------------------------------------------------------

def build_routes_config(names, mesh_domain):
    """A virtual host per service, matched by Host header; anything else
    passes through, so a sidecar never blocks traffic leaving the mesh."""
    hosts = [service_host(name, mesh_domain) for name in names]
    hosts.append(passthrough_host())
    return {"resources": [{**route_configuration(), "virtual_hosts": hosts}]}


def service_host(name, mesh_domain):
    # A call to name:8080 carries the port in its Host header, and Envoy
    # matches "name" and "name:port" as different domains.
    return virtual_host(name, [f"{name}.{mesh_domain}", f"{name}.{mesh_domain}:*"], name)


def passthrough_host():
    return virtual_host("passthrough", ["*"], "passthrough")


def route_configuration():
    """The route table, without its virtual hosts."""
    return {"@type": ROUTES, "name": "egress_route"}


def virtual_host(name, domains, cluster):
    return {
        "name": name,
        "domains": domains,
        "routes": [{"match": {"prefix": "/"}, "route": {"cluster": cluster}}],
    }


# ---------------------------------------------------------------------------
# Pieces more than one file uses
# ---------------------------------------------------------------------------

def endpoint(address, port):
    socket = {"address": address, "port_value": port}
    return {"endpoint": {"address": {"socket_address": socket}}}


def from_file(name):
    """A config source that Envoy reads from a file and reloads when it's replaced."""
    return {"path_config_source": {"path": f"{CONFIG_DIR}/{name}"}}
