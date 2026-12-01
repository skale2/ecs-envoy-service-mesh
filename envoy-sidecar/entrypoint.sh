#!/bin/bash
# Starts Envoy, as a sidecar (SIDECAR=1, the default) or as the edge proxy (SIDECAR=0).
#
#   1. Interception: iptables hands Envoy every outbound connection (sidecar only)
#   2. Bootstrap:    fetch this proxy's config from S3 (refresh.py) and point Envoy at its files
#   3. Start:        keep the files current in the background, and run Envoy
#
# Needs SERVICE_NAME, S3_BUCKET (refresh.py reads it) and AWS_REGION.
set -euo pipefail

SIDECAR="${SIDECAR:-1}"
CONFIG_DIR="/etc/envoy"
ENVOY_PORT=15000    # Envoy's listener (in lds.yaml), where intercepted connections go
ENVOY_UID=101       # the user Envoy runs as (the image's USER)

# =============================================================================
# 1. Interception
#
# The containers in a task share one network namespace, so these rules catch
# the app's connections too. The app dials predict.demo.mesh:8080 as usual;
# the kernel hands the connection to Envoy on :15000 instead.
#
# Envoy's user may run these six commands as root, and nothing else: sudoers
# lists each one word for word, with ENVOY_UID and ENVOY_PORT written out, so
# a change to a rule here is a change to sudoers too.
# =============================================================================
if [ "${SIDECAR}" = "1" ]; then
    sudo iptables -t nat -N ENVOY_EGRESS
    # Envoy's own traffic, or every upstream call would loop back into Envoy.
    sudo iptables -t nat -A ENVOY_EGRESS -m owner --uid-owner ${ENVOY_UID} -j RETURN
    # Link-local, where the task's credentials and metadata live.
    sudo iptables -t nat -A ENVOY_EGRESS -d 169.254.0.0/16 -j RETURN
    # HTTPS, so calls to AWS APIs go straight out.
    sudo iptables -t nat -A ENVOY_EGRESS -p tcp --dport 443 -j RETURN
    # Everything else goes to Envoy's listener.
    sudo iptables -t nat -A ENVOY_EGRESS -p tcp -j REDIRECT --to ${ENVOY_PORT}
    # Apply the chain to every outbound connection that isn't to this task itself.
    sudo iptables -t nat -A OUTPUT -p tcp -m addrtype ! --dst-type LOCAL -j ENVOY_EGRESS
fi

# =============================================================================
# 2. Bootstrap
#
# No control-plane address: Envoy reads its clusters and listener from files,
# and reloads one when a new version is moved into place.
# =============================================================================

# S3 can be a moment behind a brand-new mesh, so try for a minute, then start
# on empty files and let the refresh loop fill them in.
for attempt in $(seq 1 12); do
    python3 /usr/local/bin/refresh.py --once && break
    echo "config fetch ${attempt}/12 failed; retrying in 5 s"
    sleep 5
done
for file in cds.yaml eds.yaml lds.yaml rds.yaml "eds/${SERVICE_NAME}.yaml"; do
    [ -f "${CONFIG_DIR}/${file}" ] || echo 'resources: []' > "${CONFIG_DIR}/${file}"
done

# Zone-aware routing needs this task's zone, from ECS's task metadata. Off
# ECS, or if the lookup fails, the zone is left empty.
task_zone() {
    curl -fsS --max-time 2 "${ECS_CONTAINER_METADATA_URI_V4:-}/task" |
        python3 -c 'import json, sys; print(json.load(sys.stdin)["AvailabilityZone"])'
}
ZONE=$(task_zone 2>/dev/null) || ZONE=""

OWN_ENDPOINTS="${CONFIG_DIR}/eds/${SERVICE_NAME}.yaml"
cat > "${CONFIG_DIR}/envoy.yaml" <<EOF
node:
    id: ${SERVICE_NAME}-${HOSTNAME}
    cluster: ${SERVICE_NAME}
    locality: {region: "${AWS_REGION}", zone: "${ZONE}"}

dynamic_resources:
    cds_config:
        path_config_source:
            path: ${CONFIG_DIR}/cds.yaml
    lds_config:
        path_config_source:
            path: ${CONFIG_DIR}/lds.yaml

# Zone-aware routing compares how an upstream's tasks spread across zones with
# how this service's own do, and Envoy reads the latter from a "local cluster":
# this service's endpoints, from the same file its callers read.
cluster_manager:
    local_cluster_name: local
static_resources:
    clusters:
    -   name: local
        type: EDS
        connect_timeout: 0.25s
        eds_cluster_config:
            service_name: ${SERVICE_NAME}
            eds_config:
                path_config_source:
                    path: ${OWN_ENDPOINTS}

# Metrics go to the CloudWatch agent sidecar, tagged with the service.
stats_sinks:
-   name: envoy.stat_sinks.dog_statsd
    typed_config:
        "@type": type.googleapis.com/envoy.config.metrics.v3.DogStatsdSink
        address: {socket_address: {address: 127.0.0.1, port_value: 8126, protocol: UDP}}
stats_config:
    stats_tags:
    -   tag_name: mesh.service
        fixed_value: ${SERVICE_NAME}
EOF

# =============================================================================
# 3. Start
# =============================================================================
python3 /usr/local/bin/refresh.py &

# What every proxy's bootstrap shares is in two files beside envoy.yaml, and
# Envoy merges them in (--config-yaml):
#
#   admin.yaml            the loopback admin interface and its read-only view
#   bootstrap-extra.yaml  the stats Envoy keeps. The image ships it; without
#                         it, Envoy runs on admin.yaml alone.
#
# The two are read as one YAML document, so they must not share a top-level
# key (admin, static_resources). A key that envoy.yaml also sets, such as
# stats_config, is merged into envoy.yaml's field by field, not replaced.
EXTRA="${CONFIG_DIR}/bootstrap-extra.yaml"
[ -f "${EXTRA}" ] || EXTRA=/dev/null
exec envoy -c "${CONFIG_DIR}/envoy.yaml" --config-yaml "$(cat "${CONFIG_DIR}/admin.yaml" "${EXTRA}")"
