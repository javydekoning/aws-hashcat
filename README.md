# aws-hashcat

Hashcat benchmarks on AWS instances. Files are named `${INSTANCE_TYPE}.v${MAJOR}.${MINOR}.${PATCH}.${RUNTIME}.txt`, where the runtime is `cuda` or `opencl`, for example `g4dn.12xlarge.v6.2.3.cuda.txt`.

Dev-build suffixes such as `-591-g4734d112b` are stripped from the hashcat version. If you rerun the same instance type on the same version, the new run overwrites the file, and earlier runs stay in git history.

Benchmarks are run using:

* Hashcat compiled from source, in the `ghcr.io/javydekoning/hashcat:cuda` Docker image (amd64 only)
* The latest [Deep Learning Base OSS Nvidia Driver GPU AMI (Amazon Linux 2023)](https://docs.aws.amazon.com/dlami/latest/devguide/what-is-dlami.html), looked up on every deploy through the public SSM parameter `/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-amazon-linux-2023/latest/ami-id`

That AMI supports the G4dn, G5, G6, Gr6, G6e, G7e, P4d, P4de, P5, P5e, P5en, P6-B200 and P6-B300 families, but not P3.

## Instructions

Benchmarks are started manually from the **RunBenchmark** workflow. Open *Actions → RunBenchmark → Run workflow* and enter an EC2 instance type with an x86_64 CPU and NVIDIA GPUs, or run it from the CLI:

```bash
gh workflow run benchmark.yml -f instance_type=g6e.12xlarge
```

The [CDK app](cdk/index.ts) has two stacks:

* **HashCatBaseStack** is long-lived and costs next to nothing to keep. It has:
  * a VPC with private subnets for the instances in every AZ of the region, small public subnets for the NAT gateway, and a free S3 gateway endpoint
  * a security group without inbound rules
  * the instance role
  * the `aws-hashcat-results-<account>-<region>` bucket, whose files expire after 7 days

  It is created by the first run and updated by later runs when it changes.
* **TempHashCatStack** exists only during a run. It holds:
  * the NAT gateway, its Elastic IP and the routes to it, which are the only network resources that cost money while they exist
  * the launch template and the EC2 Fleet that launches the benchmark instance

The instance has no public IP. The account's VPC Block Public Access setting (`block-ingress`) only lets internet traffic through NAT gateways, so the instance pulls the Docker image through the run's NAT gateway. It reaches S3 through the gateway endpoint, so it can upload its logs even when the internet is unreachable. Its security group has no inbound rules. For debugging, Session Manager still works, because the instance role has the SSM core policy.

A run does the following:

1. Checks the instance type with EC2, then deploys TempHashCatStack, and HashCatBaseStack if it changed.
2. The instance runs the [userdata script](cdk/userdata/bootstrap.sh). It uploads the benchmark and its logs to `runs/<run id>/` in the bucket, then terminates itself, at the latest 150 minutes after it boots.
3. The workflow waits for the instance to terminate, downloads those files as the `benchmark` artifact, and always destroys TempHashCatStack, also when the run fails or is cancelled.
4. A separate job commits the benchmark to the branch the workflow ran on. It only does this if the benchmark is complete. A single hash mode may fail while hashcat carries on, but the run fails if hashcat aborted, which leaves its last hash mode without a `Speed` line, or if more than 5% of the hash modes have no result.

The instance has no GitHub credentials. Its role may only write to `runs/` in the results bucket, and the commit is made with the workflow's own `GITHUB_TOKEN`. When a run fails, the job output shows the end of the instance log and any systemd daemon-reloads on the instance. The full log and systemd's messages, timestamped in seconds since boot, are in the artifact. hashcat's error messages and exit code are in that log, not in the benchmark file.

One benchmark runs at a time; further runs queue. **RunBenchmark** refuses to start while a TempHashCatStack from an earlier run is left behind. **DestroyCdkStack** removes such a stack, and never touches HashCatBaseStack: it runs every 6 hours and can also be started by hand. GitHub switches off schedules in public repositories after 60 days without activity, so every **RunBenchmark** run switches the schedule back on.

All workflows that use AWS run in the `us-east-1` GitHub environment, which only allows the `master` and `ci` branches. They need to be merged to `master` before they can be started. Pull requests are checked by the **CI** workflow, which synthesizes both stacks offline and lints the shell scripts.

### AWS authentication (OIDC)

The workflows get short-lived AWS credentials through GitHub OIDC, so no access keys are stored in GitHub. One-time setup:

1. Check whether the AWS account already has a GitHub OIDC provider:

   ```bash
   aws iam list-open-id-connect-providers
   ```

2. Deploy [`setup/github-oidc.yml`](setup/github-oidc.yml). After changing the template, run the same command again to update the stack. It creates the OIDC provider (unless you pass an existing one) and a role that only this repo's `us-east-1` environment can assume. The role can:

   * assume the CDK bootstrap roles
   * look up the benchmark stack, instance types and benchmark instances
   * terminate instances tagged `hashcat-run-id`
   * read `runs/` in the results bucket

   It has nothing else. The account must be CDK-bootstrapped in `us-east-1` with bootstrap version 8 or later, which added the lookup role. Check with `aws ssm get-parameter --region us-east-1 --name /cdk-bootstrap/hnb659fds/version`, and re-run `cdk bootstrap` if it is older.

   ```bash
   aws cloudformation deploy \
     --region us-east-1 \
     --stack-name github-oidc-aws-hashcat \
     --template-file setup/github-oidc.yml \
     --capabilities CAPABILITY_NAMED_IAM
   # If step 1 listed a token.actions.githubusercontent.com provider, append:
   #   --parameter-overrides ExistingOidcProviderArn=<that ARN>
   ```

3. Store the role ARN as a variable (not a secret) on the `us-east-1` GitHub environment:

   ```bash
   ROLE_ARN=$(aws cloudformation describe-stacks --region us-east-1 \
     --stack-name github-oidc-aws-hashcat \
     --query "Stacks[0].Outputs[?OutputKey=='RoleArn'].OutputValue" --output text)
   gh variable set AWS_ROLE_ARN --env us-east-1 --body "$ROLE_ARN"
   ```

4. After a successful run, remove the old static credentials. None of them are used any more.

   ```bash
   for s in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_DEFAULT_REGION CDK_DEFAULT_ACCOUNT; do
     gh secret delete "$s" --env us-east-1
   done
   gh secret delete GH_TOKEN                                     # then revoke the PAT on GitHub
   aws ssm delete-parameter --region us-east-1 --name gitkey     # then remove that SSH key from GitHub
   ```

   Also deactivate and delete the old IAM user's access keys in AWS.

## Dependency updates

[Renovate](https://docs.renovatebot.com/) keeps GitHub Actions (pinned to commit SHAs) and the CDK app dependencies in `cdk/package.json` and its lockfile up to date. The CDK CLI (`aws-cdk`), `aws-cdk-lib` and `constructs` are updated together in one PR, and every PR is checked by the **CI** workflow. Configuration lives in [`renovate.json`](renovate.json). It only takes effect once the [Renovate GitHub app](https://github.com/apps/renovate) is installed on this repository.

## Docker image

The benchmarks run in `ghcr.io/javydekoning/hashcat:cuda`, built from [javydekoning/docker-hashcat-cuda](https://github.com/javydekoning/docker-hashcat-cuda).
