import * as cdk from 'aws-cdk-lib';
import * as apigw from 'aws-cdk-lib/aws-apigateway';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as events from 'aws-cdk-lib/aws-events';
import * as events_targets from 'aws-cdk-lib/aws-events-targets';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as s3deploy from 'aws-cdk-lib/aws-s3-deployment';
import * as path from 'path';
import { Construct } from 'constructs';
import { CommandOutputLocation, MeshRef } from '../mesh';

/** Adds an Allow statement to the handler's role. */
type Allow = (actions: string[], resources: string[]) => void;

export interface MeshServiceApiProps {
  /** The mesh's VPC, which GET /graph runs inside. */
  readonly vpc: ec2.IVpc;
  /** Bucket the pre-synthesized templates are uploaded to. */
  readonly xdsBucket: s3.IBucket;
  /** Service registry table, read to answer GET /services. */
  readonly registryTable: dynamodb.ITable;
  /** Shared mesh infrastructure. */
  readonly mesh: MeshRef;
  /** Prefix the mesh publishes its SSM parameters under. */
  readonly prefix: string;
  /** Roles the templates attach to task definitions; CloudFormation needs
   *  iam:PassRole on them. */
  readonly passRoleArns: string[];
  /** The default service image ("demo") and the load generator image. */
  readonly images: { demo: string; load: string };
  /** Where the hosts write a command's whole output, which /execute reads. */
  readonly commandOutput: CommandOutputLocation;
  /** The Auto Scaling groups of the mesh's hosts: the only instances /execute may run a command on. */
  readonly hostAsgNames: string[];
}

/**
 * REST entrypoint for the mesh: services and load tests, each created as its
 * own CloudFormation stack from a template synthesized at build time (see
 * `npm run synth:templates`).
 */
export class MeshServiceApi extends Construct {
  /** The REST API, IAM-authorized, at stage v1. */
  public readonly api: apigw.RestApi;

  constructor(scope: Construct, id: string, props: MeshServiceApiProps) {
    super(scope, id);

    const stack = cdk.Stack.of(this);
    const stackArn = (resourceName: string) => stack.formatArn({
      service: 'cloudformation', resource: 'stack', resourceName,
      arnFormat: cdk.ArnFormat.SLASH_RESOURCE_NAME,
    });
    // The mesh's log groups, /ecs/<meshDomain>/<name>.
    const meshLogGroups = stack.formatArn({
      service: 'logs', resource: 'log-group', resourceName: `/ecs/${props.mesh.meshDomain}/*`,
      arnFormat: cdk.ArnFormat.COLON_RESOURCE_NAME,
    });
    const apiDir = path.join(__dirname, '..', '..', '..', 'service-api');

    const templates = new s3deploy.BucketDeployment(this, 'DeployTemplates', {
      sources: [s3deploy.Source.asset(apiDir, { exclude: ['*', '!*-template.json'] })],
      destinationBucket: props.xdsBucket,
      destinationKeyPrefix: 'service-api',
      prune: false,
    });

    // Not local test runs' bytecode either, which would change the asset's
    // hash, and so update the functions, with no change to their code.
    const code = lambda.Code.fromAsset(apiDir, { exclude: ['*-template.json', '__pycache__', '*.pyc'] });
    const fn = new lambda.Function(this, 'Handler', {
      runtime: lambda.Runtime.PYTHON_3_11,
      handler: 'handler.handler',
      code,
      timeout: cdk.Duration.seconds(30),
      // Memory buys CPU: boto3, JSON and the thread pool all run faster.
      memorySize: 1024,
      environment: {
        SERVICE_TEMPLATE_URL: props.xdsBucket.urlForObject('service-api/service-template.json'),
        NLB_SERVICE_TEMPLATE_URL: props.xdsBucket.urlForObject('service-api/nlb-service-template.json'),
        ALB_SERVICE_TEMPLATE_URL: props.xdsBucket.urlForObject('service-api/alb-service-template.json'),
        LOAD_TEMPLATE_URL: props.xdsBucket.urlForObject('service-api/load-template.json'),
        DEMO_IMAGE: props.images.demo,
        LOAD_IMAGE: props.images.load,
        REGISTRY_TABLE: props.registryTable.tableName,
        CLUSTER: props.mesh.clusterName,
        MESH_DOMAIN: props.mesh.meshDomain,
        COMMAND_OUTPUT_BUCKET: props.commandOutput.bucket.bucketName,
        COMMAND_OUTPUT_PREFIX: props.commandOutput.prefix,
        XDS_BUCKET: props.xdsBucket.bucketName,
      },
    });
    // The templates it creates stacks from go up first, so the code never
    // passes a parameter the templates in the bucket don't have yet.
    fn.node.addDependency(templates);
    const allow = (actions: string[], resources: string[]) =>
      fn.addToRolePolicy(new iam.PolicyStatement({ actions, resources }));
    props.registryTable.grantReadData(fn);
    // From the xDS bucket only the templates (CloudFormation reads them as this
    // role) and the transformer's status snapshot: task counts, and when a new
    // service is routed.
    props.xdsBucket.grantRead(fn, 'service-api/*');
    props.xdsBucket.grantRead(fn, 'mesh/status/*');
    // POST writes a service's row before it starts the stack.
    allow(['dynamodb:PutItem', 'dynamodb:UpdateItem', 'dynamodb:DeleteItem'], [props.registryTable.tableArn]);

    addStatusFollower(this, code, props.registryTable, stackArn('mesh-svc-'));

    // Create, scale and delete service and load-test stacks, and nothing else.
    allow(['cloudformation:CreateStack', 'cloudformation:UpdateStack', 'cloudformation:DeleteStack'],
      [stackArn('mesh-svc-*'), stackArn('mesh-load-*')]);
    allow(['cloudformation:DescribeStacks', 'cloudformation:ListStacks', 'cloudformation:GetTemplateSummary'], ['*']);
    allowTemplateResources(allow, stack, props, meshLogGroups);

    // GET /load/{target} reads each window's results from the load
    // generator's logs.
    allow(['logs:FilterLogEvents', 'logs:DescribeLogStreams'], [meshLogGroups]);

    // /execute: find a service's task and host, then docker exec through SSM.
    // AWS-managed SSM documents live in the `aws` namespace, not this account.
    allow(['ecs:ListTasks', 'ecs:DescribeTasks', 'ecs:DescribeContainerInstances'], ['*']);
    // A command runs only on the mesh's own hosts, which their Auto Scaling
    // group tags; never on another instance in the account, the bastion included.
    allow(['ssm:SendCommand'], ['arn:aws:ssm:*::document/AWS-RunShellScript']);
    fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['ssm:SendCommand'],
      resources: [`arn:aws:ec2:${stack.region}:${stack.account}:instance/*`],
      conditions: { StringEquals: { 'ssm:resourceTag/aws:autoscaling:groupName': props.hostAsgNames } },
    }));
    allow(['ssm:GetCommandInvocation'], ['*']);
    allow(['s3:GetObject'], [props.commandOutput.bucket.arnForObjects(`${props.commandOutput.prefix}/*`)]);

    this.api = new apigw.RestApi(this, 'Api', {
      restApiName: 'mesh-service-api',
      description: 'Mesh services and load tests',
      defaultMethodOptions: { authorizationType: apigw.AuthorizationType.IAM },
      // Sized for a room creating services at once. The stage limit is one
      // bucket shared by every method, so 10/s would turn a few hundred
      // simultaneous POSTs into a few hundred 429s.
      deployOptions: { stageName: 'v1', throttlingRateLimit: 500, throttlingBurstLimit: 1000 },
    });
    const integration = new apigw.LambdaIntegration(fn);
    const crud = (collection: string, key: string) => {
      const list = this.api.root.addResource(collection);
      list.addMethod('GET', integration);
      const item = list.addResource(`{${key}}`);
      for (const method of ['POST', 'GET', 'DELETE']) item.addMethod(method, integration);
      return item;
    };

    const service = crud('services', 'name');
    service.addMethod('PATCH', integration);
    service.addResource('execute').addMethod('POST', integration);
    crud('load', 'target');

    // GET /graph reads every task's Envoy admin endpoint, which is reachable
    // only from inside the VPC, so this function runs there.
    const graph = new lambda.Function(this, 'Graph', {
      runtime: lambda.Runtime.PYTHON_3_11,
      handler: 'graph.handler',
      code,
      // A new container lists every task and reads every Envoy: 7-10 s at
      // ~250 services and ~800 tasks. API Gateway waits 29 s.
      timeout: cdk.Duration.seconds(25),
      memorySize: 1024,
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      environment: {
        NAMESPACE_ID: props.mesh.namespaceId,
        REGISTRY_TABLE: props.registryTable.tableName,
        // The zones Envoy names in its per-zone stats, for the metrics routes.
        MESH_ZONES: props.vpc.availabilityZones.join(','),
      },
    });
    graph.addToRolePolicy(new iam.PolicyStatement({
      actions: ['servicediscovery:ListServices', 'servicediscovery:GetNamespace', 'servicediscovery:DiscoverInstances'],
      resources: ['*'],
    }));
    // Which services run without a sidecar, and so report their calls from
    // the app instead of from Envoy.
    props.registryTable.grantReadData(graph);
    const graphIntegration = new apigw.LambdaIntegration(graph);
    this.api.root.addResource('graph').addMethod('GET', graphIntegration);
    // GET /services/{name}/replicas reads the calling Envoys' admin endpoints,
    // so the same function answers it.
    service.addResource('replicas').addMethod('GET', graphIntegration);
    // GET /services/{name}/metrics[/{target}]: Envoy's stats from CloudWatch.
    // GetMetricData and ListDashboards take no resource-level permissions.
    graph.addToRolePolicy(new iam.PolicyStatement({
      actions: ['cloudwatch:GetMetricData', 'cloudwatch:ListDashboards'],
      resources: ['*'],
    }));
    const metrics = service.addResource('metrics');
    metrics.addMethod('GET', graphIntegration);
    metrics.addResource('{target}').addMethod('GET', graphIntegration);
  }
}

/**
 * A service's status follows its stack: CloudFormation reports every status
 * change of a mesh-svc-* stack, and status.py writes it to the row.
 */
function addStatusFollower(scope: Construct, code: lambda.Code, registryTable: dynamodb.ITable, serviceStacks: string): void {
  const status = new lambda.Function(scope, 'Status', {
    runtime: lambda.Runtime.PYTHON_3_11,
    handler: 'status.handler',
    code,
    timeout: cdk.Duration.seconds(30),
    environment: { REGISTRY_TABLE: registryTable.tableName },
  });
  status.addToRolePolicy(new iam.PolicyStatement({
    actions: ['dynamodb:UpdateItem', 'dynamodb:DeleteItem', 'dynamodb:Scan'],
    resources: [registryTable.tableArn],
  }));
  status.addToRolePolicy(new iam.PolicyStatement({
    actions: ['cloudformation:DescribeStacks', 'cloudformation:DescribeStackEvents'],
    resources: [`${serviceStacks}*`],
  }));
  new events.Rule(scope, 'ServiceStackStatus', {
    eventPattern: {
      source: ['aws.cloudformation'],
      detailType: ['CloudFormation Stack Status Change'],
      detail: { 'stack-id': events.Match.prefix(serviceStacks) },
    },
    targets: [new events_targets.LambdaFunction(status)],
  });
  // And a sweep of DELETING rows, in case a stack's last event is lost.
  new events.Rule(scope, 'DeletingSweep', {
    schedule: events.Schedule.rate(cdk.Duration.minutes(5)),
    targets: [new events_targets.LambdaFunction(status)],
  });
}

/**
 * CloudFormation runs the templates with the handler's identity, so its role
 * needs everything their resources do across create and delete, including
 * the tagging and describe calls the resource handlers make internally.
 */
function allowTemplateResources(allow: Allow, stack: cdk.Stack, props: MeshServiceApiProps, meshLogGroups: string): void {
  allow([
    'ecs:RegisterTaskDefinition', 'ecs:DeregisterTaskDefinition', 'ecs:DescribeTaskDefinition',
    'ecs:DescribeServices', 'ecs:TagResource', 'ecs:UntagResource',
    'servicediscovery:CreateService', 'servicediscovery:DeleteService', 'servicediscovery:GetService',
    'servicediscovery:TagResource', 'servicediscovery:UntagResource',
    'servicediscovery:ListTagsForResource',
    'logs:DescribeLogGroups',
  ], ['*']);
  // ECS::Service's handler describes the cluster a service goes in.
  allow(['ecs:DescribeClusters'], [stack.formatArn({
    service: 'ecs', resource: 'cluster', resourceName: props.mesh.clusterName,
    arnFormat: cdk.ArnFormat.SLASH_RESOURCE_NAME,
  })]);
  // Only the ECS services and log groups the templates name: service-<name>
  // in the mesh's cluster, and /ecs/<meshDomain>/<name>.
  allow(['ecs:CreateService', 'ecs:DeleteService', 'ecs:UpdateService'], [stack.formatArn({
    service: 'ecs', resource: 'service', resourceName: `${props.mesh.clusterName}/service-*`,
    arnFormat: cdk.ArnFormat.SLASH_RESOURCE_NAME,
  })]);
  allow([
    'logs:CreateLogGroup', 'logs:DeleteLogGroup', 'logs:PutRetentionPolicy',
    'logs:TagResource', 'logs:UntagResource', 'logs:ListTagsForResource',
  ], [meshLogGroups]);
  // ...and, for a service fronted by a load balancer, that balancer and the
  // record that points the service's name at it.
  allow([
    'elasticloadbalancing:CreateLoadBalancer', 'elasticloadbalancing:DeleteLoadBalancer',
    'elasticloadbalancing:ModifyLoadBalancerAttributes',
    'elasticloadbalancing:CreateTargetGroup', 'elasticloadbalancing:DeleteTargetGroup',
    'elasticloadbalancing:ModifyTargetGroup', 'elasticloadbalancing:ModifyTargetGroupAttributes',
    'elasticloadbalancing:CreateListener', 'elasticloadbalancing:DeleteListener', 'elasticloadbalancing:ModifyListener',
    'elasticloadbalancing:AddTags', 'elasticloadbalancing:RemoveTags', 'elasticloadbalancing:Describe*',
    'ec2:DescribeSubnets', 'ec2:DescribeVpcs', 'ec2:DescribeSecurityGroups', 'ec2:DescribeInternetGateways',
    'ec2:DescribeAccountAttributes', 'ec2:DescribeNetworkInterfaces', 'ec2:DescribeAddresses',
  ], ['*']);
  // ...and the service's CloudWatch dashboard, mesh-<service>.
  allow(['cloudwatch:PutDashboard', 'cloudwatch:GetDashboard', 'cloudwatch:DeleteDashboards'],
    [`arn:${stack.partition}:cloudwatch::${stack.account}:dashboard/mesh-*`]);
  allow(['route53:GetHostedZone', 'route53:ChangeResourceRecordSets', 'route53:ListResourceRecordSets'],
    [`arn:${stack.partition}:route53:::hostedzone/${props.mesh.hostedZoneId}`]);
  allow(['route53:GetChange'], [`arn:${stack.partition}:route53:::change/*`]);
  allow(['iam:PassRole'], props.passRoleArns);
  allow(['ssm:GetParameters'], [stack.formatArn({
    service: 'ssm', resource: 'parameter', resourceName: `${props.prefix}-mesh/*`,
    arnFormat: cdk.ArnFormat.SLASH_RESOURCE_NAME,
  })]);
  allow(['lambda:InvokeFunction'], [props.mesh.registryWriterArn]);
}
