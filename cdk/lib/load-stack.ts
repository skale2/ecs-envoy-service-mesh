import * as cdk from 'aws-cdk-lib';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import { Construct } from 'constructs';
import { MeshService, meshRefFromSsm, DEFAULT_APP_PORT } from './mesh';
import { containerCpuParameter } from './container-cpu';

/**
 * The CloudFormation template behind `POST /load/{target}`.
 *
 * A load test is a mesh service like any other: Fortio load generators with
 * their own Envoy sidecars, so requests take the same path as real traffic.
 * `Tasks` generators each hold `TaskTps`, together the test's `Tps`, until
 * the stack is deleted. The service API decides the split (see _load_plan
 * in service-api/handler.py); this template just runs it.
 *
 * Synthesized at build time like the service template, so it carries no
 * assets: per-test values arrive as parameters, shared mesh values from SSM.
 */
export class LoadStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, { ...props, synthesizer: new cdk.BootstraplessSynthesizer() });

    const param = (name: string, props: cdk.CfnParameterProps) =>
      new cdk.CfnParameter(this, name, props).valueAsString;
    const number = (name: string, max: number, fallback = 0) =>
      param(name, { type: 'Number', default: fallback, minValue: 0, maxValue: max });

    const target = param('Target', { type: 'String', allowedPattern: '[a-z][a-z0-9-]{1,30}' });

    // The total, which no resource uses: it is kept on the stack so that
    // GET /load/{target} can report what was asked for.
    param('Tps', { type: 'Number', minValue: 1, maxValue: 1000000 });

    const service = new MeshService(this, 'Service', {
      mesh: meshRefFromSsm(this, 'demo'),
      serviceName: cdk.Fn.join('', [target, '-load']),
      desiredCount: new cdk.CfnParameter(this, 'Tasks', {
        type: 'Number', default: 1, minValue: 1, maxValue: 200,
      }).valueAsNumber,
      appImage: param('ImageUri', { type: 'String' }),
      routable: false,
      // mesh-load-<target>, the stack's own name: one family per load test.
      family: cdk.Fn.join('-', ['mesh-load', target]),
      // A generator works its Fortio and its Envoy in step with its TPS, so the
      // API sizes this from it (_generator_cpu in service-api/handler.py).
      containerCpu: containerCpuParameter(this, true),
      appEnvironment: {
        LOAD_TARGET: target,
        TARGET_PORT: number('TargetPort', 65535, DEFAULT_APP_PORT),
        TPS: param('TaskTps', { type: 'Number', minValue: 0.1, maxValue: 20000 }),
        DELAY_MS: number('DelayMs', 10000),
        RESPONSE_BYTES: number('ResponseBytes', 262144),
        REQUEST_BYTES: number('RequestBytes', 262144),
        // Restricted to URL-path characters: it is interpolated into a URL
        // inside the load generator's shell script.
        LOAD_PATH: param('Path', { type: 'String', default: '/', allowedPattern: '/[A-Za-z0-9/._-]*' }),
      },
    });

    // ViaEdge: a generator with no Envoy of its own. Nothing then intercepts
    // its requests, so <target>.demo.mesh resolves through the zone's wildcard
    // record to the edge proxy's NLB, and every request enters the mesh there,
    // with the Host header the edge routes on. TARGET_PORT is the edge's
    // listener. With ViaEdge false the task definition is exactly the one above.
    new cdk.CfnParameter(this, 'ViaEdge', {
      type: 'String',
      default: 'false',
      allowedValues: ['false', 'true'],
      description: 'true: the generator has no Envoy sidecar, so <Target>.demo.mesh resolves to the edge proxy\'s NLB '
        + 'and every request enters the mesh through the edge proxy',
    });
    const viaEdge = new cdk.CfnCondition(this, 'ViaEdgeCondition', {
      expression: cdk.Fn.conditionEquals(cdk.Fn.ref('ViaEdge'), 'true'),
    });
    viaEdge.overrideLogicalId('ViaEdge');
    const unlessViaEdge = (value: unknown) => cdk.Fn.conditionIf('ViaEdge', cdk.Aws.NO_VALUE, value);
    const taskDef = service.node.findAll().find((c): c is ecs.CfnTaskDefinition => c instanceof ecs.CfnTaskDefinition)!;
    const containers = taskDef.containerDefinitions;
    // The containers resolve to the L1's camelCase properties, which it maps to
    // CloudFormation's names after this runs; a value inside Fn::If is not
    // mapped, so the envoy container and the app's DependsOn go in already in
    // CloudFormation's form.
    const toCfn = (c: unknown) => (taskDef as any).renderProperties({ containerDefinitions: [c] }).ContainerDefinitions[0];
    taskDef.containerDefinitions = cdk.Lazy.uncachedAny({
      produce: (context: cdk.IResolveContext) =>
        (context.resolve(containers) as any[]).map(c => {
          if (c.name === 'envoy') {
            return unlessViaEdge(toCfn(c));
          }
          if (c.name === 'app') {
            return {
              ...c,
              dependsOn: unlessViaEdge(toCfn(c).DependsOn),
              environment: c.environment.map((e: any) => e.name === 'TARGET_PORT'
                ? { ...e, value: cdk.Fn.conditionIf('ViaEdge', '8080', e.value) } : e),
            };
          }
          return c;
        }),
    }) as unknown as ecs.CfnTaskDefinition.ContainerDefinitionProperty[];
  }
}
