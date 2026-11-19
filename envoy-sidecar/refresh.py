"""Delivery: keeps this proxy's copy of the four files in step with S3.

The control plane writes cds, eds, lds and rds.yaml to the S3 bucket. This
process polls them with conditional GETs and moves each new version into
/etc/envoy, where Envoy watches for it.

    refresh.py --once   fetch every file now, and fail if any is missing
    refresh.py          check every 5 seconds, forever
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


def refresh():
    """Install every file that changed in S3, and return their names."""
    changed = {}
    for name in FILES:
        body = fetch(name)
        if body is not None:
            changed[name] = body

    # Endpoints go in first: Envoy rejects a cds.yaml that names a cluster
    # whose endpoints file doesn't exist yet.
    if "eds.yaml" in changed:
        split_endpoints(changed["eds.yaml"])
    for name, body in changed.items():
        install(os.path.join(CONFIG_DIR, name), body)
    return list(changed)


def fetch(name):
    """The file from S3 if it differs from our copy, else None."""
    request = {"Bucket": BUCKET, "Key": f"{PREFIX}/{name}"}
    ours = read(os.path.join(CONFIG_DIR, name))
    if ours is not None:
        # S3's ETag is the MD5 of the file, so our copy names its own version.
        request["IfNoneMatch"] = f'"{md5(ours)}"'
    try:
        return s3.get_object(**request)["Body"].read()
    except ClientError as e:
        if e.response["Error"]["Code"] in ("304", "NotModified"):
            return None
        raise


def split_endpoints(body):
    """Envoy reads one service's endpoints per file, so eds.yaml becomes
    eds/<service>.yaml, rewriting only the services whose endpoints changed."""
    for assignment in yaml.safe_load(body)["resources"]:
        path = os.path.join(EDS_DIR, assignment["cluster_name"] + ".yaml")
        part = {"resources": [assignment]}
        text = yaml.safe_dump(part, sort_keys=False, indent=4).encode()
        if read(path) != text:
            install(path, text)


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
