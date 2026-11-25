"""The transformer's reads and writes: the registry, AWS Cloud Map, Amazon ECS and S3."""

import gzip
import hashlib
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

import boto3
import yaml
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

dynamodb = boto3.client("dynamodb")
# ListServices draws on the Cloud Map API budget ECS registers and deregisters
# every task with. Adaptive retries slow this client down when Cloud Map
# throttles, so a busy pass waits instead of failing whole, and leaves room for
# ECS's own calls.
cloudmap = boto3.client("servicediscovery", config=Config(retries={"mode": "adaptive", "max_attempts": 8}))
# DescribeTasks and DescribeServices share ECS's request budget with
# CloudFormation's own polling, so a throttled call backs off and retries.
ecs = boto3.client("ecs", config=Config(retries={"mode": "adaptive", "max_attempts": 4}))
s3 = boto3.client("s3")

# Cloud Map calls are independent and network-bound, so a few run side by side.
# More at once is a burst, which is what Cloud Map throttles.
POOL_SIZE = 8
# The most tasks one DescribeTasks call takes.
DESCRIBE_BATCH = 100
# The most services one DescribeServices call takes.
DESCRIBE_BATCH_SERVICES = 10
# DiscoverInstances answers at most this many, Cloud Map's limit per service.
MAX_INSTANCES = 1000
_namespace_names = {}


def namespace_name(namespace_id):
    """The namespace's name, which DiscoverInstances takes instead of its id. It never changes."""
    if namespace_id not in _namespace_names:
        _namespace_names[namespace_id] = cloudmap.get_namespace(Id=namespace_id)["Namespace"]["Name"]
    return _namespace_names[namespace_id]


def read_registry(table):
    """{service: {"port", "address": its load balancer's DNS name or None, "proxy", "status",
    "dependsOn": the services it calls, or None for every one}}."""
    services = {}
    for item in paginate(dynamodb, "scan", "Items", TableName=table):
        services[item["name"]["S"]] = {
            "port": int(item["port"]["N"]) if "port" in item else None,
            "address": item.get("address", {}).get("S"),
            "proxy": item.get("proxy", {}).get("S", "envoy"),
            # A row without a status is READY: older templates write none.
            "status": item.get("status", {}).get("S", "READY"),
            "dependsOn": [v["S"] for v in item["dependsOn"]["L"]] if "dependsOn" in item else None,
        }
    return services


# The namespace's services as discover_endpoints last listed them, so the
# rest of a pass needn't list them again: ListServices draws on the Cloud Map
# budget that ECS registers tasks through.
LISTED_SECONDS = 10
_listed = {"at": float("-inf"), "namespace": None, "names": []}


def discover_endpoints(namespace_id, names, cluster):
    """{service: [{"ip", "port", "az"}, ...]}: the tasks ECS registers in Cloud Map, less those it is stopping.

    A task's port is None unless Cloud Map has one: ECS registers a port only
    for a service registry with a container port, and the mesh's have none.

    The tasks come from DiscoverInstances, Cloud Map's lookup API, which has a
    far larger request budget than ListInstances and doesn't share it with
    the calls ECS registers and deregisters tasks with."""
    namespace = namespace_name(namespace_id)
    created = {service["Name"] for service in paginate(
        cloudmap, "list_services", "Services", Filters=[{"Name": "NAMESPACE_ID", "Values": [namespace_id]}])}
    _listed.update(at=time.monotonic(), namespace=namespace_id, names=sorted(created))

    def tasks_of(name):
        tasks = []
        if name not in created:  # registered, but ECS hasn't created it in Cloud Map yet
            return tasks
        instances = cloudmap.discover_instances(NamespaceName=namespace, ServiceName=name, HealthStatus="ALL",
                                                MaxResults=MAX_INSTANCES)["Instances"]
        for instance in instances:
            attributes = instance.get("Attributes", {})
            if attributes.get("AWS_INSTANCE_IPV4"):
                tasks.append((instance["InstanceId"], {
                    "ip": attributes["AWS_INSTANCE_IPV4"],
                    "port": int(attributes["AWS_INSTANCE_PORT"]) if "AWS_INSTANCE_PORT" in attributes else None,
                    "az": attributes.get("AVAILABILITY_ZONE", "unknown"),
                }))
        # DiscoverInstances answers in no fixed order, and eds.yaml is rewritten
        # whenever its bytes change, so the tasks are put in a fixed order.
        return sorted(tasks, key=lambda task: task[0])

    with ThreadPoolExecutor(max_workers=POOL_SIZE) as pool:
        found = dict(zip(names, pool.map(tasks_of, names)))
    task_ids = [task_id for tasks in found.values() for task_id, _ in tasks]
    serving = tasks_not_stopping(cluster, task_ids)
    return {name: [task for task_id, task in tasks if task_id in serving] for name, tasks in found.items()}


def namespace_names(namespace_id):
    """Every service Cloud Map has in the namespace, load generators included:
    the list discover_endpoints made this pass, or a new one."""
    if _listed["namespace"] == namespace_id and time.monotonic() - _listed["at"] < LISTED_SECONDS:
        return list(_listed["names"])
    namespace = [{"Name": "NAMESPACE_ID", "Values": [namespace_id]}]
    return [s["Name"] for s in paginate(cloudmap, "list_services", "Services", Filters=namespace)]


def tasks_not_stopping(cluster, task_ids):
    """The ids, of those given, of the tasks ECS isn't stopping.

    To stop a task, ECS marks it to stop, takes it out of Cloud Map, waits about
    14 s and only then stops its containers. Taking it out of Cloud Map raises
    no event, so the next pass could come as late as the containers stopping,
    too late for callers to move off. Marking it to stop raises one, and a pass
    that leaves such tasks out moves callers off while the task still answers.

    If ECS can't be asked, or knows none of the tasks (the wrong cluster, not
    every task gone at once), every task is kept: config still follows Cloud Map.
    """
    described = []
    try:
        for start in range(0, len(task_ids), DESCRIBE_BATCH):
            described += ecs.describe_tasks(cluster=cluster, tasks=task_ids[start:start + DESCRIBE_BATCH])["tasks"]
    except (ClientError, BotoCoreError):  # an API error, or a timeout
        logging.getLogger(__name__).warning("DescribeTasks failed", exc_info=True)
        described = []
    if task_ids and not described:
        logging.getLogger(__name__).warning("ECS describes none of Cloud Map's tasks; keeping every one")
        return set(task_ids)
    return {task["taskArn"].rsplit("/", 1)[1] for task in described if task["desiredStatus"] == "RUNNING"}


def upload_if_changed(bucket, key, content):
    """Write content to S3 as YAML, unless S3 already holds these exact bytes.

    An unchanged file keeps its ETag, so every sidecar keeps getting 304s.
    Returns whether it wrote.
    """
    body = dump(content)
    if current_etag(bucket, key) == md5(body):
        return False
    s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/x-yaml")
    return True


def dump(content):
    return yaml.safe_dump(content, sort_keys=False, indent=4).encode()


def pack(manifest):
    """A manifest's bytes: compact JSON, gzipped with no timestamp, so the same
    manifest is always the same bytes and keeps its ETag."""
    return gzip.compress(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode(), mtime=0)


def version(body):
    """What a manifest says a shard is: enough of its MD5 to tell a change."""
    return md5(body)[:8]


def service_counts(cluster):
    """{service: {"desired", "running", "pending", "rollout", "deployments"}} for every
    ECS service in the cluster, named as the registry names it (no "service-")."""
    arns = list(paginate(ecs, "list_services", "serviceArns", cluster=cluster))
    batches = [arns[i:i + DESCRIBE_BATCH_SERVICES] for i in range(0, len(arns), DESCRIBE_BATCH_SERVICES)]
    with ThreadPoolExecutor(max_workers=POOL_SIZE) as pool:
        pages = list(pool.map(lambda batch: ecs.describe_services(cluster=cluster, services=batch)["services"], batches))
    counts = {}
    for svc in (svc for page in pages for svc in page):
        primary = next((d for d in svc.get("deployments", []) if d.get("status") == "PRIMARY"), {})
        counts[svc["serviceName"].removeprefix("service-")] = {
            "desired": svc["desiredCount"], "running": svc["runningCount"], "pending": svc["pendingCount"],
            "rollout": primary.get("rolloutState"), "deployments": len(svc.get("deployments", []))}
    return counts


def list_objects(bucket, prefix):
    """{key: (ETag, LastModified)} for every object under the prefix, one LIST per 1,000."""
    return {o["Key"]: (o["ETag"].strip('"'), o.get("LastModified"))
            for o in paginate(s3, "list_objects_v2", "Contents", Bucket=bucket, Prefix=prefix)}


def list_etags(bucket, prefix):
    """{key: ETag} for every object under the prefix: a LIST per 1,000 objects,
    rather than a HEAD per object."""
    return {o["Key"]: o["ETag"].strip('"') for o in paginate(s3, "list_objects_v2", "Contents",
                                                            Bucket=bucket, Prefix=prefix)}


def put_if_changed(bucket, key, body, etags):
    """Write the bytes unless S3 already holds them (`etags`, from list_etags)."""
    if etags.get(key) == md5(body):
        return False
    kind = "application/gzip" if key.endswith(".gz") else "application/x-yaml"
    s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=kind)
    return True


def delete(bucket, key):
    s3.delete_object(Bucket=bucket, Key=key)


def current_etag(bucket, key):
    """The object's ETag, which for a single-part upload is the MD5 of its bytes."""
    try:
        return s3.head_object(Bucket=bucket, Key=key)["ETag"].strip('"')
    except s3.exceptions.ClientError:
        return None  # not written yet


def md5(body):
    return hashlib.md5(body, usedforsecurity=False).hexdigest()


def paginate(client, operation, key, **kwargs):
    """Every item of a paginated AWS response."""
    for page in client.get_paginator(operation).paginate(**kwargs):
        yield from page.get(key, [])
