import * as cdk from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as route53 from 'aws-cdk-lib/aws-route53';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as ssm from 'aws-cdk-lib/aws-ssm';
import * as autoscaling from 'aws-cdk-lib/aws-autoscaling';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as ecr_assets from 'aws-cdk-lib/aws-ecr-assets';
import { Construct } from 'constructs';

import { MeshControlPlane } from './control-plane';
import { MeshEdgeProxy } from './edge-proxy';
import { MeshRef, MESH_REF_FIELDS, meshRefParameterName } from './ref';
import { DEFAULT_APP_PORT, CLOUDWATCH_AGENT_IMAGE } from './constants';

/** The latency pool's hosts. */
export interface PerfCapacityOptions {
  /** A non-burstable instance type, so no CPU steal shows up in p99. */
  readonly instanceType: ec2.InstanceType;
  /** The most hosts the pool grows to. It starts with none. */
  readonly maxCapacity: number;
}

/** Where the hosts' SSM agent writes a command's whole output. */
export interface CommandOutputLocation {
  readonly bucket: s3.IBucket;
  /** The key prefix the output goes under. */
  readonly prefix: string;
}

export interface MeshProps {
  /** VPC to deploy the mesh into. Must have private subnets with egress. */
  readonly vpc: ec2.IVpc;
  /** Path to the envoy-sidecar Docker build context. */
  readonly envoySidecarDir: string;
  /** Prefix for globally-named resources and the mesh DNS domain ({prefix}.mesh). */
  readonly prefix: string;
  /** EC2 instance type for ECS capacity. */
  readonly instanceType?: ec2.InstanceType;
  /** Minimum number of EC2 instances in the ASG. */
  readonly minCapacity?: number;
  /** Maximum number of EC2 instances in the ASG. */
  readonly maxCapacity?: number;
  /**
   * How full managed scaling keeps the hosts, in percent of what the tasks
   * reserve. Below 100 keeps that share of hosts empty, so a new service
   * starts on a host that is already up instead of waiting minutes for one
   * to launch. Default 100.
   */
  readonly targetCapacityPercent?: number;
  /**
   * Ports the edge proxy accepts traffic on, an NLB listener each: every port
   * a service is exposed on. Declared rather than discovered from the
   * services, because an NLB listener belongs to the mesh and a service
   * created later through the API cannot add one to it. Default 8080.
   */
  readonly edgeProxyPorts?: number[];
  /**
   * A second, smaller pool of hosts for latency measurements: a non-burstable
   * instance type, empty until a service asks for it. A service's stack
   * selects it by setting its MeshcapacityProvider parameter to the SSM name
   * the mesh publishes for it, `/{prefix}-mesh/perfCapacityProvider`.
   */
  readonly perfCapacity?: PerfCapacityOptions;
  /**
   * Application images to pull onto each instance at boot.
   *
   * Warming the cache is what keeps image pull off the critical path of
   * creating a service. It matters more the more instances there are: ECS
   * spreads tasks, so with spare capacity standing by, every new task lands
   * on an instance that has never pulled anything.
   */
  readonly prePullImages?: string[];
}

/**
 * An Envoy service mesh on ECS/EC2.
 *
 * Creates everything a working mesh needs: ECS cluster, control plane, edge
 * proxy. Services are added with MeshService, passing `mesh.ref`. The mesh is
 * fully connected: a service declares nothing about who it calls, unless it
 * narrows its own config with dependsOn through the service API.
 *
 * Usage:
 * ```ts
 * const mesh = new Mesh(this, 'Mesh', { vpc, prefix: 'demo', envoySidecarDir: './envoy-sidecar' });
 * new MeshService(this, 'predict', { mesh: mesh.ref, serviceName: 'predict', appImage: image.imageUri });
 * new MeshService(this, 'features', { mesh: mesh.ref, serviceName: 'features', appImage: image.imageUri });
 * ```
 */
export class Mesh extends Construct {
  /** The edge proxy's internal NLB, the way into the mesh from outside it. */
  public readonly nlb: elbv2.NetworkLoadBalancer;
  /** xDS config bucket, for constructs that need the bucket object itself. */
  public readonly xdsBucket: s3.IBucket;
  /** The ECS cluster every mesh task runs in. */
  public readonly cluster: ecs.Cluster;
  /** The service registry. Both entrypoints write here; the transformer reads it. */
  public readonly registryTable: dynamodb.Table;
  /** What a MeshService needs from this mesh. Also what gets published in SSM. */
  public readonly ref: MeshRef;
  /** The fleet's capacity provider, which places tasks and grows the fleet when they don't fit. */
  public readonly capacityProvider: ecs.AsgCapacityProvider;
  /** The latency pool's capacity provider, when `perfCapacity` is set. */
  public readonly perfCapacityProvider?: ecs.AsgCapacityProvider;
  /** The registry writer, which a service declared in this stack must wait for. */
  public readonly registryWriter: Construct;
  /** Where the hosts' SSM agent writes a command's whole output, under `prefix`. */
  public readonly commandOutput: CommandOutputLocation;

  constructor(scope: Construct, id: string, props: MeshProps) {
    super(scope, id);

    const { vpc } = props;
    const meshDomain = `${props.prefix}.mesh`;
    const edgePorts = props.edgeProxyPorts ?? [DEFAULT_APP_PORT];

    addVpcEndpoints(vpc);

    // -------------------------------------------------------
    // ECS Cluster with EC2 capacity
    // -------------------------------------------------------
    const clusterSg = intraVpcSecurityGroup(this, 'ClusterSg', vpc, 'ECS cluster instances');

    // Every host boots the same way. The latency pool's hosts get their own
    // copy, because joining a capacity provider adds that group's own line.
    const userData = hostUserData();
    const perfUserData = props.perfCapacity && hostUserData();

    // Security controls (implementation priority):
    // 1. CRITICAL: IMDSv2 enforced (requireImdsv2: true) — prevents SSRF-based
    //    credential theft by requiring token-based metadata requests.
    //    Validate: `curl http://169.254.169.254/latest/meta-data/` without token fails.
    // 2. HIGH: Security groups restrict network access (see clusterSg above, taskSg below).
    //    Validate: verify only expected ports are reachable from outside the VPC.
    // 3. MEDIUM: Instance role scoped to ECS + SSM only — no broad admin access.
    const instanceRole = new iam.Role(this, 'InstanceRole', {
      assumedBy: new iam.ServicePrincipal('ec2.amazonaws.com'),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName('service-role/AmazonEC2ContainerServiceforEC2Role'),
        iam.ManagedPolicy.fromAwsManagedPolicyName('AmazonSSMManagedInstanceCore'),
      ],
    });
    const asg = addHostGroup(this, '', {
      vpc,
      instanceType: props.instanceType ?? new ec2.InstanceType('t3.medium'),
      minCapacity: props.minCapacity ?? 2,
      maxCapacity: props.maxCapacity ?? 4,
      securityGroup: clusterSg,
      role: instanceRole,
      userData,
    });

    this.cluster = new ecs.Cluster(this, 'Cluster', {
      vpc,
      clusterName: `${props.prefix}-envoy-mesh`,
    });
    // Services place tasks through this capacity provider, so a task that
    // doesn't fit makes ECS add instances, up to the group's maxCapacity.
    // Scale-in may only take a host with no tasks on it: without termination
    // protection the group picks hosts by zone balance and age, and managed
    // draining moves every task on the host it picked.
    // A host registers with ECS ~40 s after it launches, so after a minute it
    // counts towards the next scaling decision, rather than after the default five.
    this.capacityProvider = new ecs.AsgCapacityProvider(this, 'AsgCapacityProvider', {
      autoScalingGroup: asg,
      enableManagedTerminationProtection: true,
      targetCapacityPercent: props.targetCapacityPercent,
      instanceWarmupPeriod: 60,
    });
    this.cluster.addAsgCapacityProvider(this.capacityProvider);

    // Burstable hosts share physical cores with other tenants, and the
    // hypervisor's steal shows up as milliseconds of p99. The latency pool
    // runs on hosts with dedicated cores, starts empty, and grows only when a
    // service is placed on it. Its scale-in may only take an empty host:
    // without termination protection the group picks any host, and managed
    // draining moves that host's task.
    if (props.perfCapacity && perfUserData) {
      const perfAsg = addHostGroup(this, 'Perf', {
        vpc,
        instanceType: props.perfCapacity.instanceType,
        minCapacity: 0,
        maxCapacity: props.perfCapacity.maxCapacity,
        securityGroup: clusterSg,
        role: instanceRole,
        userData: perfUserData,
      });
      this.perfCapacityProvider = new ecs.AsgCapacityProvider(this, 'PerfAsgCapacityProvider', {
        autoScalingGroup: perfAsg,
        enableManagedTerminationProtection: true,
      });
      this.cluster.addAsgCapacityProvider(this.perfCapacityProvider);
    }

    // Task security group (shared by all awsvpc tasks)
    const taskSg = intraVpcSecurityGroup(this, 'TaskSg', vpc, 'ECS tasks (awsvpc mode)');

    // Shared execution role
    const executionRole = new iam.Role(this, 'TaskExecutionRole', {
      assumedBy: new iam.ServicePrincipal('ecs-tasks.amazonaws.com'),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName('service-role/AmazonECSTaskExecutionRolePolicy'),
      ],
    });

    // -------------------------------------------------------
    // Control Plane (AWS Cloud Map, Amazon Route 53, Amazon S3, AWS Lambda transformer)
    // -------------------------------------------------------
    const controlPlane = new MeshControlPlane(this, 'ControlPlane', {
      vpc,
      meshDomain,
      prefix: props.prefix,
      clusterArn: this.cluster.clusterArn,
      edgePorts,
    });
    this.registryTable = controlPlane.registryTable;
    this.registryWriter = controlPlane.registryWriter;
    this.xdsBucket = controlPlane.xdsBucket;

    this.commandOutput = addCommandOutputBucket(this, controlPlane.accessLogBucket, instanceRole);

    const envoySidecarImage = new ecr_assets.DockerImageAsset(this, 'EnvoySidecarImage', {
      directory: props.envoySidecarDir,
    });

    // The images every task needs, pulled at the end of each host's boot,
    // after the lines that joined it to the cluster.
    const prePull = prePullCommands(cdk.Stack.of(this), [
      envoySidecarImage.imageUri,
      CLOUDWATCH_AGENT_IMAGE,
      ...(props.prePullImages ?? []),
    ]);
    for (const data of [userData, perfUserData]) {
      data?.addCommands(...prePull);
    }

    // -------------------------------------------------------
    // Edge Proxy (NLB + standalone Envoy)
    // -------------------------------------------------------
    const edgeLogGroup = new logs.LogGroup(this, 'EdgeProxyLogs', {
      logGroupName: `/ecs/${meshDomain}/edge-proxy`,
      retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const edgeProxy = new MeshEdgeProxy(this, 'EdgeProxy', {
      vpc,
      cluster: this.cluster,
      capacityProvider: this.capacityProvider.capacityProviderName,
      namespace: controlPlane.namespace,
      taskSecurityGroup: taskSg,
      executionRole,
      taskRole: controlPlane.envoyTaskRole,
      xdsBucketName: controlPlane.xdsBucket.bucketName,
      envoyImage: envoySidecarImage,
      logGroup: edgeLogGroup,
      ports: edgePorts,
    });
    this.nlb = edgeProxy.nlb;

    // -------------------------------------------------------
    // Outputs
    // -------------------------------------------------------
    new cdk.CfnOutput(this, 'NlbDnsName', {
      value: this.nlb.loadBalancerDnsName,
      description: 'Edge proxy NLB DNS name',
    });
    new cdk.CfnOutput(this, 'XdsBucketName', {
      value: controlPlane.xdsBucket.bucketName,
      description: 'S3 bucket for xDS configurations',
    });
    new cdk.CfnOutput(this, 'CloudMapNamespaceId', {
      value: controlPlane.namespace.namespaceId,
      description: 'AWS Cloud Map namespace ID',
    });
    new cdk.CfnOutput(this, 'EndpointServiceName', {
      value: edgeProxy.endpointService.vpcEndpointServiceName,
      description: 'Edge proxy PrivateLink endpoint service name, for interface endpoints in other VPCs',
    });

    // One wildcard record for the whole mesh, so creating a service never
    // waits on a Route 53 change. A name with no service behind it falls
    // through to the edge proxy's passthrough route, which has no original
    // destination to send it to, so it gets a 503 "no healthy upstream".
    // A CNAME, not an alias: dig and nslookup in a container then show the
    // name the answer comes from, the edge proxy's NLB.
    new route53.CnameRecord(this, 'WildcardDnsRecord', {
      zone: controlPlane.hostedZone,
      recordName: '*',
      domainName: this.nlb.loadBalancerDnsName,
      ttl: cdk.Duration.seconds(60),
    });

    // -------------------------------------------------------
    // What a service needs from the mesh, published in SSM for the services
    // the API creates in stacks of their own.
    // -------------------------------------------------------
    this.ref = {
      clusterName: this.cluster.clusterName,
      capacityProvider: this.capacityProvider.capacityProviderName,
      vpcId: vpc.vpcId,
      taskSgId: taskSg.securityGroupId,
      privateSubnets: vpc.selectSubnets({ subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS })
        .subnetIds.join(','),
      executionRoleArn: executionRole.roleArn,
      taskRoleArn: controlPlane.envoyTaskRole.roleArn,
      xdsBucket: controlPlane.xdsBucket.bucketName,
      hostedZoneId: controlPlane.hostedZone.hostedZoneId,
      meshDomain,
      nlbDns: this.nlb.loadBalancerDnsName,
      nlbHostedZoneId: this.nlb.loadBalancerCanonicalHostedZoneId,
      namespaceId: controlPlane.namespace.namespaceId,
      envoyImageUri: envoySidecarImage.imageUri,
      registryTable: controlPlane.registryTable.tableName,
      registryWriterArn: controlPlane.registryWriterArn,
    };
    publishInSsm(this, props.prefix, this.ref, {
      endpointServiceName: edgeProxy.endpointService.vpcEndpointServiceName,
      perfCapacityProvider: this.perfCapacityProvider?.capacityProviderName,
    });
  }
}

/**
 * The VPC endpoints the mesh's private subnets need. SSM's are required for
 * ECS Exec.
 */
function addVpcEndpoints(vpc: ec2.IVpc): void {
  vpc.addInterfaceEndpoint('SsmEndpoint', {
    service: ec2.InterfaceVpcEndpointAwsService.SSM,
  });
  vpc.addInterfaceEndpoint('SsmMessagesEndpoint', {
    service: ec2.InterfaceVpcEndpointAwsService.SSM_MESSAGES,
  });
  // Every proxy polls S3 for config every 5 seconds, so S3 traffic grows
  // with the mesh while the NAT gateway it would otherwise cross does not.
  // A gateway endpoint routes it inside the VPC instead, and costs nothing.
  vpc.addGatewayEndpoint('S3Endpoint', {
    service: ec2.GatewayVpcEndpointAwsService.S3,
  });
}

/** A security group that admits all traffic from inside the VPC. */
function intraVpcSecurityGroup(scope: Construct, id: string, vpc: ec2.IVpc, description: string): ec2.SecurityGroup {
  const securityGroup = new ec2.SecurityGroup(scope, id, { vpc, description, allowAllOutbound: true });
  // nosec: Allow-all intra-VPC for demo debuggability (e.g., direct task IP access
  // from bastion). For production, restrict to specific ports: 8080 (app), 15000
  // (Envoy), 9901 (admin/health checks), 8126/UDP (StatsD).
  securityGroup.addIngressRule(
    ec2.Peer.ipv4(vpc.vpcCidrBlock),
    ec2.Port.allTraffic(),
    'Allow all intra-VPC traffic',
  );
  return securityGroup;
}

/**
 * A host's boot script, as far as joining the cluster, which adds the lines
 * that join it.
 */
function hostUserData(): ec2.UserData {
  const userData = ec2.UserData.forLinux();
  userData.addCommands(
    'echo ECS_ENABLE_TASK_ENI_TRUNKING=true >> /etc/ecs/ecs.config',
    // A task starts from the image the host already has, which the boot
    // pre-pull (prePullCommands) fetches, instead of asking the registry first
    // (about 10 s per task). The mesh's own images are tagged by content hash,
    // so a cached copy is never stale. A mutable tag is not re-pulled where a
    // host has it cached: the CloudWatch agent's :latest stays at the copy a
    // host pulled when it booted, and a user's own image needs an immutable
    // tag or a digest.
    'echo ECS_IMAGE_PULL_BEHAVIOR=prefer-cached >> /etc/ecs/ecs.config',
    // Envoy holds an inotify instance per file it watches, one per service's
    // endpoints, and every sidecar runs as UID 101. Linux's default of 128 per
    // user runs out with a few sidecars on a host, and Envoy aborts.
    'echo fs.inotify.max_user_instances=8192 > /etc/sysctl.d/90-envoy.conf',
    'sysctl -p /etc/sysctl.d/90-envoy.conf',
  );
  return userData;
}

/**
 * Pulls the images while the host boots, not while someone waits for a
 * service. A failed pull only costs latency later.
 */
function prePullCommands(stack: cdk.Stack, images: string[]): string[] {
  const registry = `${stack.account}.dkr.ecr.${stack.region}.amazonaws.com`;
  return [
    'for i in $(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 2; done',
    `aws ecr get-login-password --region ${stack.region} | docker login --username AWS --password-stdin ${registry} || true`,
    ...images.map((image) => `docker pull ${image} || true`),
  ];
}

/** What one pool of hosts is made of. */
interface HostGroupProps {
  readonly vpc: ec2.IVpc;
  readonly instanceType: ec2.InstanceType;
  readonly minCapacity: number;
  readonly maxCapacity: number;
  readonly securityGroup: ec2.ISecurityGroup;
  readonly role: iam.IRole;
  /** The pool's own boot script: joining a capacity provider adds the group's own line. */
  readonly userData: ec2.UserData;
}

/**
 * A pool of hosts: `<idPrefix>LaunchTemplate` and the Auto Scaling group that
 * launches it, `<idPrefix>AsgCapacity`. New hosts start protected from
 * scale-in, which a capacity provider's managed termination protection needs.
 */
function addHostGroup(scope: Construct, idPrefix: string, props: HostGroupProps): autoscaling.AutoScalingGroup {
  const launchTemplate = new ec2.LaunchTemplate(scope, `${idPrefix}LaunchTemplate`, {
    instanceType: props.instanceType,
    // Cached in cdk.context.json, like the bastion's: the fleet's AMI changes
    // only when the cache is refreshed, not whenever AWS publishes a new one.
    machineImage: ecs.EcsOptimizedImage.amazonLinux2023(ecs.AmiHardwareType.STANDARD, { cachedInContext: true }),
    securityGroup: props.securityGroup,
    requireImdsv2: true,
    userData: props.userData,
    role: props.role,
  });
  return new autoscaling.AutoScalingGroup(scope, `${idPrefix}AsgCapacity`, {
    vpc: props.vpc,
    launchTemplate,
    minCapacity: props.minCapacity,
    maxCapacity: props.maxCapacity,
    newInstancesProtectedFromScaleIn: true,
    vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
  });
}

/**
 * The bucket the hosts' SSM agent also writes a command's whole output to:
 * SSM itself returns only its first 24,000 characters. Private, and kept for
 * a day.
 */
function addCommandOutputBucket(scope: Construct, accessLogBucket: s3.IBucket, hostRole: iam.IRole): CommandOutputLocation {
  const bucket = new s3.Bucket(scope, 'CommandOutputBucket', {
    encryption: s3.BucketEncryption.S3_MANAGED,
    blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
    objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
    enforceSSL: true,
    serverAccessLogsBucket: accessLogBucket,
    serverAccessLogsPrefix: 'command-output-access/',
    lifecycleRules: [{ expiration: cdk.Duration.days(1), abortIncompleteMultipartUploadAfter: cdk.Duration.days(1) }],
    removalPolicy: cdk.RemovalPolicy.DESTROY,
    autoDeleteObjects: true,
  });
  const prefix = 'commands';
  // The agent uploads with the bucket-owner-full-control ACL, which needs
  // PutObjectAcl as well; with ACLs disabled, S3 accepts no other ACL.
  hostRole.addToPrincipalPolicy(new iam.PolicyStatement({
    actions: ['s3:PutObject', 's3:PutObjectAcl'],
    resources: [bucket.arnForObjects(`${prefix}/*`)],
  }));
  return { bucket, prefix };
}

/** Names the mesh publishes in SSM next to its MeshRef, but not in it. */
interface ExtraSsmNames {
  /**
   * The edge's PrivateLink endpoint service, which callers in other VPCs
   * read. A service does not need it, and every MeshRef field is a parameter
   * of the per-service templates.
   */
  readonly endpointServiceName: string;
  /**
   * The latency pool's capacity provider, if there is one: a service stack
   * points its MeshcapacityProvider parameter at this name to run there.
   */
  readonly perfCapacityProvider?: string;
}

/** Publishes each MeshRef field, and the extra names, as `/{prefix}-mesh/{name}`. */
function publishInSsm(scope: Construct, prefix: string, ref: MeshRef, extra: ExtraSsmNames): void {
  for (const field of MESH_REF_FIELDS) {
    new ssm.StringParameter(scope, `Param${field}`, {
      parameterName: meshRefParameterName(prefix, field),
      stringValue: ref[field],
    });
  }
  new ssm.StringParameter(scope, 'ParamendpointServiceName', {
    parameterName: meshRefParameterName(prefix, 'endpointServiceName'),
    stringValue: extra.endpointServiceName,
  });
  if (extra.perfCapacityProvider) {
    new ssm.StringParameter(scope, 'ParamperfCapacityProvider', {
      parameterName: meshRefParameterName(prefix, 'perfCapacityProvider'),
      stringValue: extra.perfCapacityProvider,
    });
  }
}
