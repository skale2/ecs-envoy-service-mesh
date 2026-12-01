"""Mesh service API.

REST entrypoint for the mesh. Services and load tests are each one
CloudFormation stack, created from templates synthesized at build time; this
Lambda never runs CDK.

  POST   /services/{name}           {image?, port?, tasks?, proxy?, dependsOn?}  create, or update
  GET    /services                  every service and its status
  GET    /services/{name}           404 if there is no such service
  PATCH  /services/{name}           {tasks?, dependsOn?}
  DELETE /services/{name}
  POST   /services/{name}/execute   {command, task?, container?}

  POST   /load/{target}             {tps, delayMs?, responseBytes?, requestBytes?, path?}
  GET    /load                      every test and its settings
  GET    /load/{target}             settings, status, and the latest results
  DELETE /load/{target}

`image` is "demo" (the sample app, the default), "perf" (Fortio, which honours
a load test's delay and response size), or an image URI. `proxy` is
"envoy" (the default: an Envoy sidecar in every task), or "nlb" or "alb" (no
sidecar, and a load balancer of the service's own in front), for comparing
the mesh against the conventional setups. A load
test runs as the service <target>-load, on as many tasks as its TPS needs,
until it is deleted. Its delayMs and responseBytes are applied by whichever
service ends the request's path, in the sample app. `dependsOn` lists the services a
mesh service calls, so its sidecars get the config for those alone; null, or
leaving it out, is every service. Changing it touches only the registry row.
`task` on execute is a
task ID (the last segment of its ARN) to run the command on, and the response
names the task that ran it. `container` is "app" (the default) or "envoy": the
task's container to run it in, as nobody in envoy; a response to a call that
names one says which container ran it.

A service's row in the registry table carries its status. POST writes it,
CREATING, before it starts the stack; the stack's registry entry
(Custom::MeshRegistryEntry) makes it READY at the end of every create and
update; and status.py follows the stack through UPDATING, FAILED and
DELETING, and removes the row once the stack is gone. The mesh routes READY
and UPDATING services, and a mesh service still CREATING once Cloud Map lists
one of its tasks; the API shows that one READY once ECS runs a task of it.
"""
import gzip
import json
import math
import os
import random
import re
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import (BotoCoreError, ClientError, ConnectionClosedError, ConnectTimeoutError,
                                 EndpointConnectionError, ReadTimeoutError)

SERVICE_TEMPLATE_URL = os.environ["SERVICE_TEMPLATE_URL"]
NLB_SERVICE_TEMPLATE_URL = os.environ["NLB_SERVICE_TEMPLATE_URL"]
ALB_SERVICE_TEMPLATE_URL = os.environ["ALB_SERVICE_TEMPLATE_URL"]
LOAD_TEMPLATE_URL = os.environ["LOAD_TEMPLATE_URL"]
DEMO_IMAGE = os.environ["DEMO_IMAGE"]
LOAD_IMAGE = os.environ["LOAD_IMAGE"]
# The images a caller can ask for by name, so a service can be created without
# knowing a URI. "perf" is Fortio, which honours the delay and response size a
# load test asks for, and so serves as a load-test target of its own.
NAMED_IMAGES = {"demo": DEMO_IMAGE, "perf": LOAD_IMAGE}
REGISTRY_TABLE = os.environ["REGISTRY_TABLE"]
CLUSTER = os.environ["CLUSTER"]
MESH_DOMAIN = os.environ["MESH_DOMAIN"]
COMMAND_OUTPUT_BUCKET = os.environ["COMMAND_OUTPUT_BUCKET"]
COMMAND_OUTPUT_PREFIX = os.environ["COMMAND_OUTPUT_PREFIX"]
# Where the transformer writes the mesh's config, and its status snapshot.
XDS_BUCKET = os.environ.get("XDS_BUCKET", "")
DEFAULT_PORT = 8080
# Most tasks one service or load test can have; the templates' DesiredCount
# and Tasks parameters say the same.
MAX_TASKS = 200
# The templates enforce the same patterns; checking here turns a failed
# stack into a 400.
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
PATH_RE = re.compile(r"^/[A-Za-z0-9/._-]*$")
# An ECS task ID, the last segment of the task ARN.
TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# CloudFormation takes 2 CreateStack calls a second per account, so a room
# creating services at once is throttled. botocore tries each call once, with
# short timeouts, and _cfn_call does every retry, so the request's deadline
# holds: with botocore's own retries one call could outlast the Lambda. (Its
# max_attempts counts retries, so max_attempts 1 would still be two tries.)
CFN_CONNECT_SECONDS, CFN_READ_SECONDS = 2, 6
cfn = boto3.client("cloudformation", config=Config(retries={"mode": "standard", "total_max_attempts": 1},
                                                   connect_timeout=CFN_CONNECT_SECONDS,
                                                   read_timeout=CFN_READ_SECONDS))
ddb = boto3.client("dynamodb")
ecs = boto3.client("ecs")
# FilterLogEvents takes 10 calls a second per account, and every GET /load/<target>
# makes one or more, so a room reading its load tests at once backs off and retries.
logs = boto3.client("logs", config=Config(retries={"mode": "adaptive", "max_attempts": 6}))
s3 = boto3.client("s3")
# A room of people runs commands at once, each polling for its result, so
# SSM calls back off when throttled (standard retries: exponential, jittered).
ssm = boto3.client("ssm", config=Config(retries={"mode": "standard", "max_attempts": 3}))
pool = ThreadPoolExecutor(max_workers=8)


class BadRequest(Exception):
    pass


class Busy(Exception):
    """AWS is throttling a call the request needs: try again in a few seconds (429)."""


class InDoubt(Exception):
    """A change was sent and no answer came back: it may have been made (502)."""


# CloudFormation takes only a couple of CreateStack, UpdateStack and
# DeleteStack calls a second per account, so a room's changes at once are
# throttled, and so are its reads. Every CloudFormation call a request makes,
# reads and writes alike, retries included, starts within this long of the
# request's start; then the caller is told to try again (429). The last
# attempt can take CFN_ATTEMPT_SECONDS more, and the rest of the request
# AFTER_CFN_SECONDS, which leaves room inside API Gateway's 29 s (past it the
# caller gets a 504 for a change that then goes ahead) and the Lambda's 30 s.
CFN_DEADLINE_SECONDS = 12
CFN_ATTEMPT_SECONDS = CFN_CONNECT_SECONDS + CFN_READ_SECONDS
AFTER_CFN_SECONDS = 2
THROTTLED = {"Throttling", "ThrottlingException", "TooManyRequestsException", "RequestLimitExceeded"}
# This request's deadline for CloudFormation, set by handler().
_deadline = [None]
# Connection errors after which the request never reached CloudFormation, so
# even a change can be sent again; and those after which it may have.
NOT_SENT = (EndpointConnectionError, ConnectTimeoutError)
MAYBE_SENT = (ConnectionClosedError, ReadTimeoutError)


def _cfn_read(call, **kwargs):
    """A CloudFormation read: tried again when throttled, when the connection
    fails or times out, or when CloudFormation fails (5xx)."""
    return _cfn_call(call, kwargs, change=False)


def _cfn_write(call, **kwargs):
    """A CloudFormation create, update or delete: tried again when throttled,
    or when it never reached CloudFormation. One that may have arrived is not
    sent again: the caller is told it may have been made (InDoubt, 502)."""
    return _cfn_call(call, kwargs, change=True)


def _cfn_call(call, kwargs, change):
    """The call, tried again after a jittered backoff on the errors above. No
    attempt starts past the request's deadline: a call still failing then is
    Busy (429). Any other error is raised at once."""
    deadline = _deadline[0] or time.monotonic() + CFN_DEADLINE_SECONDS
    wait = 0.5
    while True:
        try:
            return call(**kwargs)
        except ClientError as e:
            failed = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) >= 500
            if failed and change:
                raise InDoubt(_IN_DOUBT) from e
            if e.response["Error"]["Code"] not in THROTTLED and not failed:
                raise
            error = e
        except MAYBE_SENT as e:
            if change:
                raise InDoubt(_IN_DOUBT) from e
            error = e
        except NOT_SENT as e:
            error = e
        pause = random.uniform(wait / 2, wait)
        if time.monotonic() + pause > deadline:
            raise Busy("CloudFormation is busy with other stacks; try again in a few seconds") from error
        time.sleep(pause)
        wait = min(2 * wait, 4)


_IN_DOUBT = ("CloudFormation didn't answer, so the change may or may not have been made: "
             "look at it with a GET before trying again")


def _resp(code, body):
    return {
        "statusCode": code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, ensure_ascii=False),
    }


def _int(body, key, default, lo, hi):
    """body[key] as an integer from lo to hi, or `default` if the body leaves
    it out; a default of None makes it required. Anything else is a BadRequest."""
    value = body.get(key, default)
    if value is None:
        raise BadRequest(f"{key} is required")
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise BadRequest(f"{key} must be an integer")
    if not lo <= value <= hi:
        raise BadRequest(f"{key} must be between {lo} and {hi}")
    return value


def _create_stack(stack_name, template_url, **params):
    """CreateStack; its stack ID, or None if the stack already exists.

    For a load test this is the duplicate check: stack names are unique per
    account, so two simultaneous starts of one name cannot both win. Failed
    stacks are kept (OnFailure=DO_NOTHING) so their events can be read;
    deleting the service or load test cleans them up.
    """
    try:
        return _cfn_write(
            cfn.create_stack,
            StackName=stack_name,
            TemplateURL=template_url,
            Parameters=[{"ParameterKey": k, "ParameterValue": str(v)} for k, v in params.items()],
            OnFailure="DO_NOTHING",
        )["StackId"]
    except cfn.exceptions.AlreadyExistsException:
        return None


def _stack(stack_name):
    """The stack, or None if there is none. A throttled read is tried again,
    and then is a 429: it is never taken for a stack that isn't there."""
    try:
        return _cfn_read(cfn.describe_stacks, StackName=stack_name)["Stacks"][0]
    except cfn.exceptions.ClientError as e:
        if e.response["Error"]["Code"] == "ValidationError":  # "Stack with id ... does not exist"
            return None
        raise


def _registry_row(name):
    return ddb.get_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}}).get("Item")


def _service(item, counts, routed=frozenset()):
    name = item["name"]["S"]
    service = {
        "name": name,
        "port": int(item["port"]["N"]) if "port" in item else None,
        "hostname": f"{name}.{MESH_DOMAIN}",
        "proxy": _proxy(item),
        "status": _status(item, counts, routed),
        "tasks": counts.get(name),
    }
    if "reason" in item:
        service["reason"] = item["reason"]["S"]
    if "dependsOn" in item:
        service["dependsOn"] = [v["S"] for v in item["dependsOn"]["L"]]
    return service


# The most services one service can say it calls.
MAX_DEPENDS_ON = 50
# Clusters of Envoy's own: the zone-aware local cluster, and what leaves the mesh.
ENVOY_NAMES = ("local", "passthrough")


def _depends_on(body, proxy):
    """The body's dependsOn: a sorted list of service names, or None for every
    service. Only meaningful when "dependsOn" is in the body. Only a mesh
    service has a sidecar for it to scope."""
    value = body["dependsOn"]
    if proxy != "envoy":
        raise BadRequest(f"dependsOn is for mesh services: a service with proxy {proxy} has no sidecar to scope")
    if value is None:
        return None
    if not (isinstance(value, list) and all(isinstance(v, str) and NAME_RE.match(v) for v in value)):
        raise BadRequest("dependsOn must be a list of service names, or null for every service")
    if len(set(value)) > MAX_DEPENDS_ON:
        raise BadRequest(f"dependsOn can name at most {MAX_DEPENDS_ON} services")
    return sorted(set(value))


def _set_depends_on(name, depends_on):
    """Write dependsOn to the row alone: no stack update, so no task restarts.
    The row's change wakes the transformer, which rewrites the service's set."""
    names = {"#name": "name", "#d": "dependsOn"}
    if depends_on is None:
        update, values = "REMOVE #d", {}
    else:
        update, values = "SET #d = :d", {":d": {"L": [{"S": v} for v in depends_on]}}
    try:
        ddb.update_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}}, UpdateExpression=update,
                        ConditionExpression="attribute_exists(#name)", ExpressionAttributeNames=names,
                        **({"ExpressionAttributeValues": values} if values else {}))
    except ddb.exceptions.ConditionalCheckFailedException:
        return False
    return True


def _status(item, counts, routed=frozenset()):
    """The row's status, except that a mesh service still being created is
    READY once the mesh routes it: ECS runs one of its tasks, and the
    transformer's endpoints for it (`routed`, see _counts_and_routed) have
    had time to reach every caller. Its stack finishes ~40 s later; if it rolls back
    instead, status.py makes the row FAILED."""
    # A row without a status is READY: older templates write none.
    status = item.get("status", {}).get("S", "READY")
    if _early(item, counts) and item["name"]["S"] in routed:
        return "READY"
    return status


def _early(item, counts):
    """Whether the row is a mesh service being created with a task running:
    one that is READY as soon as the mesh routes it."""
    running = (counts.get(item["name"]["S"]) or {}).get("running", 0)
    return (item.get("status", {}).get("S") == "CREATING" and "port" in item
            and _proxy(item) == "envoy" and running >= 1)


# A sidecar checks its config every 5 s (envoy-sidecar/refresh.py), so
# endpoints written this long ago have reached every caller.
SIDECAR_POLL_SECONDS = 5


def _proxy(item):
    proxy = item.get("proxy", {}).get("S", "envoy")
    return proxy if proxy in PROXIES else "envoy"


PROXIES = {
    "envoy": SERVICE_TEMPLATE_URL,
    "nlb": NLB_SERVICE_TEMPLATE_URL,
    "alb": ALB_SERVICE_TEMPLATE_URL,
}


def _template(proxy):
    return PROXIES[proxy]


def _task_counts(names):
    """{name: {desired, running}} from ECS: ten services to a call, the calls side by side."""
    batches = [names[i:i + 10] for i in range(0, len(names), 10)]
    pages = pool.map(lambda batch: ecs.describe_services(
        cluster=CLUSTER, services=[f"service-{n}" for n in batch])["services"], batches)
    return {svc["serviceName"][len("service-"):]: {"desired": svc["desiredCount"], "running": svc["runningCount"]}
            for page in pages for svc in page}


# ---------------------------------------------------------------------------
# Services
# ---------------------------------------------------------------------------

def _revision():
    """A new value for the stack's Revision parameter, which changes the stack's
    registry entry, so it runs, and reports READY, at the end of every change."""
    return uuid.uuid4().hex[:12]


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def create_service(name, body, by):
    """Create a service, or update it if one of that name exists.

    The row goes in first, CREATING, so the service is listed from the moment
    it is asked for, and its condition is the duplicate check: of two creates
    of one name, one writes the row and the other becomes an update.
    """
    if not NAME_RE.match(name):
        raise BadRequest("name must match [a-z][a-z0-9-]{1,30}")
    if name.endswith("-load"):
        raise BadRequest("names ending in -load are reserved for load tests")
    if name == "edge-proxy":
        raise BadRequest("edge-proxy is the mesh's own edge proxy")
    if name in ENVOY_NAMES:
        raise BadRequest(f"{name} is the name of a cluster every Envoy in the mesh has")
    proxy = body.get("proxy") or "envoy"
    if proxy not in PROXIES:
        raise BadRequest(f"proxy must be one of {', '.join(PROXIES)}")
    image = NAMED_IMAGES.get(body.get("image") or "demo", body.get("image"))
    port = _int(body, "port", DEFAULT_PORT, 1, 65535)
    tasks = _int(body, "tasks", 1, 1, MAX_TASKS)
    depends_on = _depends_on(body, proxy) if "dependsOn" in body else None
    at = _now()
    try:
        ddb.put_item(
            TableName=REGISTRY_TABLE,
            Item={"name": {"S": name}, "status": {"S": "CREATING"}, "proxy": {"S": proxy},
                  "image": {"S": image}, "tasks": {"N": str(tasks)}, "port": {"N": str(port)},
                  "requestedAt": {"S": at}, "by": {"S": by},
                  **({"dependsOn": {"L": [{"S": v} for v in depends_on]}} if depends_on is not None else {})},
            ConditionExpression="attribute_not_exists(#name)",
            ExpressionAttributeNames={"#name": "name"},
        )
    except ddb.exceptions.ConditionalCheckFailedException:
        return update_service(name, body)

    try:
        stack_id = _create_stack(
            f"mesh-svc-{name}", _template(proxy),
            ServiceName=name, ImageUri=image,
            AppPort=port, DesiredCount=tasks, Revision=_revision(),
        )
    except InDoubt:
        raise  # the stack may be there: the row stays, and status.py's sweep settles it
    except Exception:
        _forget(name, at)
        raise
    if not stack_id:
        # A stack of this name with no row: one still being deleted.
        _forget(name, at)
        return _resp(409, {"error": f"service '{name}' is still being deleted; try again once it is gone"})
    try:
        # Only onto this request's own row: never one that went meanwhile.
        ddb.update_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}}, UpdateExpression="SET #stackId = :id",
                        ConditionExpression="#at = :at",
                        ExpressionAttributeNames={"#stackId": "stackId", "#at": "requestedAt"},
                        ExpressionAttributeValues={":id": {"S": stack_id}, ":at": {"S": at}})
    except ddb.exceptions.ConditionalCheckFailedException:
        pass
    return _resp(202, {"name": name, "hostname": f"{name}.{MESH_DOMAIN}", "proxy": proxy, "status": "CREATING"})


def _forget(name, at):
    """Remove the row this request wrote, if it is still that row."""
    ddb.delete_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}}, ConditionExpression="#at = :at",
                    ExpressionAttributeNames={"#at": "requestedAt"}, ExpressionAttributeValues={":at": {"S": at}})


def update_service(name, body):
    """POST on an existing name: change its image, port or tasks, whichever
    the body gives. Its proxy is what kind of service it is, so that stays."""
    row = _registry_row(name)
    if not row:
        return _resp(409, {"error": f"service '{name}' changed while this request ran; try again"})
    if body.get("proxy") and body["proxy"] != _proxy(row):
        return _resp(409, {"error": f"service '{name}' runs with proxy {_proxy(row)}; "
                                    "delete it first to change its proxy"})
    changes = {}
    if "image" in body:
        changes["ImageUri"] = NAMED_IMAGES.get(body["image"] or "demo", body["image"])
    if "port" in body:
        changes["AppPort"] = _int(body, "port", None, 1, 65535)
    if "tasks" in body:
        changes["DesiredCount"] = _int(body, "tasks", None, 1, MAX_TASKS)
    if "dependsOn" not in body:
        return _update_stack(name, row, changes)
    return _with_depends_on(name, row, _depends_on(body, _proxy(row)), changes)


def _with_depends_on(name, row, depends_on, changes):
    """Change the stack, if asked, and then dependsOn, so a request that is
    refused leaves dependsOn as it was."""
    if changes:
        resp = _update_stack(name, row, changes)
        if resp["statusCode"] in (200, 202):
            _set_depends_on(name, depends_on)
        return resp
    if not _set_depends_on(name, depends_on):
        return _resp(404, {"error": f"service '{name}' is not in the mesh"})
    return _resp(200, {"name": name, "dependsOn": depends_on, "status": "UPDATED"})


def get_service(name):
    """One GetItem, plus the service's task counts from ECS. The row exists
    from the moment the service is asked for, so 404 means there is none."""
    item = _registry_row(name)
    if not item:
        return _resp(404, {"error": f"service '{name}' is not in the mesh"})
    counts, routed, stale = _counts_and_routed([item], _task_counts)
    return _resp(200, {**_service(item, counts, routed), **({"stale": True} if stale else {})})


# GET /services's task counts, kept this long: they are seven DescribeServices
# calls side by side, ~0.5 s, the whole of the request, and a room asks often.
LIST_COUNTS_SECONDS = 3
_list_counts = {"at": 0.0, "names": set(), "counts": {}}


def _cached_task_counts(names):
    """_task_counts, kept LIST_COUNTS_SECONDS per warm container."""
    cached = _list_counts
    if time.time() - cached["at"] > LIST_COUNTS_SECONDS or not set(names) <= cached["names"]:
        cached.update(at=time.time(), names=set(names), counts=_task_counts(names))
    return cached["counts"]


def list_services():
    items = [item for page in ddb.get_paginator("scan").paginate(TableName=REGISTRY_TABLE)
             for item in page["Items"]]
    counts, routed, stale = _counts_and_routed(items, _cached_task_counts)
    services = sorted((_service(item, counts, routed) for item in items), key=lambda s: s["name"])
    return _resp(200, {"count": len(services), "services": services, **({"stale": True} if stale else {})})


# Task counts, and the routing of a service being created, come from one
# object the transformer writes every pass (xds-transformer/status_snapshot.py).
# A request reads it instead of asking ECS, ten services to a DescribeServices
# call, so a room asking at once costs one S3 read each.
SNAPSHOT_KEY = "mesh/status/services.json.gz"
# The transformer runs at least once a minute; a snapshot older than this
# means it has stopped, and requests ask ECS as before.
SNAPSHOT_MAX_AGE_SECONDS = 90


def _snapshot():
    """(snapshot, current): the transformer's last status snapshot, and whether
    both it and its ECS counts are under SNAPSHOT_MAX_AGE_SECONDS old."""
    if not XDS_BUCKET:
        return None, False
    try:
        snap = json.loads(gzip.decompress(s3.get_object(Bucket=XDS_BUCKET, Key=SNAPSHOT_KEY)["Body"].read()))
        now = datetime.now(timezone.utc)
        current = all(snap.get(k)
                      and (now - datetime.fromisoformat(snap[k])).total_seconds() <= SNAPSHOT_MAX_AGE_SECONDS
                      for k in ("at", "countsAt"))
        return snap, current
    except Exception:  # noqa: BLE001 - none yet, or unreadable: ask ECS as before
        return None, False


def _counts_and_routed(items, ecs_counts):
    """({name: {desired, running}}, {routed names}, stale) for these registry
    rows, from a current snapshot. A service is routed once it has a task and
    the files first carried its endpoints SIDECAR_POLL_SECONDS ago; that time
    starts again whenever its tasks change or it goes, so a name created
    again waits again. Without a current snapshot the counts come from
    ECS as before and nothing is routed early (the stack makes the row READY);
    if ECS throttles that, the last snapshot answers, marked stale."""
    names = [item["name"]["S"] for item in items]
    snap, current = _snapshot()
    if not current:
        try:
            return ecs_counts(names), set(), False
        except ClientError as exc:
            if snap is None or exc.response["Error"]["Code"] not in THROTTLED:
                raise
    counts = {name: {"desired": c["desired"], "running": c["running"]}
              for name in names for c in [snap["ecs"].get(name)] if c}
    now = datetime.now(timezone.utc)
    routed = {item["name"]["S"] for item in items if _early(item, counts)
              for r in [snap["routing"].get(item["name"]["S"])]
              if r and r["endpoints"] >= 1
              and (now - datetime.fromisoformat(r["edsAt"])).total_seconds() >= SIDECAR_POLL_SECONDS}
    return counts, routed, not current


def _running(name):
    """How many tasks of an ECS service (a load generator's) are running."""
    snap, current = _snapshot()
    counts = snap["ecs"] if current else _task_counts([name])
    return (counts.get(name) or {}).get("running", 0)


def scale_service(name, body):
    """Change how many tasks a service runs, in place. If the new tasks don't
    fit on the fleet, the capacity provider adds instances."""
    row = _registry_row(name)
    if not row:
        return _resp(404, {"error": f"service '{name}' is not in the mesh"})
    if "dependsOn" in body:
        changes = {"DesiredCount": _int(body, "tasks", None, 1, MAX_TASKS)} if "tasks" in body else {}
        return _with_depends_on(name, row, _depends_on(body, _proxy(row)), changes)
    return _update_stack(name, row, {"DesiredCount": _int(body, "tasks", None, 1, MAX_TASKS)})


def _unchangeable(name, row):
    """A 409 for a service whose stack can't take an update now, or None."""
    status = row.get("status", {}).get("S", "READY")
    reason = row.get("reason", {}).get("S")
    if status == "CREATING":
        return _resp(409, {"error": f"service '{name}' is still being created; its stack finishes within a "
                                    "minute of it going READY, so try again then"})
    if status == "DELETING":
        return _resp(409, {"error": f"service '{name}' is being deleted; create it again once it is gone"})
    if status == "FAILED":
        return _resp(409, {"error": f"service '{name}' failed ({reason}); delete it and create it again"})
    return None


# What the API records of a change it asks for. The port is not among them:
# callers are sent to a service's port only once its stack has moved it, so
# only the stack's registry entry (and status.py, from the stack) writes it.
_ROW_FIELD = {"ImageUri": ("image", "S"), "DesiredCount": ("tasks", "N")}


def _update_stack(name, row, changes):
    """Update the service's own stack onto the current template with `changes`,
    so CloudFormation stays the one record of what a service is, and mark it
    UPDATING. Its registry entry makes it READY again at the end."""
    refused = _unchangeable(name, row)
    if refused:
        return refused
    stack = _stack(f"mesh-svc-{name}")
    if not stack:
        # Declared in CDK: its resources live in the mesh stack, out of reach.
        return _resp(409, {"error": f"service '{name}' is not managed by this API"})
    current = {p["ParameterKey"]: p.get("ParameterValue") for p in stack["Parameters"]}
    if all(current.get(k) == str(v) for k, v in changes.items()):
        return _resp(200, {"name": name, "status": "UNCHANGED"})
    template = _template(_proxy(row))
    # Only parameters the current template still declares can be carried over.
    declared = {p["ParameterKey"] for p in _cfn_read(cfn.get_template_summary, TemplateURL=template)["Parameters"]}
    revision = _revision()
    new = {**changes, "Revision": revision}
    params = [{"ParameterKey": k, "UsePreviousValue": True} for k in current if k in declared and k not in new]
    params += [{"ParameterKey": k, "ParameterValue": str(v)} for k, v in new.items()]
    try:
        _cfn_write(cfn.update_stack, StackName=stack["StackName"], TemplateURL=template, Parameters=params)
    except cfn.exceptions.ClientError as e:
        message = e.response["Error"]["Message"]
        if "IN_PROGRESS" in message or "can not be updated" in message:
            return _resp(409, {"error": f"service '{name}' can't change now ({stack['StackStatus']}); "
                                        "try again once it is READY"})
        raise
    fields = {_ROW_FIELD[k]: str(v) for k, v in changes.items() if k in _ROW_FIELD}
    try:
        # Unless its registry entry has already reported this very change.
        ddb.update_item(
            TableName=REGISTRY_TABLE, Key={"name": {"S": name}},
            UpdateExpression="SET #status = :updating, #at = :at"
                             + "".join(f", #{f} = :{f}" for (f, _) in fields) + " REMOVE #reason",
            ConditionExpression="attribute_exists(#name) AND (attribute_not_exists(#rev) OR #rev <> :rev)",
            ExpressionAttributeNames={"#status": "status", "#at": "requestedAt", "#reason": "reason",
                                      "#name": "name", "#rev": "revision", **{f"#{f}": f for (f, _) in fields}},
            ExpressionAttributeValues={":updating": {"S": "UPDATING"}, ":at": {"S": _now()}, ":rev": {"S": revision},
                                       **{f":{f}": {t: v} for (f, t), v in fields.items()}},
        )
    except ddb.exceptions.ConditionalCheckFailedException:
        pass
    summary = {_ROW_FIELD.get(k, ("port", "N"))[0]: v for k, v in changes.items()}
    return _resp(202, {"name": name, **summary, "status": "UPDATING"})


# How long a POST can still be starting its service's stack: the API's own
# timeout, with room to spare. A CREATING row with no stack that is older was
# left by a POST that never got its stack started.
STARTING_SECONDS = 60


def delete_service(name):
    """Delete the stack; the stack takes its registry row with it. A service
    still being created is deleted the same way: CloudFormation stops the
    create and removes what it made."""
    if not _stack(f"mesh-svc-{name}"):
        row = _registry_row(name)
        if row and row.get("status", {}).get("S") == "CREATING" and "stackId" not in row:
            return _delete_unstarted(name, row)
        # No stack: it never existed, or it is declared in CDK, where its
        # resources live in the mesh stack and this API can't remove them.
        return _resp(404, {"error": f"service '{name}' is not managed by this API"})
    refused = _delete_stack(f"mesh-svc-{name}", f"service '{name}'")
    if refused:
        return refused
    return _resp(202, {"name": name, "status": "DELETING"})


def _delete_stack(stack_name, what):
    """DeleteStack; None, or a 409 if the stack is in the middle of a change,
    which CloudFormation refuses to delete."""
    try:
        _cfn_write(cfn.delete_stack, StackName=stack_name)
    except cfn.exceptions.ClientError as e:
        changing = re.search(r"while in status (\w+_IN_PROGRESS)", e.response["Error"].get("Message", ""))
        if not changing:
            raise
        return _resp(409, {"error": f"{what} is changing ({changing.group(1)}); try again in a minute"})
    return None


def _delete_unstarted(name, row):
    """DELETE on a service whose POST hasn't started its stack: wait for the
    stack if the POST may still start it, or else remove the row it left."""
    at = row.get("requestedAt", {}).get("S", "")
    if at and time.time() - _epoch(at) < STARTING_SECONDS:
        return _resp(409, {"error": f"service '{name}' is starting its stack; delete it again in a few seconds"})
    try:
        ddb.delete_item(TableName=REGISTRY_TABLE, Key={"name": {"S": name}},
                        ConditionExpression="#status = :creating AND attribute_not_exists(#stackId) AND #at = :at",
                        ExpressionAttributeNames={"#status": "status", "#stackId": "stackId", "#at": "requestedAt"},
                        ExpressionAttributeValues={":creating": {"S": "CREATING"}, ":at": {"S": at}})
    except ddb.exceptions.ConditionalCheckFailedException:
        return _resp(409, {"error": f"service '{name}' changed while this request ran; try again"})
    return _resp(200, {"name": name, "status": "DELETED"})


# ECS lookups for /execute, kept per warm function: a pinned session names
# the same task on every command. An entry lives a minute at most, and goes
# as soon as using it fails.
CACHE_SECONDS = 60
_tasks = {}      # task ID -> (expires, task)
_instances = {}  # container instance ARN -> (expires, EC2 instance ID)


def _cached(cache, key, fetch):
    """cache[key] until it expires; else fetch()'s answer, kept CACHE_SECONDS unless it is None."""
    hit = cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    cache.pop(key, None)
    value = fetch()
    if value is not None:
        cache[key] = (time.time() + CACHE_SECONDS, value)
    return value


def _describe_task(task):
    """A task by ID or ARN, or None. Only a running task whose app container
    has started is kept, since that is the only kind a command can use."""
    def fetch():
        found = ecs.describe_tasks(cluster=CLUSTER, tasks=[task])["tasks"]
        return found[0] if found else None
    found = _cached(_tasks, task.rsplit("/", 1)[-1], fetch)
    if found and not (found["lastStatus"] == "RUNNING" and _container(found, "app").get("runtimeId")):
        _tasks.pop(task.rsplit("/", 1)[-1], None)
    return found


def _instance_id(container_instance_arn):
    """The EC2 instance an ECS container instance is."""
    return _cached(_instances, container_instance_arn, lambda: ecs.describe_container_instances(
        cluster=CLUSTER, containerInstances=[container_instance_arn])["containerInstances"][0]["ec2InstanceId"])


def _forget_task(task):
    """Drop the task and its host from the caches: using them has just failed."""
    _tasks.pop(task["taskArn"].rsplit("/", 1)[-1], None)
    _instances.pop(task.get("containerInstanceArn"), None)


def _container(task, name):
    """The task's container of that name, or {} if it has none."""
    return next((c for c in task["containers"] if c["name"] == name), {})


# The containers of a task a command may run in. The third, cw-agent, has no shell.
EXEC_CONTAINERS = ("app", "envoy")
# Who a command runs as in the envoy container: nobody. Its default user, envoy
# (101), may sudo, and the container has NET_ADMIN.
ENVOY_EXEC_USER = "65534:65534"


def _runnable(task, name):
    """Whether the task is one of this service's that ECS runs. ECS lists a
    task it has only placed (PENDING) as desired RUNNING, and its containers
    already have IDs, so the task's own status decides. (Whether the container
    the command names has started is execute_command's check, a 409.)"""
    return bool(task and task["group"] == f"service:service-{name}"
                and task["lastStatus"] == task["desiredStatus"] == "RUNNING")


def _pick_task(name, task_id):
    """(task, None) for the task to run on, or (None, an error response).

    With a task ID, exactly that task, if a command can run on it. Without
    one, the first of the service's tasks a command can run on: the same
    test, so a session opened on a task can go on using it."""
    if task_id is None:
        try:
            task_arns = ecs.list_tasks(cluster=CLUSTER, serviceName=f"service-{name}",
                                       desiredStatus="RUNNING")["taskArns"]
        except ecs.exceptions.ServiceNotFoundException:
            return None, _resp(404, {"error": f"service '{name}' not found"})
        if not task_arns:
            return None, _resp(404, {"error": f"no running tasks for service '{name}'"})
        task = next((t for t in map(_describe_task, task_arns) if _runnable(t, name)), None)
        if task is None:
            return None, _resp(409, {"error": f"no task of service '{name}' is running yet; "
                                              "try again in a few seconds"})
        return task, None

    if not isinstance(task_id, str):
        raise BadRequest("task must be a task ID")
    task = _describe_task(task_id) if TASK_ID_RE.match(task_id) else None
    if not _runnable(task, name):
        return None, _resp(404, {"error": f"task '{task_id}' is not a running task of service '{name}'"})
    return task, None


def _task_summary(task):
    """{id, ip, az}: the task's ID, its own (awsvpc) private IP, and its zone."""
    eni = next((a for a in task.get("attachments", []) if a["type"] == "ElasticNetworkInterface"), {})
    details = {d["name"]: d["value"] for d in eni.get("details", [])}
    return {"id": task["taskArn"].rsplit("/", 1)[-1],
            "ip": details.get("privateIPv4Address"),
            "az": task.get("availabilityZone")}


def execute_command(name, cmd, task_id=None, container=None):
    """Run a shell command in a service's app container, or the one named.

    On the EC2 launch type a container's runtimeId is its Docker container ID
    on the host, and the host runs the SSM agent. So: find the task's host and
    the app container's ID, then `docker exec` there through SSM SendCommand.
    A caller that names a task gets that task every time; the response says
    which task ran the command either way. An iptables listing runs in the
    task's envoy container, as root, whichever container is named (see _iptables).
    """
    if not cmd:
        raise BadRequest("command is required")
    if container is not None and container not in EXEC_CONTAINERS:
        raise BadRequest(f"container must be one of: {', '.join(EXEC_CONTAINERS)}")
    listing = _iptables(cmd)
    where = "envoy" if listing else container or "app"

    for attempt in (1, 2):
        task, error = _pick_task(name, task_id)
        if error:
            return error
        present = [c["name"] for c in task["containers"] if c["name"] in EXEC_CONTAINERS]
        if where not in present:
            return _resp(400, {"error": f"service '{name}' has no {where} container; "
                                        f"its tasks have: {', '.join(present)}"})
        if not _container(task, where).get("runtimeId"):
            return _resp(409, {"error": f"{where} container not ready yet"})
        inv = _run(task, cmd, listing, where)
        # A cached task can be gone by now: try once more with fresh lookups,
        # or for a pinned task, say it has stopped.
        if inv is None and attempt == 1 and task_id is None:
            continue
        if inv is None:
            task_id = _task_summary(task)["id"]
            return _resp(404, {"error": f"task '{task_id}' is not a running task of service '{name}'"})
        break

    return _resp(200, {
        "service": name,
        "status": inv.get("Status", "Pending"),
        "exitCode": inv.get("ResponseCode"),
        "stdout": _fit(_stdout(inv)),
        "stderr": inv.get("StandardErrorContent", ""),
        "task": _task_summary(task),
        **({"container": where} if container else {}),
    })


IPTABLES_TABLES = ("filter", "nat", "mangle", "raw")
IPTABLES_CHAIN_RE = re.compile(r"^[A-Z][A-Z0-9_-]{0,28}$")
IPTABLES_FLAGS = ("-n", "-v", "-x", "--line-numbers")
IPTABLES_GRAMMAR = ("iptables [-t filter|nat|mangle|raw] (-L|-S) [CHAIN] [-n] [-v] [-x] [--line-numbers], "
                    "or iptables-save [-t filter|nat|mangle|raw]")


def _iptables(cmd):
    """The words of an iptables listing, or None if cmd isn't iptables.

    The app container can't read the task's iptables rules: it has no
    NET_ADMIN. The envoy container shares the task's network namespace and has
    it, so a listing runs there, as root. Only listings: anything else that
    starts with iptables is refused, before it gets near a host.
    """
    words = cmd.split()
    if not words or words[0] not in ("iptables", "iptables-save"):
        return None

    def refuse(why):
        raise BadRequest(f"{why}: iptables here only lists, as {IPTABLES_GRAMMAR}, and is never piped or chained")

    save, seen, i = words[0] == "iptables-save", set(), 1
    while i < len(words):
        word = words[i]
        if word in seen:
            refuse(f"{word} is given twice")
        seen.add(word)
        if word == "-t":
            if i + 1 == len(words) or words[i + 1] not in IPTABLES_TABLES:
                refuse("-t takes filter, nat, mangle or raw")
            i += 1
        elif not save and word in ("-L", "-S"):
            if {"-L", "-S"} <= seen:
                refuse("give -L or -S, not both")
            if i + 1 < len(words) and IPTABLES_CHAIN_RE.match(words[i + 1]):
                i += 1  # its chain
        elif save or word not in IPTABLES_FLAGS:
            refuse(f"'{word}' isn't allowed")
        i += 1
    if not save and not seen & {"-L", "-S"}:
        refuse("give -L or -S")
    return words


DOCKER_GONE = re.compile(r"^Error response from daemon: (No such container|[Cc]ontainer \S+ is not running)",
                         re.MULTILINE)

# A short command's answer is ready 0.55-0.9 s after SendCommand (the agent,
# then its upload of the output; sooner when the agent is warm), a long
# output's by about 2 s, so the looks come every 0.15-0.2 s from 0.45 s to
# 1.85 s; then the gaps widen.
POLL_SECONDS = (0.45, 0.15, 0.15, 0.15, 0.15, 0.2, 0.2, 0.2, 0.2, 0.3, 0.5)
# API Gateway gives up at 29 s, so polling stops well before that.
POLL_DEADLINE_SECONDS = 22


def _run(task, cmd, listing=None, container="app"):
    """The command's invocation, as far as it got in the time there is, or None
    if the task's container or host is gone (and the cached lookups with it)."""
    try:
        instance_id = _instance_id(task["containerInstanceArn"])
        command_id = _send_command(instance_id, _docker_exec(task, cmd, listing, container))
    except ssm.exceptions.InvalidInstanceId:
        _forget_task(task)
        return None
    except Exception:
        _forget_task(task)
        raise
    inv = _wait_for_invocation(command_id, instance_id)
    # Docker's own error for a container that has stopped, or been removed
    # since, at the start of a line: not the command's output saying the same.
    if DOCKER_GONE.search(inv.get("StandardErrorContent", "")):
        _forget_task(task)
        return None
    return inv


def _docker_exec(task, cmd, listing, container):
    """The host's command line that runs cmd in the task's container."""
    if listing:
        # As root, with the envoy container's NET_ADMIN. Every word is one
        # _iptables allows, and no shell reads them in the container.
        return f"docker exec -u 0 {_container(task, 'envoy')['runtimeId']} {' '.join(listing)}"
    # The command goes to `sh -c` inside the container as one argument, so
    # pipes and quoting behave as they would in a local shell.
    quoted = "'" + cmd.replace("'", "'\\''") + "'"
    user = f"-u {ENVOY_EXEC_USER} " if container == "envoy" else ""
    return f"docker exec {user}{_container(task, container)['runtimeId']} sh -c {quoted}"


def _send_command(instance_id, line):
    """Run the line on the host through SSM; the command's ID."""
    return ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": [line]},
        TimeoutSeconds=30,
        OutputS3BucketName=COMMAND_OUTPUT_BUCKET,
        OutputS3KeyPrefix=COMMAND_OUTPUT_PREFIX,
    )["Command"]["CommandId"]


def _wait_for_invocation(command_id, instance_id):
    """The command's invocation once it has finished, or as far as it got by
    POLL_DEADLINE_SECONDS; {} if SSM never had one to show."""
    deadline, inv, step = time.time() + POLL_DEADLINE_SECONDS, {}, 0
    while time.time() < deadline:
        time.sleep(POLL_SECONDS[step] if step < len(POLL_SECONDS) else 1)
        step += 1
        try:
            inv = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
        except ssm.exceptions.InvocationDoesNotExist:
            continue
        except ssm.exceptions.ClientError as e:
            if e.response["Error"]["Code"] != "ThrottlingException":
                raise
            time.sleep(1)  # on top of the client's own retries
            continue
        if inv["Status"] in ("Success", "Failed", "Cancelled", "TimedOut"):
            break
    return inv


# SSM returns at most this much of a command's output, and marks the cut.
SSM_OUTPUT_CHARS = 24000
SSM_TRUNCATED = "--output truncated--"
# The most of a command's output /execute returns.
MAX_OUTPUT_BYTES = 1024 * 1024
# Lambda answers with at most 6 MB, counted once its runtime has encoded the
# response, body and all, as JSON; stdout gets at most this of it.
MAX_STDOUT_RESPONSE_BYTES = 4 * 1024 * 1024


def _stdout(inv):
    """The command's whole output, up to MAX_OUTPUT_BYTES.

    SSM cuts what it returns at 24,000 characters; the host's agent writes all
    of it to the command output bucket, so read that only when SSM has cut it.
    """
    stdout = inv.get("StandardOutputContent", "")
    if len(stdout) < SSM_OUTPUT_CHARS and not stdout.rstrip().endswith(SSM_TRUNCATED):
        return stdout
    key = f"{COMMAND_OUTPUT_PREFIX}/{inv['CommandId']}/{inv['InstanceId']}/awsrunShellScript/0.awsrunShellScript/stdout"
    try:
        whole = s3.get_object(Bucket=COMMAND_OUTPUT_BUCKET, Key=key,
                              Range=f"bytes=0-{MAX_OUTPUT_BYTES}")["Body"].read()  # one byte over says it's longer
    except (ClientError, BotoCoreError) as e:
        reason = e.response["Error"]["Code"] if isinstance(e, ClientError) else type(e).__name__
        return (f"{stdout}\n--the whole output couldn't be read ({reason}); "
                f"this is SSM's first {SSM_OUTPUT_CHARS} characters--")
    if len(whole) > MAX_OUTPUT_BYTES:
        return whole[:MAX_OUTPUT_BYTES].decode(errors="ignore") + f"\n--output cut at {MAX_OUTPUT_BYTES} bytes--"
    return whole.decode(errors="replace")


def _fit(stdout):
    """stdout, cut if need be to fit the response.

    Text fits. Binary output may not: a control character is 6 bytes in the
    body's JSON and 7 once the runtime encodes the body, and before Python 3.12
    the runtime escapes every other non-ASCII character too.
    """
    def size(text):
        return len(json.dumps(json.dumps(text, ensure_ascii=False)))
    if size(stdout) <= MAX_STDOUT_RESPONSE_BYTES:
        return stdout
    low, high = 0, len(stdout)  # the longest start of it that fits
    while low < high:
        mid = (low + high + 1) // 2
        low, high = (mid, high) if size(stdout[:mid]) <= MAX_STDOUT_RESPONSE_BYTES else (low, mid - 1)
    return stdout[:low] + f"\n--output cut at {low} characters to fit the API's response--"


# ---------------------------------------------------------------------------
# Load tests
# ---------------------------------------------------------------------------

def _load_status(stack_status, has_results=False, running=0):
    """A load test's status from its stack's: STOPPING, FAILED, RUNNING or STARTING."""
    if stack_status.startswith("DELETE"):
        return "STOPPING"
    if "FAILED" in stack_status or "ROLLBACK" in stack_status:
        return "FAILED"
    # A generator sends from the moment it runs, well before CloudFormation
    # finishes waiting on ECS.
    return "RUNNING" if has_results or running >= 1 or stack_status.endswith("COMPLETE") else "STARTING"


def _load_plan(tps, delay_ms, payload_bytes):
    """How many load-generator tasks a test needs, the TPS each one holds,
    and the most one task is allowed.

    Measured on t3.xlarge, three tasks to a 4-vCPU host: the first thing to
    run out is a task's Envoy sidecar, not Fortio, which tops out near 10,000
    TPS. A task is budgeted 4,000 TPS for small payloads, at which its sidecar
    uses 1.2-1.9 cores, and less as payloads grow (16 KB costs ~20%, 64 KB
    ~40%). Spreading 100,000 TPS over 40 tasks instead of 25 left the p99
    unchanged, so the generators aren't what limits a test at that budget.
    The other limit is Fortio's 1,000 connections per task: it opens
    TPS x (delay + 20 ms) x 2 of them (sample-services/load/entrypoint.sh),
    which is what bounds a task against a slow target.
    """
    per_task = min(4000 / (1 + payload_bytes / 80_000), 500_000 / (delay_ms + 20))
    tasks = max(1, math.ceil(tps / per_task))
    return tasks, round(tps / tasks, 2), int(per_task)


# What a mesh task's app container and its Envoy each reserve by default
# (DEFAULT_CONTAINER_CPU in the CDK app), and the most each can: a task of two
# and the metrics agent's 64 must fit on one 4096-unit host.
CONTAINER_CPU, CONTAINER_CPU_MAX = 256, 2016


def _generator_cpu(task_tps):
    """The CPU units a generator's Fortio and its Envoy each reserve.

    A generator uses about 200 + 0.45 units per TPS in all (measured on
    t3.xlarge: 500 TPS ~ 400-630, 2,000 ~ 980-1,260, 4,000 ~ 1,500-2,070),
    across the two and the metrics agent's 64. Reserving that is what keeps
    busy generators from packing onto one host beside services. Never less
    than a service reserves, rounded up to 32, and never more than fits a host.
    """
    each = math.ceil(max(0, 200 + 0.45 * task_tps - 64) / 2 / 32) * 32
    return min(max(CONTAINER_CPU, each), CONTAINER_CPU_MAX)


def _epoch(stamp):
    """Seconds since the epoch of a UTC ISO 8601 time, to the second."""
    return datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def _percentile(buckets, p):
    """The p-th percentile, in ms, of [start s, end s, count] buckets."""
    want, seen = sum(n for _, _, n in buckets) * p / 100, 0
    for start, end, n in buckets:
        if n and seen + n >= want:
            return round((start + (end - start) * (want - seen) / n) * 1000, 2)
        seen += n
    return round(buckets[-1][1] * 1000, 2) if buckets else 0


# A generator writes a line of results per 30-second window, each ending on
# a :00 or :30 (sample-services/load/entrypoint.sh).
WINDOW_SECONDS = 30
# The most log streams one FilterLogEvents call takes.
MAX_LOG_STREAMS = 100


def _window(slot, lines):
    """One 30-second window from every task's result for it.

    Rates and counts add up; percentiles come from the tasks' histograms
    summed, since percentiles themselves can't be combined. A result with no
    buckets is from a single-task test, whose own percentiles are the window's.
    """
    calls = sum(line["Count"] for line in lines)
    if all("Buckets" in line for line in lines):
        buckets = sorted((b for line in lines for b in line["Buckets"]), key=lambda b: b[1])
        pct = {p: _percentile(buckets, p) for p in (50, 90, 99, 99.9)}
    else:
        pct = {p["Percentile"]: round(p["Value"] * 1000, 2) for p in lines[0]["Percentiles"]}
    return {
        "at": datetime.fromtimestamp(slot - WINDOW_SECONDS, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "achievedTps": round(sum(line["ActualQPS"] for line in lines), 1),
        "p50Ms": pct[50], "p90Ms": pct[90], "p99Ms": pct[99], "p999Ms": pct[99.9],
        "calls": calls,
        "errors": calls - sum(line["RetCodes"].get("200", 0) for line in lines),
        "tasks": len(lines),
    }


def _windows(target, since, tasks, limit=10, replaced=False):
    """The load test's latest result windows, oldest first.

    Every task ends its windows on the same :00 and :30 boundaries, so the
    results are grouped by the boundary each one ended on. The newest window
    is left out until all `tasks` have reported it, which takes a few seconds.

    Only results written after `since`, the current stack's creation time:
    a load test against the same target that was just deleted used the same
    log group name, and its results must not be reported as this one's.
    After an update (`replaced`), `since` is when it began, and only the
    generators ECS runs now count: the ones an update replaced run on for a
    window or two, at the old settings, while one that only adds tasks keeps
    the old ones running.
    """
    chunks = _running_generator_streams(target) if replaced else [{"logStreamNamePrefix": "app/"}]
    start = int(max(since.timestamp(), time.time() - (limit + 2) * WINDOW_SECONDS) * 1000)
    slots = _results_by_window_end(f"/ecs/{MESH_DOMAIN}/{target}-load", start, chunks)
    windows = [_window(slot, lines) for slot, lines in sorted(slots.items())
               if len(lines) >= tasks or slot < time.time() - 20]
    return windows[-limit:]


def _running_generator_streams(target):
    """The log streams of the load test's generators ECS runs now, in chunks
    of as many as one FilterLogEvents call takes."""
    try:
        running = [arn.rsplit("/", 1)[1] for page in ecs.get_paginator("list_tasks").paginate(
                       cluster=CLUSTER, serviceName=f"service-{target}-load", desiredStatus="RUNNING")
                   for arn in page["taskArns"]]
    except ecs.exceptions.ServiceNotFoundException:
        running = []  # the stack is deleting the test, or hasn't created its service yet
    streams = [f"app/app/{task_id}" for task_id in running]
    return [{"logStreamNames": streams[i:i + MAX_LOG_STREAMS]} for i in range(0, len(streams), MAX_LOG_STREAMS)]


def _results_by_window_end(group, start, chunks):
    """{the :00 or :30 a window ended on: [each task's result line for it]},
    from the result lines the generators wrote to the log group since `start`."""
    slots = defaultdict(list)
    try:
        for chunk in chunks:
            for event in _log_events(group, start, chunk):
                try:
                    line = json.loads(event["message"])
                    end = _epoch(line["StartTime"]) + line.get("ActualDuration", WINDOW_SECONDS * 1e9) / 1e9
                    slots[round(end / WINDOW_SECONDS) * WINDOW_SECONDS].append(line)
                except (ValueError, KeyError, TypeError):
                    pass  # not a result line
    except logs.exceptions.ResourceNotFoundException:
        pass  # the stack hasn't created its log group yet
    return slots


def _log_events(group, start, chunk):
    """The events of one chunk of a load test's log streams.

    FilterLogEvents refuses a whole call if one named stream doesn't exist,
    which is the case for a generator that a replace has just started, so a
    refused chunk is read one stream at a time and the missing ones skipped.
    A missing log group still raises ResourceNotFoundException."""
    def read(**names):
        return [event for page in logs.get_paginator("filter_log_events").paginate(
            logGroupName=group, startTime=start, **names) for event in page["events"]]
    try:
        return read(**chunk)
    except logs.exceptions.ResourceNotFoundException:
        if len(chunk.get("logStreamNames", [])) < 2:
            raise
    events = []
    for name in chunk["logStreamNames"]:
        try:
            events += read(logStreamNames=[name])
        except logs.exceptions.ResourceNotFoundException:
            pass  # this generator hasn't written its first line yet
    return events


def create_load(target, body):
    """Start a load test against a READY service, or move the one running onto these settings."""
    row = _registry_row(target) if NAME_RE.match(target) else None
    if not row:
        return _resp(404, {"error": f"service '{target}' is not in the mesh"})
    counts, routed, _ = _counts_and_routed([row], _task_counts)
    status = _status(row, counts, routed)
    # A target still being created is fine: its generators' requests fail
    # until the mesh routes it, and the results show that as errors.
    if status not in ("CREATING", "READY", "UPDATING") or "port" not in row:
        return _resp(409, {"error": f"service '{target}' is {status}; a load test needs it created or on its way"})
    path = body.get("path", "/")
    if not isinstance(path, str) or not PATH_RE.match(path):
        raise BadRequest("path must be a URL path, like /forward/predict")
    tps = _int(body, "tps", None, 1, 1_000_000)
    delay = _int(body, "delayMs", 0, 0, 10000)
    response, request = _int(body, "responseBytes", 0, 0, 262144), _int(body, "requestBytes", 0, 0, 262144)
    tasks, task_tps, per_task = _load_plan(tps, delay, response + request)
    if tasks > MAX_TASKS:
        raise BadRequest(f"{tps} TPS at these settings needs {tasks} load tasks, and a test can have "
                         f"{MAX_TASKS}: up to {per_task * MAX_TASKS} TPS")
    params = dict(
        Target=target,
        TargetPort=row["port"]["N"],
        ImageUri=LOAD_IMAGE,
        Tps=tps,
        Tasks=tasks,
        TaskTps=task_tps,
        DelayMs=delay,
        ResponseBytes=response,
        RequestBytes=request,
        Path=path,
        ContainerCpu=_generator_cpu(task_tps),
    )
    summary = {"target": target, "service": f"{target}-load", "tps": tps, "tasks": tasks,
               "taskTps": task_tps, "taskCpu": 2 * _generator_cpu(task_tps) + 64, "targetStatus": status}
    if _create_stack(f"mesh-load-{target}", LOAD_TEMPLATE_URL, **params):
        return _resp(202, {**summary, "status": "STARTING"})
    return _replace_load(target, params, summary)


def _replace_load(target, params, summary):
    """POST on a running load test: move its stack onto the new settings,
    which replaces its generators. GET then shows only the new ones' results."""
    stack = _stack(f"mesh-load-{target}")
    state = stack["StackStatus"] if stack else "DELETE_IN_PROGRESS"
    if state.endswith("_IN_PROGRESS") or state.startswith("DELETE"):
        return _resp(409, {"error": f"the load test against '{target}' is changing; try again in a minute"})
    if state not in ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"):
        return _resp(409, {"error": f"the load test against '{target}' failed ({state}); "
                                    "delete it and create it again"})
    previous = {k: v for k, v in _load_settings(stack).items()
                if k in ("tps", "delayMs", "requestBytes", "responseBytes", "path", "tasks")}
    try:
        kept = [{"ParameterKey": p["ParameterKey"], "UsePreviousValue": True} for p in stack["Parameters"]
                if p["ParameterKey"] not in params]  # e.g. ViaEdge, which this API doesn't set
        _cfn_write(cfn.update_stack, StackName=stack["StackId"], TemplateURL=LOAD_TEMPLATE_URL,
                   Parameters=[{"ParameterKey": k, "ParameterValue": str(v)} for k, v in params.items()] + kept)
    except cfn.exceptions.ClientError as e:
        if "No updates are to be performed" not in str(e):
            raise
        return _resp(200, {**summary, "status": "UNCHANGED", "previous": previous})
    return _resp(202, {**summary, "status": "REPLACING", "previous": previous})


def _load_settings(stack):
    """What a load test was asked for, from its stack's parameters. A stack
    with no Tasks or TaskTps parameter runs one task at the full TPS."""
    p = {x["ParameterKey"]: x["ParameterValue"] for x in stack["Parameters"]}
    return {
        "tps": int(p["Tps"]),
        "tasks": int(p.get("Tasks", 1)),
        "taskTps": float(p.get("TaskTps", p["Tps"])),
        # The CPU units each generator task reserves: Fortio, Envoy and the agent.
        "taskCpu": 2 * int(p.get("ContainerCpu", CONTAINER_CPU)) + 64,
        "delayMs": int(p["DelayMs"]),
        "responseBytes": int(p["ResponseBytes"]),
        "requestBytes": int(p["RequestBytes"]),
        "path": p["Path"],
    }


def get_load(target):
    """A load test's settings, its status, and its latest result windows."""
    stack = _stack(f"mesh-load-{target}")
    if not stack:
        return _resp(404, {"error": f"no load test against '{target}'"})
    settings = _load_settings(stack)
    updated = stack.get("LastUpdatedTime")
    # The log read on the pool, the counts here: _task_counts uses the pool itself.
    windows = pool.submit(_windows, target, updated or stack["CreationTime"], settings["tasks"],
                          replaced=bool(updated))
    running = _running(f"{target}-load")
    windows = windows.result()
    return _resp(200, {
        "target": target,
        "service": f"{target}-load",
        "status": _load_status(stack["StackStatus"], bool(windows), running),
        **settings,
        "windows": windows,
    })


# Every stack in the account, as last listed, for GET /load: a room's
# dashboards poll it, and a fresh list is one DescribeStacks per 100 stacks.
LIST_STACKS_SECONDS = 3
_listed_stacks = {"at": float("-inf"), "stacks": []}


def _all_stacks():
    """Every stack, a page at a time, each page tried again on its own."""
    if time.monotonic() - _listed_stacks["at"] < LIST_STACKS_SECONDS:
        return _listed_stacks["stacks"]
    stacks, token = [], None
    while True:
        page = _cfn_read(cfn.describe_stacks, **({"NextToken": token} if token else {}))
        stacks += page["Stacks"]
        token = page.get("NextToken")
        if not token:
            break
    _listed_stacks.update(at=time.monotonic(), stacks=stacks)
    return stacks


def list_loads():
    """Every load test with its settings: one DescribeStacks pass, which
    returns parameters too, and no log reads, so it is cheap to poll."""
    stacks = _all_stacks()
    loads = sorted(
        (
            {"target": s["StackName"][len("mesh-load-"):], "status": _load_status(s["StackStatus"]),
             **_load_settings(s)}
            for s in stacks
            if s["StackName"].startswith("mesh-load-")
        ),
        key=lambda load: load["target"],
    )
    return _resp(200, {"count": len(loads), "loads": loads})


def delete_load(target):
    """Delete the load test's stack, and with it its generators."""
    stack = _stack(f"mesh-load-{target}")
    if not stack:
        return _resp(404, {"error": f"no load test against '{target}'"})
    if stack["StackStatus"].startswith("UPDATE") and stack["StackStatus"].endswith("_IN_PROGRESS"):
        # CloudFormation refuses to delete a stack mid-update, as just after a replace.
        return _resp(409, {"error": f"the load test against '{target}' is changing; try again in a minute"})
    refused = _delete_stack(f"mesh-load-{target}", f"the load test against '{target}'")
    if refused:
        return refused
    return _resp(202, {"target": target, "status": "STOPPING"})


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

ROUTES = {
    ("POST", "/services/{name}"): lambda p, b, by: create_service(p["name"], b, by),
    ("GET", "/services"): lambda p, b, by: list_services(),
    ("GET", "/services/{name}"): lambda p, b, by: get_service(p["name"]),
    ("PATCH", "/services/{name}"): lambda p, b, by: scale_service(p["name"], b),
    ("DELETE", "/services/{name}"): lambda p, b, by: delete_service(p["name"]),
    ("POST", "/services/{name}/execute"): lambda p, b, by: execute_command(
        p["name"], b.get("command"), b.get("task"), b.get("container")),
    ("POST", "/load/{target}"): lambda p, b, by: create_load(p["target"], b),
    ("GET", "/load"): lambda p, b, by: list_loads(),
    ("GET", "/load/{target}"): lambda p, b, by: get_load(p["target"]),
    ("DELETE", "/load/{target}"): lambda p, b, by: delete_load(p["target"]),
}


def handler(event, context):
    """API Gateway's entrypoint: the route's answer, or a 400 for a bad request
    and a 429 for one AWS is throttling."""
    route = ROUTES.get((event["httpMethod"], event["resource"]))
    if not route:
        return _resp(405, {"error": f"unsupported route {event['httpMethod']} {event['resource']}"})
    _deadline[0] = time.monotonic() + CFN_DEADLINE_SECONDS
    try:
        body = json.loads(event.get("body") or "{}")
        if not isinstance(body, dict):
            raise BadRequest("request body must be a JSON object")
        # API Gateway has checked the caller's SigV4 signature: this is who they are.
        by = ((event.get("requestContext") or {}).get("identity") or {}).get("userArn") or "unknown"
        return route(event.get("pathParameters") or {}, body, by)
    except json.JSONDecodeError:
        return _resp(400, {"error": "request body must be JSON"})
    except BadRequest as e:
        return _resp(400, {"error": str(e)})
    except Busy as e:
        return _resp(429, {"error": str(e)})
    except InDoubt as e:
        return _resp(502, {"error": str(e)})
    finally:
        _deadline[0] = None
