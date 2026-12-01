import * as cdk from 'aws-cdk-lib';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as servicediscovery from 'aws-cdk-lib/aws-servicediscovery';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as ecr_assets from 'aws-cdk-lib/aws-ecr-assets';
import { Construct } from 'constructs';
import { ENVOY_LISTENER_PORT, ENVOY_ADMIN_PORT, CLOUDWATCH_STATSD_PORT, CLOUDWATCH_AGENT_IMAGE } from './constants';

export interface MeshEdgeProxyProps {
  /** The mesh's VPC, which the NLB is internal to. */
  readonly vpc: ec2.IVpc;
  /** The mesh's ECS cluster. */
  readonly cluster: ecs.ICluster;
  /** Name of the capacity provider the edge proxy's tasks are placed through. */
  readonly capacityProvider: string;
  /** The Cloud Map namespace the edge proxy's tasks register in. */
  readonly namespace: servicediscovery.INamespace;
  /** The security group every awsvpc task in the mesh shares. */
  readonly taskSecurityGroup: ec2.ISecurityGroup;
  /** Task execution role (image pull, log creation). */
  readonly executionRole: iam.IRole;
  /** Task role (xDS reads, SSM, CloudWatch). */
  readonly taskRole: iam.IRole;
  /** Bucket Envoy pulls its config from. */
  readonly xdsBucketName: string;
  /** The Envoy image, the same one the sidecars run. */
  readonly envoyImage: ecr_assets.DockerImageAsset;
  /** Where Envoy and the metrics agent write their logs. */
  readonly logGroup: logs.ILogGroup;
}

/**
 * Envoy edge proxy behind an NLB. Routes external traffic into the
 * mesh based on Host header, using the same xDS configuration as
 * sidecar proxies.
 *
 * Unlike MeshService, the edge proxy is a standalone Envoy instance with
 * no application container and no iptables interception. It acts as the
 * mesh ingress: external clients hit the NLB, which forwards to this
 * Envoy, which routes to the correct backend service based on the Host
 * header in the request.
 */
export class MeshEdgeProxy extends Construct {
  /** The internal NLB in front of the edge proxy's tasks. */
  public readonly nlb: elbv2.NetworkLoadBalancer;
  /** The edge proxy's ECS service. */
  public readonly ecsService: ecs.Ec2Service;
  /** The PrivateLink endpoint service on the NLB, for callers in other VPCs. */
  public readonly endpointService: ec2.VpcEndpointService;

  constructor(scope: Construct, id: string, props: MeshEdgeProxyProps) {
    super(scope, id);

    const mesh = props;
    const region = cdk.Stack.of(this).region;

    // Edge proxy task definition: Envoy only, no app container, no iptables.
    // Since there is no companion app whose traffic needs intercepting,
    // the edge proxy skips iptables setup entirely (SIDECAR='0').
    const taskDef = new ecs.Ec2TaskDefinition(this, 'TaskDef', {
      networkMode: ecs.NetworkMode.AWS_VPC,
      executionRole: mesh.executionRole,
      taskRole: mesh.taskRole,
    });

    const envoyLinuxParams = new ecs.LinuxParameters(this, 'EnvoyLinuxParams', {
      initProcessEnabled: true,
    });
    taskDef.addContainer('envoy', {
      image: ecs.ContainerImage.fromDockerImageAsset(mesh.envoyImage),
      essential: true,
      memoryLimitMiB: 512,
      cpu: 512,
      linuxParameters: envoyLinuxParams,
      environment: {
        S3_BUCKET: mesh.xdsBucketName,
        SERVICE_NAME: 'edge-proxy',
        // SIDECAR='0' tells the entrypoint script to skip iptables setup.
        // The edge proxy receives traffic directly on its listener port
        // (via the NLB) rather than via iptables interception.
        SIDECAR: '0',
        AWS_REGION: region,
      },
      portMappings: [
        { containerPort: ENVOY_LISTENER_PORT },
        { containerPort: ENVOY_ADMIN_PORT },
      ],
      healthCheck: {
        // Envoy's admin /ready answers LIVE once it is initialized.
        command: ['CMD-SHELL', `curl -s http://localhost:${ENVOY_ADMIN_PORT}/ready | grep -q LIVE || exit 1`],
        interval: cdk.Duration.seconds(30),
        timeout: cdk.Duration.seconds(5),
        retries: 3,
        startPeriod: cdk.Duration.seconds(60),
      },
      // Run as UID 101 (the default envoy user). Since the edge proxy
      // does not need iptables (no sidecar interception), it never needs
      // root privileges. The entrypoint skips iptables when SIDECAR='0',
      // so running as non-root from the start is safe.
      user: '101',
      logging: ecs.LogDrivers.awsLogs({ streamPrefix: 'envoy', logGroup: mesh.logGroup }),
    });

    // CloudWatch agent: receives DogStatsD metrics from Envoy over UDP.
    const cwAgentConfig = JSON.stringify({
      metrics: {
        namespace: '/ecs/envoy-mesh/StatsD',
        metrics_collected: {
          statsd: { service_address: `:${CLOUDWATCH_STATSD_PORT}`, metrics_aggregation_interval: 60 },
        },
      },
    });
    taskDef.addContainer('cw-agent', {
      image: ecs.ContainerImage.fromRegistry(CLOUDWATCH_AGENT_IMAGE),
      memoryLimitMiB: 128,
      cpu: 64,
      environment: { CW_CONFIG_CONTENT: cwAgentConfig },
      portMappings: [{ containerPort: CLOUDWATCH_STATSD_PORT, protocol: ecs.Protocol.UDP }],
      logging: ecs.LogDrivers.awsLogs({ streamPrefix: 'cw-agent', logGroup: mesh.logGroup }),
    });

    // AWS Cloud Map service for API-based discovery (HTTP namespace, no DNS)
    const cmService = new servicediscovery.Service(this, 'CloudMapService', {
      namespace: mesh.namespace,
      name: 'edge-proxy',
    });

    this.ecsService = new ecs.Ec2Service(this, 'Service', {
      cluster: mesh.cluster,
      serviceName: 'edge-proxy',
      taskDefinition: taskDef,
      // One task per AZ, so losing a task or a host leaves the other one
      // serving while ECS replaces it; ECS spreads a service's tasks across AZs.
      desiredCount: 2,
      capacityProviderStrategies: [{ capacityProvider: mesh.capacityProvider, weight: 1 }],
      enableExecuteCommand: true,
      minHealthyPercent: 100,
      maxHealthyPercent: 200,
      securityGroups: [mesh.taskSecurityGroup],
    });
    this.ecsService.associateCloudMapService({ service: cmService });

    // The way in for callers in the VPC but not in the mesh. Internal, so
    // nothing about the mesh is reachable from the internet, and the task
    // security group's intra-VPC rule already admits it.
    this.nlb = new elbv2.NetworkLoadBalancer(this, 'Nlb', {
      vpc: props.vpc,
      internetFacing: false,
      crossZoneEnabled: true,
      // AZ affinity: a client resolves the NLB to its node in the client's own
      // AZ, and cross-zone load balancing spreads its connections over the
      // edge proxy's tasks in every AZ. The control plane writes no endpoints
      // for edge-proxy itself, so each edge task's local cluster is empty and
      // Envoy does not apply zone-aware routing there: every edge task spreads
      // requests across a service's replicas in every zone.
      clientRoutingPolicy: elbv2.ClientRoutingPolicy.AVAILABILITY_ZONE_AFFINITY,
    });

    // The way in from other VPCs: a PrivateLink endpoint service on the same
    // NLB. Only this account may create endpoints to it, so connections are
    // accepted without a manual approval step.
    this.endpointService = new ec2.VpcEndpointService(this, 'EndpointService', {
      vpcEndpointServiceLoadBalancers: [this.nlb],
      acceptanceRequired: false,
      allowedPrincipals: [new iam.AccountRootPrincipal()],
    });
  }

  private readonly _listenerPorts = new Set<number>();
  private _targetGroup?: elbv2.NetworkTargetGroup;

  /** Lazily create a single shared target group for all NLB listeners. */
  private getTargetGroup(): elbv2.NetworkTargetGroup {
    if (!this._targetGroup) {
      this._targetGroup = new elbv2.NetworkTargetGroup(this, 'EnvoyTargetGroup', {
        vpc: this.nlb.vpc!,
        port: ENVOY_LISTENER_PORT,
        protocol: elbv2.Protocol.TCP,
        targets: [
          this.ecsService.loadBalancerTarget({
            containerName: 'envoy',
            containerPort: ENVOY_LISTENER_PORT,
          }),
        ],
        healthCheck: {
          protocol: elbv2.Protocol.HTTP,
          port: String(ENVOY_ADMIN_PORT),
          path: '/ready',
          interval: cdk.Duration.seconds(30),
          healthyThresholdCount: 2,
          unhealthyThresholdCount: 3,
        },
      });
    }
    return this._targetGroup;
  }

  /**
   * Add an NLB listener for the given port if one doesn't already exist.
   * All listeners forward to a shared target group on Envoy port 15000.
   */
  addListenerForPort(port: number) {
    if (this._listenerPorts.has(port)) return;
    this._listenerPorts.add(port);

    // nosec: This demo does not implement TLS termination on the NLB, but it can
    // be easily extended by adding an ACM certificate and switching to TLS protocol.
    const listener = this.nlb.addListener(`Listener${port}`, { port });
    listener.addTargetGroups(`Target${port}`, this.getTargetGroup());
  }
}
