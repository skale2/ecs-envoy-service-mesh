import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import { MeshService, meshRefFromSsm, DEFAULT_APP_PORT } from './mesh';
import { DEFAULT_CONTAINER_CPU } from './mesh/constants';

export interface ServiceStackProps extends cdk.StackProps {
  /** Envoy sidecar (the default), or an NLB or ALB in front; see MeshServiceProps. */
  proxy?: 'envoy' | 'nlb' | 'alb';
}

/**
 * The per-service CloudFormation template behind `POST /services`, in three
 * variants: Envoy-sidecar services, and NLB- and ALB-fronted ones to compare
 * against.
 *
 * Synthesized once at build time (`npm run synth:templates`); the
 * resulting service-template.json is what the service API's Lambda hands to
 * CreateStack. It therefore carries no CDK assets and needs no bootstrap:
 * per-service values arrive as stack parameters, and shared mesh
 * infrastructure is read from SSM Parameter Store.
 *
 * The resources themselves come from the same `MeshService` construct the
 * CDK app uses, so the two entrypoints cannot drift apart.
 */
export class ServiceStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: ServiceStackProps) {
    super(scope, id, {
      ...props,
      synthesizer: new cdk.BootstraplessSynthesizer(),
    });

    const prefix = 'demo';
    const mesh = meshRefFromSsm(this, prefix);

    const serviceName = new cdk.CfnParameter(this, 'ServiceName', {
      type: 'String',
      // Enforced by CloudFormation, which is also what makes the name safe to
      // interpolate into the registry row's JSON payload.
      allowedPattern: '[a-z][a-z0-9-]{1,30}',
      description: 'Logical mesh service name (DNS label)',
    });
    const imageUri = new cdk.CfnParameter(this, 'ImageUri', {
      type: 'String',
      description: 'Container image URI for the application',
    });
    const appPort = new cdk.CfnParameter(this, 'AppPort', {
      type: 'Number', default: DEFAULT_APP_PORT, minValue: 1, maxValue: 65535,
    });
    // Changed in place by PATCH /services/{name}. 200 tasks is a third of the
    // fleet's ceiling (200 instances x 3 tasks), so one service can't take it all.
    const desiredCount = new cdk.CfnParameter(this, 'DesiredCount', {
      type: 'Number', default: 1, minValue: 0, maxValue: 200,
    });

    // A new value from the API with every create and update, so the stack's
    // registry entry runs, and reports READY, at the end of each.
    const revision = new cdk.CfnParameter(this, 'Revision', {
      type: 'String', default: 'none', description: 'The change this deploy makes',
    });

    // CPU units for the app, and for Envoy if it has one, each: more only for
    // a busy service. At the default the template names the default itself,
    // so the task definition is exactly what it was before the parameter
    // existed. The whole task must fit on one host, and a t3.xlarge has 4096:
    // with a sidecar that is two of these and the metrics agent's 64.
    const withSidecar = (props?.proxy ?? 'envoy') === 'envoy';
    const containerCpu = new cdk.CfnParameter(this, 'ContainerCpu', {
      type: 'Number', default: DEFAULT_CONTAINER_CPU, minValue: 128, maxValue: withSidecar ? 2016 : 4096,
      description: withSidecar
        ? 'CPU units the app container and the Envoy sidecar each reserve'
        : 'CPU units the app container reserves',
    });
    const defaultCpu = new cdk.CfnCondition(this, 'DefaultContainerCpu', {
      expression: cdk.Fn.conditionEquals(containerCpu.valueAsString, String(DEFAULT_CONTAINER_CPU)),
    });

    new MeshService(this, 'Service', {
      mesh,
      serviceName: serviceName.valueAsString,
      appImage: imageUri.valueAsString,
      appPort: appPort.valueAsNumber,
      desiredCount: desiredCount.valueAsNumber,
      proxy: props?.proxy,
      revision: revision.valueAsString,
      containerCpu: cdk.Token.asNumber(
        cdk.Fn.conditionIf(defaultCpu.logicalId, DEFAULT_CONTAINER_CPU, containerCpu.valueAsNumber)),
    });

    new cdk.CfnOutput(this, 'ServiceHostname', {
      value: cdk.Fn.join('', [serviceName.valueAsString, '.', mesh.meshDomain]),
    });
  }
}
