"""The mesh's control plane: one AWS Lambda function.

It reads which services exist (the registry, in DynamoDB) and where their tasks
are (AWS Cloud Map), turns that into the four files cds, eds, lds and rds.yaml,
and writes them to the S3 bucket, where every proxy in the mesh picks them up.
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
    # A starting service gets no cluster until it has a task to send callers to.
    # One that has an address is no mesh service, so it has no tasks here at all.
    names = [name for name in sorted(services) if not starting(services[name]) or tasks.get(name)]
    endpoints = {name: tasks[name] for name in names if name in tasks}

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

    A service without a sidecar sits behind an NLB or an ALB of its own, whose
    DNS name its row holds. The mesh reaches both kinds the same way, by that
    name, so they need no telling apart here.
    """
    balanced = {}
    for name, service in services.items():
        if service["address"]:
            balanced[name] = (service["address"], service["port"])
    return balanced
