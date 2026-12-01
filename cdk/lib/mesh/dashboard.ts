import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import { Construct } from 'constructs';
import { ENVOY_METRICS_NAMESPACE } from './constants';

// The dimension sets the CloudWatch agent publishes Envoy's stats with.
const EDGE = 'envoy.cluster_name,mesh.service,metric_type';
const EDGE_BY_CLASS = 'envoy.cluster_name,envoy.response_code_class,mesh.service,metric_type';
const SERVER = 'mesh.service,metric_type';

const search = (schema: string, where: string, stat: string) =>
  `SEARCH('{${ENVOY_METRICS_NAMESPACE},${schema}} ${where}', '${stat}', 60)`;

/**
 * A CloudWatch dashboard for one mesh service, `mesh-<service>`, built from
 * Envoy's own stats only.
 *
 * Inbound is what every caller's Envoy (the edge proxy's included) sends the
 * service: a service's own Envoy never sees its inbound traffic, because
 * iptables hands Envoy outbound connections only. Outbound is what its own
 * Envoy sends, so a service without a sidecar has no outbound row. SEARCH
 * keeps the graphs current as callers and targets come and go.
 */
export function addServiceDashboard(scope: Construct, name: string, withSidecar: boolean) {
  const region = cdk.Stack.of(scope).region;
  const calls = `envoy.cluster_name="${name}"`;
  const sends = `mesh.service="${name}" NOT envoy.cluster_name="envoy_admin"`;
  const graph = (title: string, yLabel: string, expressions: string[]) => ({
    type: 'metric',
    width: 8,
    height: 6,
    properties: {
      title,
      region,
      view: 'timeSeries',
      stacked: false,
      period: 60,
      yAxis: { left: { min: 0, label: yLabel, showUnits: false } },
      metrics: expressions.map((expression, i) => [{ expression, id: `e${i}` }]),
    },
  });

  const widgets: object[] = [
    {
      type: 'text',
      width: 24,
      height: 2,
      properties: {
        markdown: `## ${name}\nEnvoy's own stats. **Inbound**: what every caller's Envoy, the edge proxy's ` +
          'included, sends this service. **Outbound**: what its own Envoy sends.',
      },
    },
    graph('Inbound requests per minute, by caller', 'requests', [
      search(EDGE, `MetricName="envoy_cluster_upstream_rq_total" ${calls}`, 'Sum')]),
    graph('Inbound 4xx and 5xx per minute, by caller', 'responses', [
      search(EDGE_BY_CLASS, `MetricName="envoy_cluster_upstream_rq_xx" ${calls} envoy.response_code_class="4"`, 'Sum'),
      search(EDGE_BY_CLASS, `MetricName="envoy_cluster_upstream_rq_xx" ${calls} envoy.response_code_class="5"`, 'Sum')]),
    graph('Inbound latency p99, by caller', 'ms', [
      search(EDGE, `MetricName="envoy_cluster_upstream_rq_time" ${calls}`, 'p99')]),
    graph('Inbound latency p50, by caller', 'ms', [
      search(EDGE, `MetricName="envoy_cluster_upstream_rq_time" ${calls}`, 'p50')]),
    graph("2xx answers per minute, by caller's zone and replica's zone", 'answers', [
      search(EDGE_BY_CLASS, `zone upstream_rq_xx ${calls} envoy.response_code_class="2"`, 'Sum')]),
    graph('Healthy replicas, as callers see them', 'replicas', [
      `MAX(${search(EDGE, `MetricName="envoy_cluster_membership_healthy" ${calls}`, 'Average')})`]),
  ];
  if (withSidecar) {
    widgets.push(
      graph('Outbound requests per minute, by target', 'requests', [
        search(EDGE, `MetricName="envoy_cluster_upstream_rq_total" ${sends}`, 'Sum')]),
      graph('Outbound latency p99, by target', 'ms', [
        search(EDGE, `MetricName="envoy_cluster_upstream_rq_time" ${sends}`, 'p99')]),
      graph('Envoy memory per task', 'MB', [
        `AVG(${search(SERVER, `MetricName="envoy_server_memory_allocated" mesh.service="${name}"`, 'Average')}) / 1048576`]),
    );
  }

  new cloudwatch.CfnDashboard(scope, 'Dashboard', {
    dashboardName: cdk.Fn.join('', ['mesh-', name]),
    dashboardBody: cdk.Stack.of(scope).toJsonString({ widgets }),
  });
}
