import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import { DEFAULT_CONTAINER_CPU } from './mesh/constants';

/**
 * A template's ContainerCpu parameter: the CPU units the app container, and
 * its Envoy if it has one, each reserve. Returns MeshService's containerCpu.
 *
 * At the default the template names the default itself, so the task
 * definition is exactly what it was before the parameter existed. The whole
 * task must fit on one host, and a c7i.xlarge has 4096: with a sidecar that is
 * two of these and the metrics agent's 64.
 */
export function containerCpuParameter(scope: Construct, withSidecar: boolean): number {
  const containerCpu = new cdk.CfnParameter(scope, 'ContainerCpu', {
    type: 'Number', default: DEFAULT_CONTAINER_CPU, minValue: 128, maxValue: withSidecar ? 2016 : 4096,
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
