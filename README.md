# aws-hashcat

Hashcat benchmarks on AWS instances. Results are JSON files in [`results/`](results), named `${INSTANCE_TYPE}.v${MAJOR}.${MINOR}.${PATCH}.${RUNTIME}.json`, where the runtime is `cuda` or `opencl`, for example `results/g4dn.12xlarge.v8.1.0.cuda.json`.

Dev-build suffixes such as `-591-g4734d112b` are stripped from the hashcat version in the file name. If you rerun the same instance type on the same version, the new run overwrites the file, and earlier runs stay in git history.

The `.txt` files in the repository root are older benchmarks in hashcat's human-readable output.

## Result format

Each result combines the AWS instance, its GPUs, the software versions and hashcat's default benchmark list (107 hash modes in v8.1.0). For example:

```json
{
  "schema_version": 1,
  "instance_type": "g4dn.12xlarge",
  "runtime": "cuda",
  "hashcat": { "version": "v8.1.0", "version_full": "v8.1.0", "image": "ghcr.io/javydekoning/hashcat@sha256:…" },
  "host": {
    "region": "us-east-1",
    "availability_zone": "us-east-1b",
    "ami_id": "ami-…",
    "gpus": [
      { "index": 0, "name": "Tesla T4", "driver_version": "620.70.10", "memory_total_mib": 15360, "power_limit_w": 70.0, "pci_bus_id": "00000000:00:1B.0" }
    ]
  },
  "run": {
    "started_at": "2026-12-30T17:57:40Z", "finished_at": "2026-12-30T18:23:55Z", "github_run_id": "…",
    "hash_mode_count": 106, "default_hash_mode_count": 107, "skipped_hash_modes": [ 35400 ]
  },
  "backend_info": { "SystemInfo": { … }, "CUDAInfo": { "Version": "13.5", "BackendDevices": [ … ] } },
  "results": [
    {
      "hash_mode": 0, "name": "MD5", "category": "Raw Hash", "slow_hash": false,
      "speed": 84000000000, "all_devices": true,
      "devices": [ { "device_id": 1, "name": "Tesla T4", "speed": 21000000000, "exec_msec": 63.55, "corespeed_mhz": 1590, "memoryspeed_mhz": 5000 } ]
    }
  ]
}
```

* `speed` is in hashes per second. A result's `speed` is the sum over all devices.
* `backend_info` is the unmodified output of `hashcat --backend-info --json`.
* `results` is sorted by hash mode. A hash mode that hashcat skipped on this hardware, for example because its kernel does not compile, is missing from `results` and listed in `run.skipped_hash_modes`. A run is rejected if more than 5% of hashcat's default list is skipped.
* hashcat can also leave out a single device for a hash mode, for example for lack of memory. `all_devices` is then `false`, and `speed` covers only the devices listed.
* A device's `device_id` and `name` are hashcat's, as in `backend_info`. `host.gpus` is what `nvidia-smi` reports, with its own 0-based `index`.
* A clock that hashcat cannot read (`corespeed_mhz`, `memoryspeed_mhz`) is `null`.

The result is built by [`.github/scripts/build_result.py`](.github/scripts/build_result.py) from hashcat's `--json` output, which hashcat has supported since v8.1.0. hashcat's JSON only contains the hash modes it benchmarked, so the workflow reads the default list from hashcat's `src/benchmark.c` for the same version.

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
2. The instance runs the [userdata script](cdk/userdata/bootstrap.sh). It collects hashcat's `--backend-info`, `--hash-info` and `--benchmark` output as JSON, plus the instance metadata, and uploads these and its logs to `runs/<run id>/` in the bucket, then terminates itself, at the latest 150 minutes after it boots.
3. The workflow waits for the instance to terminate, builds the result from those files, keeps the files and the result as the `benchmark` artifact, and always destroys TempHashCatStack, also when the run fails or is cancelled.
4. A separate job commits the result to `results/` on the branch the workflow ran on. It only does this if the benchmark is complete. A single hash mode may fail while hashcat carries on and still exits with 0, but if hashcat aborts the run, it exits non-zero and the run fails.

The instance has no GitHub credentials. Its role may only write to `runs/` in the results bucket, and the commit is made with the workflow's own `GITHUB_TOKEN`. When a run fails, the job output shows the reason, hashcat's error output, the end of the instance log and any systemd daemon-reloads on the instance. The artifact also holds everything the instance uploaded: hashcat's raw output, its errors in `hashcat.stderr.log`, its exit code in `metadata.txt`, the instance log, and systemd's messages timestamped in seconds since boot.

One benchmark runs at a time; further runs queue. **RunBenchmark** refuses to start while a TempHashCatStack from an earlier run is left behind. **DestroyCdkStack** removes such a stack, and never touches HashCatBaseStack: it runs every 6 hours and can also be started by hand. GitHub switches off schedules in public repositories after 60 days without activity, so every **RunBenchmark** run switches the schedule back on.

All workflows that use AWS run in the `us-east-1` GitHub environment, which only allows the `master` and `ci` branches. They need to be merged to `master` before they can be started. Pull requests are checked by the **CI** workflow, which synthesizes both stacks offline, lints the shell scripts and runs the result builder's unit tests.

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
