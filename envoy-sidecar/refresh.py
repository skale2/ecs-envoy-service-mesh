"""Delivery: keeps this proxy's copy of the four files in step with S3.

The control plane writes the mesh's config to the S3 bucket. This process
polls it and moves each new version of the four files into /etc/envoy, where
Envoy watches for it.

    refresh.py --once   fetch every file now, and fail if any is missing
    refresh.py          check every 5 seconds, forever

A check is one conditional GET, of a manifest: the version of every shard of
the mesh's config, a service's endpoints in one and its cluster and route in
another. Only the shards that changed are fetched, and the four files Envoy
reads are put together from them here. The manifest is the mesh-wide one,
unless it says this service has one of its own, of what it calls. With no
manifest at all (a transformer from before shards) the four files are
fetched whole, as they were.
"""

import gzip
import hashlib
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import botocore.session
import yaml
from botocore.exceptions import ClientError

BUCKET = os.environ["S3_BUCKET"]
REGION = os.environ["AWS_REGION"]
PREFIX = "mesh"
XDS = f"{PREFIX}/xds"
MESH_MANIFEST = f"{XDS}/manifest.json.gz"
SERVICE = os.environ.get("SERVICE_NAME", "")
OWN_MANIFEST = f"{XDS}/manifests/{SERVICE}.json.gz"
# Clusters are fetched before endpoints, the reverse of the order the
# transformer writes them, so every cluster in a cds.yaml we fetch has its
# endpoints in the eds.yaml we fetch next.
FILES = ["cds.yaml", "eds.yaml", "lds.yaml", "rds.yaml"]
INTERVAL_SECONDS = 5

CONFIG_DIR = "/etc/envoy"
EDS_DIR = os.path.join(CONFIG_DIR, "eds")
SHARD_DIR = os.path.join(CONFIG_DIR, "shards")

s3 = botocore.session.get_session().create_client("s3", region_name=REGION)


def main():
    os.makedirs(EDS_DIR, exist_ok=True)
    os.makedirs(SHARD_DIR, exist_ok=True)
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


# The manifest this proxy follows, and its bytes as last installed.
followed = {"key": None, "body": None}


class Stale(Exception):
    """A shard doesn't match its manifest: a change is being written. Try again."""


def refresh():
    """Install every shard of our manifest that changed, and return the names
    of the shards and files written."""
    key = followed["key"] or MESH_MANIFEST
    body = get(key, ours=followed["body"] if followed["key"] == key else None)
    if body is MISSING and key == OWN_MANIFEST:  # ours is gone: back to the mesh-wide one
        followed.update(key=None, body=None)
        key, body = MESH_MANIFEST, get(MESH_MANIFEST)
    if body is MISSING:
        # Forget the manifest, so that when one is back its shards are
        # checked against these files, even if it is the same as before.
        followed.update(key=None, body=None)
        return refresh_files()
    if body is None:
        return []
    manifest = json.loads(gzip.decompress(body))
    if key == MESH_MANIFEST and SERVICE in manifest.get("scoped", []):
        own = get(OWN_MANIFEST)
        if own not in (None, MISSING):
            key, body, manifest = OWN_MANIFEST, own, json.loads(gzip.decompress(own))
    written = install_manifest(manifest)
    followed.update(key=key, body=body)
    return written


# Shards are fetched a few at a time: a new proxy in a big mesh needs hundreds.
FETCH_THREADS = 8


def install_manifest(manifest):
    """Fetch the shards whose version differs from our copy's, and install
    each that matches the manifest as it comes; then put together the files
    Envoy reads. A shard that doesn't match yet stops the put-together, and
    the next pass fetches only what is still behind.

    Installing a shard early is safe: an endpoints file is read only by its
    own cluster and is never older than ours, and cluster and base shards sit
    in SHARD_DIR, which Envoy doesn't read. New clusters' endpoints are thus
    in place before cds.yaml names them."""
    # Cluster shards have a directory of their own, so no service's name can
    # be the base shard's.
    os.makedirs(os.path.join(SHARD_DIR, "services"), exist_ok=True)
    wanted = {"base.yaml": (f"{XDS}/base.yaml", os.path.join(SHARD_DIR, "base.yaml"), manifest["base"])}
    for name, (eds, cluster) in manifest["services"].items():
        wanted[f"{name}/cluster.yaml"] = (f"{XDS}/services/{name}/cluster.yaml",
                                          os.path.join(SHARD_DIR, "services", f"{name}.yaml"), cluster)
        if eds:
            wanted[f"{name}/eds.yaml"] = (f"{XDS}/services/{name}/eds.yaml", os.path.join(EDS_DIR, f"{name}.yaml"), eds)
    behind = [shard for shard, (key, path, version) in wanted.items()
              if read(path) is None or md5(read(path))[:8] != version]

    def fetch_shard(shard):
        key, path, version = wanted[shard]
        body = get(key)
        if body in (None, MISSING) or md5(body)[:8] != version:
            return False
        install(path, body)
        return True

    with ThreadPoolExecutor(max_workers=FETCH_THREADS) as pool:
        installed = dict(zip(behind, pool.map(fetch_shard, behind)))
    stale = [shard for shard, ok in installed.items() if not ok]
    if stale:
        raise Stale(f"{len(stale)} shard(s), {stale[0]} first, don't match the manifest yet")
    base = yaml.safe_load(read(os.path.join(SHARD_DIR, "base.yaml")))
    shards = [yaml.safe_load(read(wanted[f"{n}/cluster.yaml"][1])) for n in sorted(manifest["services"])]
    shards.append(base["passthrough"])
    files = {
        "cds.yaml": {"resources": [s["cluster"] for s in shards]},
        "lds.yaml": base["listeners"],
        "rds.yaml": {"resources": [{**base["routes"], "virtual_hosts": [s["route"] for s in shards]}]},
    }
    # A cluster is added before a route names it, and a route goes before its
    # cluster does, so no request meets a route to a cluster Envoy lacks. When
    # one change does both, clusters old and new go in first, then the routes,
    # then the clusters as they are now.
    ours = (yaml.safe_load(read(os.path.join(CONFIG_DIR, "cds.yaml")) or b"resources: []") or {}).get("resources") or []
    new = {c["name"] for c in files["cds.yaml"]["resources"]}
    removed, added = {c["name"] for c in ours} - new, new - {c["name"] for c in ours}
    steps = []
    if removed and added:
        union = {"resources": files["cds.yaml"]["resources"] + [c for c in ours if c["name"] in removed]}
        steps.append(("cds.yaml", union))
    order = ["rds.yaml", "lds.yaml", "cds.yaml"] if removed else ["cds.yaml", "lds.yaml", "rds.yaml"]
    steps += [(n, files[n]) for n in order]
    written = list(behind)
    for name, content in steps:
        text = yaml.safe_dump(content, sort_keys=False, indent=4).encode()
        if read(os.path.join(CONFIG_DIR, name)) != text:
            install(os.path.join(CONFIG_DIR, name), text)
            if name not in written:
                written.append(name)
    return written


MISSING = object()


def get(key, ours=None):
    """The object's bytes; None if they are `ours`, unchanged; MISSING if there is none."""
    request = {"Bucket": BUCKET, "Key": key}
    if ours is not None:
        request["IfNoneMatch"] = f'"{md5(ours)}"'
    try:
        return s3.get_object(**request)["Body"].read()
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code in ("304", "NotModified"):
            return None
        # The task role may list the bucket, so a missing key is a 404; a 403
        # is a real refusal, and is retried rather than taken as "no manifest".
        if code in ("404", "NoSuchKey"):
            return MISSING
        raise


def refresh_files():
    """Install every one of the four files that changed in S3, and return their names."""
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
