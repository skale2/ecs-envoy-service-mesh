/** Ports, sizes and images the mesh's constructs share. */

/** Envoy's listener port — receives intercepted (sidecar) or NLB-forwarded (edge) traffic. */
export const ENVOY_LISTENER_PORT = 15000;

/** Envoy's admin interface port — exposes /ready health check and operational endpoints. */
export const ENVOY_ADMIN_PORT = 9901;

/** CPU units the app container and the Envoy sidecar each reserve, unless a service asks for more. */
export const DEFAULT_CONTAINER_CPU = 256;

/** Default application container port when not explicitly configured. */
export const DEFAULT_APP_PORT = 8080;

/** CloudWatch agent StatsD port — receives DogStatsD metrics from Envoy over UDP. */
export const CLOUDWATCH_STATSD_PORT = 8126;

/** CloudWatch agent image, used by every mesh task to ship Envoy's metrics. */
export const CLOUDWATCH_AGENT_IMAGE =
  'public.ecr.aws/cloudwatch-agent/cloudwatch-agent:latest';

/** CPU units the CloudWatch agent reserves, in every task that runs one. */
export const CLOUDWATCH_AGENT_CPU = 64;

/** Memory the CloudWatch agent reserves, in every task that runs one. */
export const CLOUDWATCH_AGENT_MEMORY_MIB = 128;

/** The CloudWatch namespace Envoy's stats are published in, and the dashboards read. */
export const ENVOY_METRICS_NAMESPACE = '/ecs/envoy-mesh/StatsD';

/** The CloudWatch agent's config: Envoy's DogStatsD in, one aggregate a minute out. */
export const CLOUDWATCH_AGENT_CONFIG = JSON.stringify({
  metrics: {
    namespace: ENVOY_METRICS_NAMESPACE,
    metrics_collected: {
      statsd: { service_address: `:${CLOUDWATCH_STATSD_PORT}`, metrics_aggregation_interval: 60 },
    },
  },
});
