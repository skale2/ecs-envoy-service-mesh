import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import { MeshService, ServiceProxy, meshRefFromSsm, DEFAULT_APP_PORT } from './mesh';
import { containerCpuParameter } from './container-cpu';

export interface ServiceStackProps extends cdk.StackProps {
  /** Envoy sidecar (the default), or an NLB or ALB in front; see MeshServiceProps. */
  readonly proxy?: ServiceProxy;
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
    // Changed in place by PATCH /services/{name}. 200 tasks is about an eighth
    // of the demo fleet's ceiling (230 c7i.xlarge hosts x 7 default-size tasks),
    // so one service can't take it all.
    const desiredCount = new cdk.CfnParameter(this, 'DesiredCount', {
      type: 'Number', default: 1, minValue: 0, maxValue: 200,
    });

    // A new value from the API with every create and update, so the stack's
    // registry entry runs, and reports READY, at the end of each.
    const revision = new cdk.CfnParameter(this, 'Revision', {
      type: 'String', default: 'none', description: 'The change this deploy makes',
    });

    new MeshService(this, 'Service', {
      mesh,
      serviceName: serviceName.valueAsString,
      appImage: imageUri.valueAsString,
      appPort: appPort.valueAsNumber,
      desiredCount: desiredCount.valueAsNumber,
      proxy: props?.proxy,
      revision: revision.valueAsString,
      // mesh-svc-<name>, the stack's own name: one family per service.
      family: cdk.Fn.join('-', ['mesh-svc', serviceName.valueAsString]),
      // More only for a busy service.
      containerCpu: containerCpuParameter(this, (props?.proxy ?? 'envoy') === 'envoy'),
      // A room creates these many at once.
      registryArnFromId: true,
    });

    new cdk.CfnOutput(this, 'ServiceHostname', {
      value: cdk.Fn.join('', [serviceName.valueAsString, '.', mesh.meshDomain]),
    });
  }
}
