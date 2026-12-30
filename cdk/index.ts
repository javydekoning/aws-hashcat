import { Construct } from 'constructs';
import {
  App,
  CfnOutput,
  Duration,
  NestedStack,
  RemovalPolicy,
  Stack,
  StackProps,
  Tags,
  aws_ec2 as ec2,
  aws_iam as iam,
  aws_s3 as s3,
} from 'aws-cdk-lib';

import { readFileSync } from 'fs';
const bootstrap: string = readFileSync('./userdata/bootstrap.sh', 'utf8');

// Deep Learning Base OSS Nvidia Driver GPU AMI (Amazon Linux 2023). CloudFormation resolves this
// public SSM parameter on every deploy, so each benchmark runs on the newest release.
const AMI_PARAMETER =
  '/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-amazon-linux-2023/latest/ami-id';

const app = new App();

class HashcatNetworkStack extends NestedStack {
  vpc: ec2.IVpc;
  constructor(scope: Construct, props: StackProps) {
    super(scope, 'hashcat-vpc-stack', props);

    this.vpc = new ec2.Vpc(this, 'TempVpc', {
      // Every AZ of the region (Vpc defaults to 3), so the fleet can use any AZ with GPU capacity.
      availabilityZones: this.availabilityZones,
      natGateways: 1
    });
  }
}

class TempHashcatStack extends Stack {
  constructor(scope: Construct, id: string, props?: StackProps) {
    super(scope, id, props);

    const nwStack = new HashcatNetworkStack(this, {});

    // The instance uploads its benchmark here and the RunBenchmark workflow commits it, so the
    // instance needs no GitHub credentials.
    const results = new s3.Bucket(this, 'Results', {
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      removalPolicy: RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      lifecycleRules: [{ expiration: Duration.days(7) }], // in case a stack is left behind
    });

    const userData = ec2.UserData.forLinux();
    userData.addCommands(`export RESULTS_BUCKET=${results.bucketName}`, bootstrap);

    const role = new iam.Role(this, 'HashCatEc2Role', {
      assumedBy: new iam.ServicePrincipal('ec2.amazonaws.com'),
    });
    role.addManagedPolicy(
      iam.ManagedPolicy.fromAwsManagedPolicyName('AmazonSSMManagedInstanceCore')
    );
    results.grantPut(role);

    //g5.xlarge = 1 x A10G
    //g5.12xlarge = 4x A10G
    //g4dn.xlarge = 1 x T4
    //p4d.24xlarge = 8 x A100
    //p4de.24xlarge = 8 x A100 (double mem)
    //https://aws.amazon.com/ec2/instance-types/
    const instanceType = process.env.EC2_INSTANCE_TYPE ?? 'g4dn.xlarge';

    const lt = new ec2.LaunchTemplate(this, 'lt', {
      instanceInitiatedShutdownBehavior: ec2.InstanceInitiatedShutdownBehavior.TERMINATE,
      instanceType: new ec2.InstanceType(instanceType),
      role,
      machineImage: ec2.MachineImage.fromSsmParameter(AMI_PARAMETER, {
        os: ec2.OperatingSystemType.LINUX,
      }),
      userData,
      requireImdsv2: true,
      securityGroup: new ec2.SecurityGroup(this, 'sg', { vpc: nwStack.vpc, allowAllOutbound: true })
    })
    // Copied onto the instance, so the workflow can find the instance of its own run.
    Tags.of(lt).add('hashcat-run-id', process.env.BENCHMARK_RUN_ID ?? 'manual');

    const fleet = new ec2.CfnEC2Fleet(this, 'fleet', {
      targetCapacitySpecification: {
        totalTargetCapacity: 1,
        defaultTargetCapacityType: 'on-demand',
      },
      type: 'request',
      launchTemplateConfigs: [{
        launchTemplateSpecification: {
          launchTemplateId: lt.launchTemplateId,
          version: '$Latest'
        },
        overrides: [{
          instanceType: instanceType,
          subnetId: nwStack.vpc.selectSubnets({
            subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS
          }).subnetIds.join(',')
        }]
      }],
    })

    // Read by the RunBenchmark workflow (cdk deploy --outputs-file).
    new CfnOutput(this, 'FleetId', { value: fleet.attrFleetId });
    new CfnOutput(this, 'ResultsBucket', { value: results.bucketName });
  }
}
new TempHashcatStack(app, 'TempHashCatStack', {
  env: {
    region: process.env.AWS_DEFAULT_REGION,
    account: process.env.CDK_DEFAULT_ACCOUNT,
  },
});
