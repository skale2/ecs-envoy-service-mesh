"""Delivery: keeps this proxy's copy of its four files in step with S3.

The control plane writes each proxy's config to the S3 bucket as four files
of its own, with only the services it calls:

    mesh/services/<SERVICE_NAME>/{cds,eds,lds,rds}.yaml

This process polls them and moves each new version into /etc/envoy, where
Envoy watches for it. eds.yaml is split into a file per service, as Envoy
reads it.

    refresh.py --once   fetch every file now, and fail if any is missing
    refresh.py          check every 5 seconds, forever

Until the proxy has files of its own (a 404), or with PER_SERVICE_XDS=0, it
reads the whole mesh's four files, mesh/{cds,eds,lds,rds}.yaml, the same way.
"""

import hashlib
import os
import sys
import time

import botocore.session
import yaml
from botocore.exceptions import ClientError

BUCKET = os.environ["S3_BUCKET"]
REGION = os.environ["AWS_REGION"]
PREFIX = "mesh"
OWN_FILES = f"{PREFIX}/services/{os.environ.get('SERVICE_NAME', '')}"
# "0" ignores this proxy's own files and reads the whole mesh's.
PER_SERVICE = os.environ.get("PER_SERVICE_XDS", "1") != "0"
# Clusters are fetched before endpoints, the reverse of the order the
# transformer writes them, so every cluster in a cds.yaml we fetch has its
# endpoints in the eds.yaml we fetch next.
FILES = ["cds.yaml", "eds.yaml", "lds.yaml", "rds.yaml"]
INTERVAL_SECONDS = 5

CONFIG_DIR = "/etc/envoy"
EDS_DIR = os.path.join(CONFIG_DIR, "eds")

s3 = botocore.session.get_session().create_client("s3", region_name=REGION)


def main():
    os.makedirs(EDS_DIR, exist_ok=True)
    if "--once" in sys.argv:
        try:
            refresh()
        except Exception as e:
            sys.exit(f"config fetch failed: {e}")
        return

    # One long-lived process: a check costs a request, not a program start.
    while True:
        time.sleep(INTERVAL_SECONDS)
        try:
            for name in refresh():
                print(f"updated {name}", flush=True)
        except Exception as e:  # tried again on the next pass
            print(f"refresh failed: {e}", flush=True)


class Stale(Exception):
    """The files are from either side of a change: one names a cluster
    another doesn't have yet. Try again."""


def refresh():
    """Install every one of our four files that changed in S3, and return
    their names. They are our own, or the whole mesh's until we have our own."""
    changed = fetch_all(OWN_FILES) if PER_SERVICE else None
    if changed is None:
        changed = fetch_all(PREFIX)
    if changed is None:
        raise FileNotFoundError(f"no config in s3://{BUCKET}/{PREFIX}/ yet")
    # Endpoints go in first: Envoy rejects a cds.yaml that names a cluster
    # whose endpoints file doesn't exist yet.
    if "eds.yaml" in changed:
        split_endpoints(changed["eds.yaml"])
        install(os.path.join(CONFIG_DIR, "eds.yaml"), changed["eds.yaml"])
    lacking = unresolved(changed)
    if lacking:
        raise Stale(f"cluster(s) {', '.join(lacking)} named but not here yet")
    return (["eds.yaml"] if "eds.yaml" in changed else []) + install_in_order(changed)


def fetch_all(prefix):
    """{name: bytes} of each of the four files under `prefix` that differs
    from our copy, or None if any of them isn't there."""
    changed = {}
    for name in FILES:
        body = fetch(f"{prefix}/{name}")
        if body is MISSING:
            return None
        if body is not None:
            changed[name] = body
    return changed


MISSING = object()


def fetch(key):
    """The object if it differs from our copy, None if it doesn't, and
    MISSING if there is no such object."""
    request = {"Bucket": BUCKET, "Key": key}
    ours = read(os.path.join(CONFIG_DIR, os.path.basename(key)))
    if ours is not None:
        # S3's ETag is the MD5 of the file, so our copy names its own version.
        request["IfNoneMatch"] = f'"{md5(ours)}"'
    try:
        return s3.get_object(**request)["Body"].read()
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code in ("304", "NotModified"):
            return None
        # The task role may list the bucket, so a missing key is a 404; a 403
        # is a real refusal, and is retried rather than taken as "no files".
        if code in ("404", "NoSuchKey"):
            return MISSING
        raise


def unresolved(changed):
    """The clusters that the routes name and cds.yaml lacks, or that cds.yaml
    names and whose endpoints aren't on disk, once `changed` is in place: what
    files fetched on either side of a change look like."""
    if not {"cds.yaml", "rds.yaml"} & set(changed):
        return []
    cds, rds = (changed.get(name) or read(os.path.join(CONFIG_DIR, name)) for name in ("cds.yaml", "rds.yaml"))
    clusters = clusters_in(cds)
    routed = {route["route"]["cluster"] for table in (yaml.safe_load(rds or b"") or {}).get("resources") or []
              for host in table.get("virtual_hosts", []) for route in host["routes"]}
    empty = {c["name"] for c in clusters
             if c.get("type") == "EDS" and read(os.path.join(EDS_DIR, c["name"] + ".yaml")) is None}
    return sorted((routed - {c["name"] for c in clusters}) | empty)


def install_in_order(changed):
    """Install cds.yaml, lds.yaml and rds.yaml, those of them in `changed`,
    and return their names.

    A cluster is added before a route names it, and a route goes before its
    cluster does, so no request meets a route to a cluster Envoy lacks. When
    one change does both, clusters old and new go in first, then the routes,
    then the clusters as they are now."""
    ours = clusters_in(read(os.path.join(CONFIG_DIR, "cds.yaml")))
    clusters = clusters_in(changed["cds.yaml"]) if "cds.yaml" in changed else ours
    new = {c["name"] for c in clusters}
    removed, added = {c["name"] for c in ours} - new, new - {c["name"] for c in ours}
    steps = []
    if removed and added:
        steps.append(("cds.yaml", dump({"resources": clusters + [c for c in ours if c["name"] in removed]})))
    order = ["rds.yaml", "lds.yaml", "cds.yaml"] if removed else ["cds.yaml", "lds.yaml", "rds.yaml"]
    steps += [(name, changed[name]) for name in order if name in changed]
    for name, body in steps:
        install(os.path.join(CONFIG_DIR, name), body)
    return [name for name in order if name in changed]


def split_endpoints(body):
    """Envoy reads one service's endpoints per file, so eds.yaml becomes
    eds/<service>.yaml, rewriting only the services whose endpoints changed."""
    for assignment in yaml.safe_load(body)["resources"]:
        path = os.path.join(EDS_DIR, assignment["cluster_name"] + ".yaml")
        text = dump({"resources": [assignment]})
        if read(path) != text:
            install(path, text)


def clusters_in(cds):
    """The clusters a cds.yaml's bytes hold; none for no file."""
    return (yaml.safe_load(cds or b"") or {}).get("resources") or []


def dump(content):
    """The bytes the transformer writes for the same content."""
    return yaml.safe_dump(content, sort_keys=False, indent=4).encode()


def install(path, body):
    """Write beside, then rename over: Envoy sees the move, never half a file."""
    temporary = path + ".tmp"
    with open(temporary, "wb") as f:
        f.write(body)
    os.replace(temporary, path)


def read(path):
    """The file's bytes, or None if it doesn't exist yet."""
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def md5(body):
    return hashlib.md5(body, usedforsecurity=False).hexdigest()


if __name__ == "__main__":
    main()
