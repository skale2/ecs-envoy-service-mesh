# One image for both roles, the sidecar and the edge proxy: the official Envoy
# image, plus iptables for interception and a small Python process that keeps
# the config files in step with S3.

# nosec: the official image of Envoy, a CNCF project.
FROM envoyproxy/envoy:v1.36-latest

#   bash               entrypoint.sh
#   curl               health checks, and the task's zone from ECS metadata
#   dnsutils           dig and nslookup, for looking at the mesh's names from the task
#   iptables, sudo     the sidecar's interception rules (the edge proxy skips them)
#   python3            refresh.py, and entrypoint.sh's read of the task metadata
#   python3-botocore   refresh.py's reads from S3
#   python3-yaml       refresh.py's YAML: Envoy's files, put together from the shards
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        bash \
        curl \
        dnsutils \
        iptables \
        python3 \
        python3-botocore \
        python3-yaml \
        sudo \
    && rm -rf /var/lib/apt/lists/*

# Envoy runs as UID 101, which is also how iptables tells its traffic from the
# app's. It needs root only for the iptables rules at startup, and sudo lets
# it run those six commands and nothing else (see sudoers). The build fails
# if the file doesn't parse.
COPY sudoers /etc/sudoers.d/mesh-intercept
RUN chmod 0440 /etc/sudoers.d/mesh-intercept && visudo -cf /etc/sudoers.d/mesh-intercept

COPY admin.yaml bootstrap-extra.yaml /etc/envoy/
COPY entrypoint.sh refresh.py /usr/local/bin/
RUN mkdir -p /etc/envoy/eds && chown -R 101:101 /etc/envoy && \
    chmod +x /usr/local/bin/entrypoint.sh

EXPOSE 15000 9901
USER 101
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
