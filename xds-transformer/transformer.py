"""The mesh's control plane: one AWS Lambda function.

It reads which services exist (the registry, in DynamoDB) and where their tasks
are (AWS Cloud Map), turns that into Envoy config, and writes it to S3, where
every proxy in the mesh picks it up.
"""

import logging
import os

import aws_io
from envoy_config import (
    build_clusters_config,
    build_endpoints_config,
    build_listeners_config,
    build_routes_config,
)

BUCKET = os.environ["S3_BUCKET"]
NAMESPACE_ID = os.environ["CLOUDMAP_NAMESPACE_ID"]
REGISTRY_TABLE = os.environ["REGISTRY_TABLE"]
MESH_DOMAIN = os.environ["MESH_DOMAIN"]
REGION = os.environ["AWS_REGION"]
CLUSTER = os.environ["CLUSTER_ARN"]

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def handler(event, context):
    """Re-derive the whole mesh, whatever woke the function up.

    A task starting or stopping, a registry write and a one-minute schedule all
    land here, and the event is never read: deriving everything makes the
    function idempotent, so a missed event costs only latency.
    """
    services = {name: s for name, s in aws_io.read_registry(REGISTRY_TABLE).items() if routable(s) or starting(s)}
    generate_and_upload(services)
    return {"statusCode": 200, "body": f"generated config for {len(services)} services"}


def routable(service):
    """Whether callers can be sent to a service: its stack has made it READY,
    or it is UPDATING and still serving, and its row holds what a route needs,
    a port, and an address if a load balancer fronts it. A service that is
    FAILED or DELETING is left out; one that is CREATING, see starting."""
    return (service["status"] in ("READY", "UPDATING") and service["port"] is not None
            and (service["proxy"] == "envoy" or service["address"] is not None))


def starting(service):
    """Whether a service is still being created, behind its own sidecars: it
    is routed once Cloud Map lists one of its tasks, without waiting for its
    stack to finish."""
    return service["status"] == "CREATING" and service["port"] is not None and service["proxy"] == "envoy"


def generate_and_upload(services):
    """Write the mesh's four files to S3, endpoints first.

    Envoy rejects a cds.yaml that names a cluster whose endpoints aren't there
    yet, so a new service's endpoints go up before its cluster does.
    """
    names = sorted(services)
    balanced = load_balancer_addresses(services)
    mesh_services = [name for name in names if name not in balanced]
    endpoints = aws_io.discover_endpoints(NAMESPACE_ID, mesh_services, CLUSTER)
    names = [name for name in names if not starting(services[name]) or endpoints[name]]
    endpoints = {name: tasks for name, tasks in endpoints.items() if name in names}

    files = [
        ("mesh/eds.yaml", build_endpoints_config(endpoints, REGION)),
        ("mesh/cds.yaml", build_clusters_config(names, balanced)),
        ("mesh/lds.yaml", build_listeners_config()),
        ("mesh/rds.yaml", build_routes_config(names, MESH_DOMAIN)),
    ]
    for key, content in files:
        if aws_io.upload_if_changed(BUCKET, key, content):
            logger.info("uploaded %s", key)


def load_balancer_addresses(services):
    """{name: (DNS name, port)} for the services behind a load balancer.

    A service with no sidecar sits behind an NLB or an ALB of its own, and
    records its address in the registry. Either way the mesh reaches it the
    same way, by that name, so the two need no telling apart here.
    """
    balanced = {}
    for name, service in services.items():
        if service["address"]:
            balanced[name] = (service["address"], service["port"])
    return balanced
