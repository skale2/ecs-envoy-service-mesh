import * as cdk from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as ecr_assets from 'aws-cdk-lib/aws-ecr-assets';
import * as path from 'path';
import { Construct } from 'constructs';

import { Mesh, MeshService } from './mesh';
import { MeshServiceApi } from './service-api/api';

/**
 * Demo stack: deploys an Envoy service mesh on ECS EC2 with two sample
 * services (predict + features) that call each other through the mesh,
 * plus a bastion host for testing from outside the mesh.
 */
export class ServiceMeshStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    const projectRoot = path.join(__dirname, '..', '..');
    const prefix = 'demo';

    // -------------------------------------------------------
    // VPC
    // -------------------------------------------------------
    const vpc = new ec2.Vpc(this, 'MeshVpc', {
      ipAddresses: ec2.IpAddresses.cidr('10.0.0.0/16'),
      maxAzs: 2,
      natGateways: 1,
      subnetConfiguration: [
        { cidrMask: 24, name: 'Public', subnetType: ec2.SubnetType.PUBLIC },
        // /20, not /24. Every awsvpc task consumes a private IP for its own
        // ENI, so the subnet size — not CPU — is what caps how many services
        // the mesh can hold. /24 would run out at ~360 services; /20 gives
        // 4091 addresses per subnet, which puts the ceiling back on the
        // account's vCPU quota instead of on addressing.
        { cidrMask: 20, name: 'Private', subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      ],
    });

    // The two sample images: "demo" is the Go app every service runs by
    // default, "load" is the Fortio load generator. Declared before the Mesh
    // so their layers can be warmed onto each instance at boot along with the
    // mesh's own images.
    const image = (app: string) => new ecr_assets.DockerImageAsset(this, `${app}Image`, {
      directory: path.join(projectRoot, 'sample-services', app),
    }).imageUri;
    const images = { demo: image('demo'), load: image('load') };
    // -------------------------------------------------------
    // Mesh (cluster, control plane, edge proxy)
    // -------------------------------------------------------
    const mesh = new Mesh(this, 'Mesh', {
      vpc,
      prefix,
      envoySidecarDir: path.join(projectRoot, 'envoy-sidecar'),
      // Every awsvpc task needs an ENI of its own. A c7i.xlarge supports ENI
      // trunking, which gives it 20 of them, so CPU bounds a host instead: 7
      // tasks of the default size, where a t3.xlarge, with no trunking, runs
      // 3. Its cores aren't shared, so no CPU steal either. (Fargate isn't an
      // option: the sidecar needs NET_ADMIN for iptables.) minCapacity keeps
      // 50 hosts warm, about $9/hour, so creating a service never waits for a
      // boot; drop it to 2 when not rehearsing. Past that, managed scaling
      // grows to maxCapacity: 230 holds a room of 120 people at 3 tasks each
      // plus 40 load generators with room for replacements, even on t3.xlarge.
      instanceType: new ec2.InstanceType('c7i.xlarge'),
      minCapacity: 50,
      maxCapacity: 230,
      // Keeps ~15% of the hosts empty, so a create doesn't wait for a host to
      // launch, which takes minutes when the fleet is full.
      targetCapacityPercent: 85,
      // The latency probes run here, each task alone on a host: one task
      // reserves 4,096 CPU units, a whole c7i.xlarge. The demo chains share
      // hosts, 7 sidecar tasks or 16 app-only tasks to one. 40 leaves room
      // for both and for a rollout, which runs a service's new tasks next to
      // its old ones: all four probes rolling at once need 14 more hosts.
      perfCapacity: { instanceType: new ec2.InstanceType('c7i.xlarge'), maxCapacity: 40 },
      prePullImages: Object.values(images),
    });

    // -------------------------------------------------------
    // Mesh Services
    // -------------------------------------------------------

    // No dependsOn (that is set through the service API): these follow the
    // mesh-wide manifest, so each can reach every service by hostname. See
    // the transformer.
    for (const serviceName of ['predict', 'features']) {
      const service = new MeshService(this, serviceName, {
        mesh: mesh.ref,
        serviceName,
        appImage: images.demo,
      });
      // Its registry entry calls the writer, so the writer's permissions
      // must be in place first.
      service.node.findChild('RegistryEntry').node.addDependency(mesh.registryWriter);
    }

    // -------------------------------------------------------
    // Service API: creates services and load tests, each as its own
    // CloudFormation stack from a pre-synthesized template. The MeshService
    // constructs above are the CDK path; this is the same capability for
    // callers without CDK.
    // -------------------------------------------------------
    new MeshServiceApi(this, 'ServiceApi', {
      vpc,
      xdsBucket: mesh.xdsBucket,
      registryTable: mesh.registryTable,
      mesh: mesh.ref,
      prefix,
      passRoleArns: [mesh.ref.executionRoleArn, mesh.ref.taskRoleArn],
      images,
      commandOutput: mesh.commandOutput,
      hostAsgNames: [mesh.capacityProvider, mesh.perfCapacityProvider]
        .flatMap(cp => cp ? [cp.autoScalingGroup.autoScalingGroupName] : []),
    });

    // -------------------------------------------------------
    // Bastion host for testing the mesh from outside
    // -------------------------------------------------------
    const bastion = new ec2.Instance(this, 'Bastion', {
      vpc,
      instanceType: new ec2.InstanceType('t3.micro'),
      // Cached in cdk.context.json: the AMI changes only when the cache is
      // refreshed, so a deploy never replaces the host because AWS published
      // a new image.
      machineImage: ec2.MachineImage.latestAmazonLinux2023({ cachedInContext: true }),
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      ssmSessionPermissions: true,
      instanceName: `${prefix}-mesh-bastion`,
    });

    new cdk.CfnOutput(this, 'BastionInstanceId', {
      value: bastion.instanceId,
      description: 'Bastion instance ID (use with `aws ssm start-session`)',
    });
  }
}
