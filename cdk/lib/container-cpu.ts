import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import { CLOUDWATCH_AGENT_CPU, DEFAULT_CONTAINER_CPU } from './mesh';

/** CPU units of a c7i.xlarge, the demo's host: the whole task must fit on one. */
const HOST_CPU = 4096;

/**
 * A template's ContainerCpu parameter: the CPU units the app container, and
 * its Envoy if it has one, each reserve. Returns MeshService's containerCpu.
 *
 * At the default the template names the default itself, so the task
 * definition is exactly what it was before the parameter existed. With a
 * sidecar the task is two of these and the metrics agent, so each may take
 * half of what the agent leaves of the host.
 */
export function containerCpuParameter(scope: Construct, withSidecar: boolean): number {
  const containerCpu = new cdk.CfnParameter(scope, 'ContainerCpu', {
    type: 'Number',
    default: DEFAULT_CONTAINER_CPU,
    minValue: 128,
    maxValue: withSidecar ? (HOST_CPU - CLOUDWATCH_AGENT_CPU) / 2 : HOST_CPU,
    description: withSidecar
      ? 'CPU units the app container and the Envoy sidecar each reserve'
      : 'CPU units the app container reserves',
  });
  const defaultCpu = new cdk.CfnCondition(scope, 'DefaultContainerCpu', {
    expression: cdk.Fn.conditionEquals(containerCpu.valueAsString, String(DEFAULT_CONTAINER_CPU)),
  });
  return cdk.Token.asNumber(
    cdk.Fn.conditionIf(defaultCpu.logicalId, DEFAULT_CONTAINER_CPU, containerCpu.valueAsNumber));
}
