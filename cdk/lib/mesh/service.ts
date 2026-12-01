/**
 * A service joins the mesh.
 *
 * Each task runs the app with an Envoy sidecar beside it. As a task starts, ECS
 * registers its IP in Cloud Map. The service's row in the registry tells the
 * transformer to route it: the transformer turns the registry and Cloud Map
 * into Envoy's config in the S3 bucket, and every sidecar pulls its share from
 * there.
 *
 * Both ways of creating a service use this construct: the CDK app directly, and
 * `POST /services` through a template synthesized from it.
 */
import * as cdk from 'aws-cdk-lib';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as servicediscovery from 'aws-cdk-lib/aws-servicediscovery';
import { Construct } from 'constructs';
import {
  CLOUDWATCH_AGENT_CONFIG,
  CLOUDWATCH_AGENT_CPU,
  CLOUDWATCH_AGENT_IMAGE,
  CLOUDWATCH_AGENT_MEMORY_MIB,
  CLOUDWATCH_STATSD_PORT,
  DEFAULT_APP_PORT,
  DEFAULT_CONTAINER_CPU,
  ENVOY_ADMIN_PORT,
  ENVOY_LISTENER_PORT,
} from './constants';
import { addAlbFrontDoor } from './alb-front-door';
import { addServiceDashboard } from './dashboard';
import { addNlbFrontDoor } from './nlb-front-door';
import { MeshRef } from './ref';
import { MeshRegistryEntry } from './registry-entry';

/**
 * What carries a service's traffic: 'envoy', a sidecar in every task, or 'nlb'
 * or 'alb', the app alone behind a load balancer of its own.
 */
export type ServiceProxy = 'envoy' | 'nlb' | 'alb';

export interface MeshServiceProps {
  /** Shared mesh infrastructure. */
  readonly mesh: MeshRef;
  /** The service's name: its DNS label and its key in the registry. */
  readonly serviceName: string;
  /** The application's container image. */
  readonly appImage: string;
  /** The application's container port. Default 8080. */
  readonly appPort?: number;
  /** How many tasks to run. Default 1. */
  readonly desiredCount?: number;
  /** Extra environment variables for the application. */
  readonly appEnvironment?: Record<string, string>;
  /** Whether other services can call this one. A load generator can't. Default true. */
  readonly routable?: boolean;
  /** The change this deploy makes, recorded on the service's registry row. */
  readonly revision?: string;
  /**
   * The task definition's family. ECS takes only a few new revisions of one
   * family at once, so a stack the API creates gets a family of its own: in
   * a single shared family, a room's creates at once fail with "Too many
   * concurrent attempts to create a new revision". Default: CDK's, from the
   * construct path.
   */
  readonly family?: string;
  /**
   * CPU units the app container and the Envoy sidecar each reserve, 1:1,
   * since Envoy works as hard as the app. Default 256.
   */
  readonly containerCpu?: number;
  /**
   * 'envoy', the default, gives every task an Envoy sidecar. 'nlb' and 'alb'
   * run the app alone behind a load balancer of its own, the conventional
   * setups, to compare against.
   */
  readonly proxy?: ServiceProxy;
  /**
   * Give ECS the Cloud Map service's ARN built from its id, not its Arn
   * attribute. CloudFormation resolves the attribute by reading the Cloud Map
   * service back, a read Cloud Map throttles to about one a second per
   * account, so in a burst of creates each ECS service waited minutes to
   * start. The id comes with the create. Default false: CloudFormation
   * compares template text, so the switch would update the ECS service of
   * every stack already deployed with the attribute.
   */
  readonly registryArnFromId?: boolean;
}

/**
 * A service in the mesh: its task, its Cloud Map service, its ECS service, and
 * its registry row.
 */
export class MeshService extends Construct {
  constructor(scope: Construct, id: string, props: MeshServiceProps) {
    super(scope, id);
    const { mesh, serviceName: name } = props;
    const appPort = props.appPort ?? DEFAULT_APP_PORT;
    const proxy = props.proxy ?? 'envoy';
    const withSidecar = proxy === 'envoy';

    const taskDef = addTaskDefinition(this, props, appPort, withSidecar);

    // ECS registers each task's IP here as it starts, and the transformer reads them.
    const cloudMap = new servicediscovery.CfnService(this, 'CloudMapService', {
      name,
      namespaceId: mesh.namespaceId,
    });
    // Without a sidecar the service needs a load balancer in front of it, and
    // which one is the whole point of the comparison.
    const frontDoor =
      proxy === 'nlb' ? addNlbFrontDoor(this, mesh, name, appPort) :
      proxy === 'alb' ? addAlbFrontDoor(this, mesh, name, appPort) : undefined;

    const service = new ecs.CfnService(this, 'Service', {
      cluster: mesh.clusterName,
      serviceName: cdk.Fn.join('-', ['service', name]),
      taskDefinition: taskDef.taskDefinitionArn,
      desiredCount: props.desiredCount ?? 1,
      enableExecuteCommand: true,
      capacityProviderStrategy: [{ capacityProvider: mesh.capacityProvider, weight: 1 }],
      deploymentConfiguration: {
        minimumHealthyPercent: 100,
        maximumPercent: 200,
        // A deployment whose tasks keep failing (an image that won't pull, an
        // app that won't start) is stopped and rolled back in minutes, so its
        // stack fails rather than waiting hours for tasks that never come up.
        deploymentCircuitBreaker: { enable: true, rollback: true },
      },
      networkConfiguration: {
        awsvpcConfiguration: {
          securityGroups: [mesh.taskSgId],
          subnets: cdk.Fn.split(',', mesh.privateSubnets),
        },
      },
      serviceRegistries: [{
        registryArn: props.registryArnFromId
          ? cdk.Stack.of(this).formatArn({
            service: 'servicediscovery', resource: 'service', resourceName: cloudMap.ref,
            arnFormat: cdk.ArnFormat.SLASH_RESOURCE_NAME,
          })
          : cloudMap.attrArn,
      }],
      ...(frontDoor && {
        loadBalancers: [{
          containerName: 'app',
          containerPort: appPort,
          targetGroupArn: frontDoor.targetGroup.ref,
        }],
        healthCheckGracePeriodSeconds: 30,
      }),
    });
    service.addDependency(cloudMap);
    // ECS rejects a target group that no listener uses yet.
    if (frontDoor) service.addDependency(frontDoor.listener);

    // The registry entry makes the row READY, which is what makes the
    // transformer route the service, so it goes in last, once there are tasks
    // for that config to name.
    if (props.routable ?? true) {
      const entry = new MeshRegistryEntry(this, 'RegistryEntry', {
        serviceToken: mesh.registryWriterArn,
        tableName: mesh.registryTable,
        serviceName: name,
        port: cdk.Tokenization.stringifyNumber(appPort),
        attributes: frontDoor && { proxy, address: frontDoor.dnsName },
        revision: props.revision,
      });
      entry.resource.addDependency(service);
      // The dashboard charts the calls a service receives, so a load
      // generator, which nothing calls, gets none.
      addServiceDashboard(this, name, withSidecar);
    }
  }
}

/** The log driver for one of the task's containers, by the container's name. */
type Logging = (container: string) => ecs.LogDriver;

/**
 * The task: the app, plus, with a sidecar, Envoy and the agent that ships its
 * metrics. awsvpc gives the task one network namespace, so the sidecar's
 * iptables rules also catch the app's traffic, with no change to the app.
 */
function addTaskDefinition(
  scope: Construct, props: MeshServiceProps, appPort: number, withSidecar: boolean,
) {
  const { mesh, serviceName: name } = props;
  const cpu = props.containerCpu ?? DEFAULT_CONTAINER_CPU;
  const logging = serviceLogs(scope, mesh, name);
  const taskDef = new ecs.Ec2TaskDefinition(scope, 'TaskDef', {
    family: props.family,
    networkMode: ecs.NetworkMode.AWS_VPC,
    executionRole: importRole(scope, 'ExecRole', mesh.executionRoleArn),
    taskRole: importRole(scope, 'TaskRole', mesh.taskRoleArn),
  });
  const app = addApp(scope, taskDef, props, appPort, cpu, logging);
  if (withSidecar) {
    const sidecar = addSidecar(scope, taskDef, mesh, name, cpu, logging);
    // The app starts only once Envoy is healthy, which is after the iptables
    // rules are in place, so no call of the app's can bypass the mesh.
    app.addContainerDependencies({
      container: sidecar,
      condition: ecs.ContainerDependencyCondition.HEALTHY,
    });
    addMetricsAgent(taskDef, logging);
  } else {
    // No Envoy counts this app's calls, so the sample app counts them itself.
    app.addEnvironment('SELF_MEASURE', '1');
  }
  return taskDef;
}

/** One of the mesh's shared roles, imported immutable: no service adds to its policies. */
function importRole(scope: Construct, id: string, arn: string): iam.IRole {
  return iam.Role.fromRoleArn(scope, id, arn, { mutable: false });
}

/**
 * One log group per service, with a stream prefix per container.
 *
 * The containers name the group rather than reference it, so the task
 * definition doesn't wait the ~10 s CloudFormation takes to call a new log
 * group complete. The group itself exists within a second of that, long
 * before ECS starts the first task.
 */
function serviceLogs(scope: Construct, mesh: MeshRef, name: string): Logging {
  const logGroupName = cdk.Fn.join('', ['/ecs/', mesh.meshDomain, '/', name]);
  new logs.LogGroup(scope, 'Logs', {
    logGroupName,
    retention: logs.RetentionDays.ONE_WEEK,
    removalPolicy: cdk.RemovalPolicy.DESTROY,
  });
  const logGroup = logs.LogGroup.fromLogGroupName(scope, 'LogsByName', logGroupName);
  return (container) => ecs.LogDrivers.awsLogs({ streamPrefix: container, logGroup });
}

function addApp(
  scope: Construct, taskDef: ecs.TaskDefinition, props: MeshServiceProps,
  appPort: number, cpu: number, logging: Logging,
) {
  // appPort is a number in the CDK app and a parameter in the template;
  // stringifyNumber handles both.
  const port = cdk.Tokenization.stringifyNumber(appPort);
  return taskDef.addContainer('app', {
    image: ecs.ContainerImage.fromRegistry(props.appImage),
    essential: true,
    memoryLimitMiB: 256,
    cpu,
    environment: {
      APP_PORT: port,
      SERVICE_NAME: props.serviceName,
      MESH_DOMAIN: props.mesh.meshDomain,
      ...props.appEnvironment,
    },
    portMappings: [{ containerPort: appPort }],
    linuxParameters: new ecs.LinuxParameters(scope, 'AppLinuxParams', {
      initProcessEnabled: true,
    }),
    // 5 s is the shortest interval ECS allows, and sets how fast a task goes
    // healthy; 6 retries let it ride out 30 s of unresponsiveness.
    healthCheck: {
      command: ['CMD-SHELL', `curl -fsS http://localhost:${port}/health || exit 1`],
      interval: cdk.Duration.seconds(5),
      timeout: cdk.Duration.seconds(3),
      retries: 6,
      startPeriod: cdk.Duration.seconds(60),
    },
    logging: logging('app'),
  });
}

function addSidecar(
  scope: Construct, taskDef: ecs.TaskDefinition, mesh: MeshRef, name: string,
  cpu: number, logging: Logging,
) {
  // nosec: NET_ADMIN and NET_RAW are what iptables needs, for this container
  // only. Envoy itself runs as UID 101.
  const linuxParameters = new ecs.LinuxParameters(scope, 'EnvoyLinuxParams', {
    initProcessEnabled: true,
  });
  linuxParameters.addCapabilities(ecs.Capability.NET_ADMIN, ecs.Capability.NET_RAW);

  return taskDef.addContainer('envoy', {
    image: ecs.ContainerImage.fromRegistry(mesh.envoyImageUri),
    essential: true,
    memoryLimitMiB: 256,
    cpu,
    linuxParameters,
    // The sidecar pulls its config from S3_BUCKET as SERVICE_NAME's proxy, from
    // a manifest of its own if the service declares what it calls.
    // SIDECAR=1 installs the iptables rules; the edge proxy runs the same image
    // without them.
    environment: {
      S3_BUCKET: mesh.xdsBucket,
      SERVICE_NAME: name,
      SIDECAR: '1',
      AWS_REGION: cdk.Aws.REGION,
    },
    portMappings: [
      { containerPort: ENVOY_LISTENER_PORT },
      { containerPort: ENVOY_ADMIN_PORT },
    ],
    // The app waits on this, so the interval sets how fast the task starts.
    // The long start period only keeps early failures from counting.
    healthCheck: {
      command: [
        'CMD-SHELL',
        `curl -fsS http://localhost:${ENVOY_ADMIN_PORT}/ready | grep -q LIVE || exit 1`,
      ],
      interval: cdk.Duration.seconds(5),
      timeout: cdk.Duration.seconds(3),
      retries: 6,
      startPeriod: cdk.Duration.seconds(120),
    },
    logging: logging('envoy'),
  });
}

/** Forwards Envoy's DogStatsD metrics to CloudWatch. Not essential: a slow pull
 * of this large image shouldn't decide whether the task is up. */
function addMetricsAgent(taskDef: ecs.TaskDefinition, logging: Logging) {
  taskDef.addContainer('cw-agent', {
    image: ecs.ContainerImage.fromRegistry(CLOUDWATCH_AGENT_IMAGE),
    memoryLimitMiB: CLOUDWATCH_AGENT_MEMORY_MIB,
    cpu: CLOUDWATCH_AGENT_CPU,
    environment: { CW_CONFIG_CONTENT: CLOUDWATCH_AGENT_CONFIG },
    portMappings: [{ containerPort: CLOUDWATCH_STATSD_PORT, protocol: ecs.Protocol.UDP }],
    essential: false,
    logging: logging('cw-agent'),
  });
}
