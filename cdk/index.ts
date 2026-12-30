import { Construct } from 'constructs';
import {
  App,
  CfnOutput,
  Duration,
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

/**
 * Long-lived resources that cost next to nothing to keep: a VPC without NAT gateway, the results
 * bucket, and the security group and role of the benchmark instances. Deployed along with the
 * first run and kept afterwards.
 */
class HashcatBaseStack extends Stack {
  readonly vpc: ec2.Vpc;
  readonly securityGroup: ec2.SecurityGroup;
  readonly instanceProfile: iam.InstanceProfile;
  readonly results: s3.Bucket;

  constructor(scope: Construct, id: string, props?: StackProps) {
    super(scope, id, props);

    // Public subnets in every AZ of the region (Vpc defaults to 3). Instances get a public IP and
    // reach ghcr.io, S3 and SSM through the internet gateway, so there is no NAT gateway.
    this.vpc = new ec2.Vpc(this, 'Vpc', {
      availabilityZones: this.availabilityZones,
      natGateways: 0,
      subnetConfiguration: [{ name: 'public', subnetType: ec2.SubnetType.PUBLIC }],
    });

    // No inbound rules: nothing can reach the instance, it only makes outbound connections.
    this.securityGroup = new ec2.SecurityGroup(this, 'InstanceSg', {
      vpc: this.vpc,
      description: 'hashcat benchmark instances, outbound only',
      allowAllOutbound: true,
    });

    // Each run writes to runs/<run id>/ and the workflow downloads it straight away, so objects
    // only need to live long enough to debug a failed run.
    this.results = new s3.Bucket(this, 'Results', {
      bucketName: `aws-hashcat-results-${this.account}-${this.region}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      removalPolicy: RemovalPolicy.DESTROY, // CloudFormation only deletes it once it is empty
      lifecycleRules: [{
        expiration: Duration.days(7),
        abortIncompleteMultipartUploadAfter: Duration.days(1),
      }],
    });

    const role = new iam.Role(this, 'InstanceRole', {
      assumedBy: new iam.ServicePrincipal('ec2.amazonaws.com'),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName('AmazonSSMManagedInstanceCore'),
      ],
    });
    this.results.grantPut(role, 'runs/*');
    this.instanceProfile = new iam.InstanceProfile(this, 'InstanceProfile', { role });
  }
}

interface HashcatRunStackProps extends StackProps {
  readonly base: HashcatBaseStack;
}

/**
 * Per-run resources: the launch template and the EC2 Fleet that launches one benchmark instance.
 * RunBenchmark deploys this stack for every run and destroys it afterwards.
 */
class HashcatRunStack extends Stack {
  constructor(scope: Construct, id: string, props: HashcatRunStackProps) {
    super(scope, id, props);
    const { base } = props;

    const runId = process.env.BENCHMARK_RUN_ID ?? 'manual';
    const resultsPrefix = `runs/${runId}`;

    //g5.xlarge = 1 x A10G
    //g5.12xlarge = 4x A10G
    //g4dn.xlarge = 1 x T4
    //p4d.24xlarge = 8 x A100
    //p4de.24xlarge = 8 x A100 (double mem)
    //https://aws.amazon.com/ec2/instance-types/
    const instanceType = process.env.EC2_INSTANCE_TYPE ?? 'g4dn.xlarge';

    const userData = ec2.UserData.forLinux();
    userData.addCommands(
      `export RESULTS_BUCKET=${base.results.bucketName}`,
      `export RESULTS_PREFIX=${resultsPrefix}`,
      bootstrap,
    );

    const lt = new ec2.LaunchTemplate(this, 'lt', {
      instanceInitiatedShutdownBehavior: ec2.InstanceInitiatedShutdownBehavior.TERMINATE,
      instanceType: new ec2.InstanceType(instanceType),
      instanceProfile: base.instanceProfile,
      machineImage: ec2.MachineImage.fromSsmParameter(AMI_PARAMETER, {
        os: ec2.OperatingSystemType.LINUX,
      }),
      userData,
      requireImdsv2: true,
      securityGroup: base.securityGroup,
    });
    // Copied onto the instance, so the workflow can find the instance of its own run.
    Tags.of(lt).add('hashcat-run-id', runId);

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
          subnetId: base.vpc.publicSubnets.map((subnet) => subnet.subnetId).join(','),
        }]
      }],
    });

    // Read by the RunBenchmark workflow (cdk deploy --outputs-file).
    new CfnOutput(this, 'FleetId', { value: fleet.attrFleetId });
    new CfnOutput(this, 'ResultsBucket', { value: base.results.bucketName });
    new CfnOutput(this, 'ResultsPrefix', { value: resultsPrefix });
  }
}

const app = new App();
const env = {
  region: process.env.AWS_DEFAULT_REGION,
  account: process.env.CDK_DEFAULT_ACCOUNT,
};
const base = new HashcatBaseStack(app, 'HashCatBaseStack', { env });
new HashcatRunStack(app, 'TempHashCatStack', { env, base });
