import * as cdk from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as lambda_sources from 'aws-cdk-lib/aws-lambda-event-sources';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as events from 'aws-cdk-lib/aws-events';
import * as events_targets from 'aws-cdk-lib/aws-events-targets';
import * as servicediscovery from 'aws-cdk-lib/aws-servicediscovery';
import * as route53 from 'aws-cdk-lib/aws-route53';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as path from 'path';
import { Construct } from 'constructs';

export interface MeshControlPlaneProps {
  /** The mesh's VPC, which the hosted zone serves. */
  readonly vpc: ec2.IVpc;
  /** Mesh DNS domain, e.g. "demo.mesh". */
  readonly meshDomain: string;
  /** Prefix for named resources, e.g. "demo". */
  readonly prefix: string;
  /** ECS cluster whose task state changes drive config regeneration. */
  readonly clusterArn: string;
  /**
   * The ports the edge proxy's load balancer listens on. A call a service
   * didn't declare (dependsOn) reaches the edge only on these, so the
   * transformer puts a service on any other port in every scoped service's config.
   */
  readonly edgePorts: number[];
}

/**
 * The mesh control plane: an AWS Cloud Map namespace that ECS registers tasks
 * in, the service registry, the Amazon Route 53 zone for service names, the
 * Amazon S3 bucket Envoy's config lives in, and the AWS Lambda function that
 * writes it.
 */
export class MeshControlPlane extends Construct {
  /** The Cloud Map namespace ECS registers every task's IP in. */
  public readonly namespace: servicediscovery.HttpNamespace;
  /** The private zone service names resolve in. */
  public readonly hostedZone: route53.PrivateHostedZone;
  /** The bucket Envoy's config is written to and read from. */
  public readonly xdsBucket: s3.Bucket;
  /** Where the mesh's buckets write their S3 server access logs. */
  public readonly accessLogBucket: s3.Bucket;
  /** The task role of every Envoy, sidecar or edge. */
  public readonly envoyTaskRole: iam.Role;
  /** The service registry: the services the mesh should have. */
  public readonly registryTable: dynamodb.Table;
  /** Custom-resource ServiceToken both entrypoints use to register a service. */
  public readonly registryWriterArn: string;
  /** The provider behind it, for a registry entry in the mesh stack to wait on. */
  public readonly registryWriter: Construct;

  constructor(scope: Construct, id: string, props: MeshControlPlaneProps) {
    super(scope, id);

    // API-only (HTTP), so it creates no DNS records to compete with the zone
    // below: Cloud Map only holds task IPs for the transformer to read.
    this.namespace = new servicediscovery.HttpNamespace(this, 'Namespace', {
      name: props.meshDomain,
    });

    // Service names resolve here from anywhere in the VPC, through one
    // wildcard record pointing at the edge proxy's NLB (see Mesh).
    this.hostedZone = new route53.PrivateHostedZone(this, 'HostedZone', {
      zoneName: props.meshDomain,
      vpc: props.vpc,
    });

    this.accessLogBucket = new s3.Bucket(this, 'XdsAccessLogBucket', {
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });

    // Envoy's config. Proxies poll it with conditional GETs, so an unchanged
    // file costs a 304 and no download (see envoy-sidecar/refresh.py).
    this.xdsBucket = new s3.Bucket(this, 'XdsBucket', {
      versioned: true,
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      serverAccessLogsBucket: this.accessLogBucket,
      serverAccessLogsPrefix: 'xds-bucket-access/',
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });

    // The services the mesh should have: name, port, and how callers reach
    // them. On demand, so a room full of people can create services at once.
    this.registryTable = new dynamodb.Table(this, 'ServiceRegistry', {
      tableName: `${props.prefix}-mesh-service-registry`,
      partitionKey: { name: 'name', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      // A write wakes the transformer straight away, through the stream.
      stream: dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
    });

    // A service's stack makes its registry row READY through a registry entry,
    // a custom resource of the stack's own. This AwsCustomResource exists
    // to create the custom-resource provider every stack writes rows through;
    // per-service stacks have no assets of their own, so they use it by ARN.
    // Its own call, a DescribeTable, does nothing.
    const registryProvider = new cr.AwsCustomResource(this, 'RegistryProvider', {
      onUpdate: {
        service: 'DynamoDB',
        action: 'describeTable',
        parameters: { TableName: this.registryTable.tableName },
        physicalResourceId: cr.PhysicalResourceId.of('mesh-registry-provider'),
      },
      policy: cr.AwsCustomResourcePolicy.fromStatements([
        new iam.PolicyStatement({
          // PutItem for stacks on an older template, whose entry puts its row.
          actions: ['dynamodb:DescribeTable', 'dynamodb:PutItem', 'dynamodb:UpdateItem', 'dynamodb:DeleteItem'],
          resources: [this.registryTable.tableArn],
        }),
      ]),
      installLatestAwsSdk: false,
    });

    this.registryWriter = registryProvider;
    const provider = registryProvider.node.findChild('Provider') as lambda.SingletonFunction;
    this.registryWriterArn = provider.functionArn;
    // Per-service stacks are separate stacks, so CloudFormation reaches this
    // function from outside the one that defines it.
    provider.addPermission('AllowCloudFormationInvoke', {
      principal: new iam.ServicePrincipal('cloudformation.amazonaws.com'),
      sourceAccount: cdk.Stack.of(this).account,
    });

    // Envoy sidecar/edge-proxy task role — least-privilege permissions:
    //
    // 1. CRITICAL: S3 read-only on xDS bucket (grantRead below). Sidecars pull
    //    xDS configs at startup and via the refresh loop. Read-only prevents
    //    unauthorized config modification. Validate: S3 write from task should fail.
    // 2. HIGH: SSM (AmazonSSMManagedInstanceCore). Required for ECS Exec debugging
    //    via `aws ecs execute-command`. Enables secure shell access without SSH or
    //    inbound ports. Validate: SSM session works without open inbound ports.
    // 3. MEDIUM: CloudWatch (CloudWatchAgentServerPolicy). Enables the CW agent
    //    sidecar to publish Envoy StatsD metrics. Validate: metrics appear in
    //    /ecs/envoy-mesh/StatsD namespace.
    this.envoyTaskRole = new iam.Role(this, 'EnvoyTaskRole', {
      assumedBy: new iam.ServicePrincipal('ecs-tasks.amazonaws.com'),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName('AmazonSSMManagedInstanceCore'),
        iam.ManagedPolicy.fromAwsManagedPolicyName('CloudWatchAgentServerPolicy'),
      ],
    });
    this.xdsBucket.grantRead(this.envoyTaskRole);

    addTransformer(this, {
      xdsBucket: this.xdsBucket,
      namespace: this.namespace,
      registryTable: this.registryTable,
      meshDomain: props.meshDomain,
      clusterArn: props.clusterArn,
      edgePorts: props.edgePorts,
    });

    new cdk.CfnOutput(this, 'ServiceRegistryTable', {
      value: this.registryTable.tableName,
      description: 'DynamoDB table holding the mesh service registry',
    });
  }
}

/** What the transformer reads and writes, and what it is told. */
interface TransformerProps {
  readonly xdsBucket: s3.IBucket;
  readonly namespace: servicediscovery.INamespace;
  readonly registryTable: dynamodb.ITable;
  readonly meshDomain: string;
  readonly clusterArn: string;
  readonly edgePorts: number[];
}

/**
 * The control plane: one Lambda that reads the registry and AWS Cloud Map
 * and writes Envoy's config to S3, as a manifest and per-service shards
 * (and the whole mesh as four files). No xDS server, no stream, and
 * nothing running between invocations.
 */
function addTransformer(scope: Construct, props: TransformerProps): void {
  const projectRoot = path.join(__dirname, '..', '..', '..');
  const transformerFn = new lambda.Function(scope, 'TransformerFn', {
    runtime: lambda.Runtime.PYTHON_3_11,
    handler: 'transformer.handler',
    code: lambda.Code.fromAsset(path.join(projectRoot, 'xds-transformer'), {
      // Local test runs' bytecode would change the asset with no change to the code.
      exclude: ['__pycache__', '*.pyc'],
      bundling: {
        image: lambda.Runtime.PYTHON_3_11.bundlingImage,
        command: [
          'bash', '-c',
          'pip install -r requirements.txt -t /asset-output && cp -au . /asset-output',
        ],
      },
    }),
    timeout: cdk.Duration.minutes(2),
    // Memory buys vCPUs, which the Cloud Map fan-out and the YAML need; it's
    // cheap because only one invocation ever runs, for a few seconds.
    memorySize: 4096,
    // Every invocation re-derives everything, so one at a time is enough, and
    // a burst of task events collapses into a couple of passes.
    reservedConcurrentExecutions: 1,
    environment: {
      S3_BUCKET: props.xdsBucket.bucketName,
      CLOUDMAP_NAMESPACE_ID: props.namespace.namespaceId,
      MESH_DOMAIN: props.meshDomain,
      REGISTRY_TABLE: props.registryTable.tableName,
      CLUSTER_ARN: props.clusterArn,
      EDGE_PORTS: props.edgePorts.join(','),
    },
  });

  props.xdsBucket.grantReadWrite(transformerFn);
  props.registryTable.grantReadData(transformerFn);
  // ListServices and DiscoverInstances do not support resource-level IAM
  // scoping, so they take 'resources: ["*"]'. The Lambda itself filters by
  // namespace.
  transformerFn.addToRolePolicy(new iam.PolicyStatement({
    actions: ['servicediscovery:ListServices', 'servicediscovery:GetNamespace', 'servicediscovery:DiscoverInstances'],
    resources: ['*'],
  }));
  // To leave out the tasks ECS is stopping, and to count every service's
  // tasks for the status snapshot the service API reads. Only this cluster's.
  transformerFn.addToRolePolicy(new iam.PolicyStatement({
    actions: ['ecs:DescribeTasks', 'ecs:ListServices', 'ecs:DescribeServices'],
    resources: ['*'],
    conditions: { ArnEquals: { 'ecs:cluster': props.clusterArn } },
  }));

  // Only one invocation runs at a time, so a burst of task events queues up,
  // and every queued event still runs a full pass. Drop events older than a
  // minute: each pass re-derives everything, and the schedule below runs one
  // every minute anyway. Without a limit, a burst keeps passes running nearly
  // back to back long after it ends, drawing on the Cloud Map budget ECS
  // registers tasks with.
  transformerFn.configureAsyncInvoke({
    maxEventAge: cdk.Duration.minutes(1),
    retryAttempts: 0,
  });

  // Three triggers, all running the same pass (see transformer.handler).

  // 1. Task state changes: deploys, scaling and host failures.
  new events.Rule(scope, 'TaskStateChange', {
    eventPattern: {
      source: ['aws.ecs'],
      detailType: ['ECS Task State Change'],
      detail: { clusterArn: [props.clusterArn] },
    },
    targets: [new events_targets.LambdaFunction(transformerFn)],
  });

  // 2. Registry writes, so a new service gets config as soon as it's registered.
  transformerFn.addEventSource(new lambda_sources.DynamoEventSource(props.registryTable, {
    startingPosition: lambda.StartingPosition.LATEST,
    batchSize: 100,
    maxBatchingWindow: cdk.Duration.seconds(1),
    retryAttempts: 2,
  }));

  // 3. A one-minute schedule, as a backstop for a dropped event.
  new events.Rule(scope, 'TransformerSchedule', {
    schedule: events.Schedule.rate(cdk.Duration.minutes(1)),
    targets: [new events_targets.LambdaFunction(transformerFn)],
  });
}
