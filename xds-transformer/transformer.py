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

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def handler(event, context):
    """Re-derive the whole mesh, whatever woke the function up.

    A task starting or stopping, a registry write and a one-minute schedule all
    land here, and the event is never read: deriving everything makes the
    function idempotent, so a missed event costs only latency.
    """
    services = aws_io.read_registry(REGISTRY_TABLE)
    generate_and_upload(services)
    return {"statusCode": 200, "body": f"generated config for {len(services)} services"}


def generate_and_upload(services):
    """Write the mesh's four files to S3, endpoints first.

    Envoy rejects a cds.yaml that names a cluster whose endpoints aren't there
    yet, so a new service's endpoints go up before its cluster does.
    """
    names = sorted(services)
    nlbs = nlb_addresses(services)
    mesh_services = [name for name in names if name not in nlbs]
    endpoints = aws_io.discover_endpoints(NAMESPACE_ID, mesh_services)

    files = [
        ("mesh/eds.yaml", build_endpoints_config(endpoints, REGION)),
        ("mesh/cds.yaml", build_clusters_config(names, nlbs)),
        ("mesh/lds.yaml", build_listeners_config()),
        ("mesh/rds.yaml", build_routes_config(names, MESH_DOMAIN)),
    ]
    for key, content in files:
        if aws_io.upload_if_changed(BUCKET, key, content):
            logger.info("uploaded %s", key)


def nlb_addresses(services):
    """{name: (NLB DNS name, port)} for the services behind an NLB of their own."""
    nlbs = {}
    for name, service in services.items():
        if service["address"]:
            nlbs[name] = (service["address"], service["port"])
    return nlbs
