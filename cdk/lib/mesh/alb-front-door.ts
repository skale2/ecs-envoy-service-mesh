import * as cdk from 'aws-cdk-lib';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as route53 from 'aws-cdk-lib/aws-route53';
import { Construct } from 'constructs';
import { MeshRef } from './ref';

/**
 * The other conventional setup, kept to compare the mesh against: a service
 * with no sidecar, behind an internal Application Load Balancer of its own.
 *
 * An ALB is the closer comparison of the two, because like the mesh it speaks
 * HTTP: it balances per request rather than per connection, routes on host and
 * path, and health-checks with a GET. What it cannot do is skip a hop. A
 * caller reaches an ALB node, which then reaches a task, so every call is two
 * network hops where a sidecar's is one.
 *
 * Cross-zone load balancing stays at the ALB default, on, and cannot be turned
 * off at the load balancer at all -- only per target group. Left at the
 * default, a call lands in the caller's own zone only by chance.
 *
 * The ALB shares the tasks' security group, which already allows traffic
 * within the VPC, so it needs no rules of its own.
 */
export function addAlbFrontDoor(
  scope: Construct, mesh: MeshRef, name: string, appPort: number,
) {
  const lb = new elbv2.CfnLoadBalancer(scope, 'Alb', {
    type: 'application',
    scheme: 'internal',
    subnets: cdk.Fn.split(',', mesh.privateSubnets),
    securityGroups: [mesh.taskSgId],
  });
  const targetGroup = new elbv2.CfnTargetGroup(scope, 'AlbTargets', {
    vpcId: mesh.vpcId,
    protocol: 'HTTP',
    port: appPort,
    targetType: 'ip',
    healthCheckProtocol: 'HTTP',
    healthCheckPath: '/health',
    healthCheckIntervalSeconds: 10,
    healthyThresholdCount: 2,
    unhealthyThresholdCount: 2,
    // Seconds, not the default five minutes, for a stopping task to leave.
    targetGroupAttributes: [{ key: 'deregistration_delay.timeout_seconds', value: '10' }],
  });
  const listener = new elbv2.CfnListener(scope, 'AlbListener', {
    loadBalancerArn: lb.ref,
    port: appPort,
    protocol: 'HTTP',
    defaultActions: [{ type: 'forward', targetGroupArn: targetGroup.ref }],
  });
  new route53.CfnRecordSet(scope, 'AlbName', {
    hostedZoneId: mesh.hostedZoneId,
    name: cdk.Fn.join('', [name, '.', mesh.meshDomain]),
    type: 'CNAME',
    ttl: '60',
    resourceRecords: [lb.attrDnsName],
  });
  return { targetGroup, listener, dnsName: lb.attrDnsName };
}
