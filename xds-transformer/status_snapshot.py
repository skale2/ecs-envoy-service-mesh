"""The mesh's status for the service API, written at the end of every pass.

GET /services used to ask ECS for every service's task counts on every
request: ten services to a DescribeServices call, so a room asking at once
was thousands of calls, and ECS throttled them. The transformer already runs
once per task change and once a minute, alone, so it asks ECS once a pass and
writes the answer to one object the API reads instead:

  {"at": <this pass>, "countsAt": <when ECS was last asked>,
   "ecs": {<service>: {"desired", "running", "pending", "rollout", "deployments"}},
   "routing": {<service>: {"endpoints": <its tasks>, "edsAt": <when the files first carried them>}}}

Nothing that routes traffic reads it: a failed write costs only freshness.
"""

import gzip
import json
import logging
import time
from datetime import datetime, timezone

from botocore.exceptions import BotoCoreError, ClientError

import aws_io

KEY = "mesh/status/services.json.gz"
# ECS is asked at most this often, should a run of passes be very short.
MIN_SWEEP_SECONDS = 2.0
_counts = {"sweptAt": float("-inf"), "at": None, "ecs": {}}

logger = logging.getLogger(__name__)


def write(bucket, cluster, endpoints, eds_written):
    """Write the snapshot. `endpoints` is this pass's {service: [task, ...]};
    `eds_written` is {service: datetime}, when the files first carried its
    endpoints as they are now."""
    now = datetime.now(timezone.utc)
    if time.monotonic() - _counts["sweptAt"] >= MIN_SWEEP_SECONDS:
        _counts["sweptAt"] = time.monotonic()
        try:
            _counts["ecs"], _counts["at"] = aws_io.service_counts(cluster), now.isoformat()
        except (ClientError, BotoCoreError):  # throttled or unreachable: keep the last counts and their time
            logger.warning("ECS service counts not refreshed", exc_info=True)
    snapshot = {
        "at": now.isoformat(),
        "countsAt": _counts["at"],
        "ecs": _counts["ecs"],
        "routing": {name: {"endpoints": len(tasks), "edsAt": eds_written[name].isoformat()}
                    for name, tasks in endpoints.items() if name in eds_written},
    }
    try:
        # Written every pass, even unchanged: "at" is how the API knows the snapshot is current.
        aws_io.put_if_changed(bucket, KEY, gzip.compress(json.dumps(snapshot, sort_keys=True).encode(), mtime=0), {})
    except (ClientError, BotoCoreError):
        logger.warning("status snapshot not written", exc_info=True)
