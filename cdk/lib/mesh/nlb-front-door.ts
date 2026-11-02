import * as cdk from 'aws-cdk-lib';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as route53 from 'aws-cdk-lib/aws-route53';
import { Construct } from 'constructs';
import { MeshRef } from './ref';

/**
 * The conventional setup, kept to compare the mesh against: a service with no
 * sidecar, behind an internal NLB of its own.
 *
 * A TCP listener on the app's port, the tasks as IP targets, and the service's
 * name as a CNAME to the NLB, which takes precedence over the mesh's wildcard
 * record. Cross-zone load balancing stays at the NLB default, off.
 */
export function addNlbFrontDoor(
  scope: Construct, mesh: MeshRef, name: string, appPort: number,
) {
  const lb = new elbv2.CfnLoadBalancer(scope, 'Nlb', {
    type: 'network',
    scheme: 'internal',
    subnets: cdk.Fn.split(',', mesh.privateSubnets),
  });
  const targetGroup = new elbv2.CfnTargetGroup(scope, 'NlbTargets', {
    vpcId: mesh.vpcId,
    protocol: 'TCP',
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
  const listener = new elbv2.CfnListener(scope, 'NlbListener', {
    loadBalancerArn: lb.ref,
    port: appPort,
    protocol: 'TCP',
    defaultActions: [{ type: 'forward', targetGroupArn: targetGroup.ref }],
  });
  new route53.CfnRecordSet(scope, 'NlbName', {
    hostedZoneId: mesh.hostedZoneId,
    name: cdk.Fn.join('', [name, '.', mesh.meshDomain]),
    type: 'CNAME',
    ttl: '60',
    resourceRecords: [lb.attrDnsName],
  });
  return { targetGroup, listener, dnsName: lb.attrDnsName };
}
