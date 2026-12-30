#!/bin/bash
# User data for a RunBenchmark instance; cdk/index.ts exports RESULTS_BUCKET and RESULTS_PREFIX first.
# The instance never talks to GitHub: it uploads the benchmark to S3 and the workflow commits it.
set -uo pipefail
export HOME=/root # cloud-init does not always set it

# However this script ends, upload its log (the workflow shows it when a run fails) and terminate.
# Instance-initiated shutdown is set to terminate in the launch template.
finish() {
  aws s3 cp /var/log/cloud-init-output.log "s3://${RESULTS_BUCKET:-}/${RESULTS_PREFIX:-}/cloud-init-output.log" || true
  shutdown -h now
}
trap finish EXIT
shutdown -h +150 # hard stop in case anything hangs
set -e
cd "$(mktemp -d)"

IMAGE=ghcr.io/javydekoning/hashcat:cuda

# The DLAMI ships the NVIDIA driver and Container Toolkit; make sure Docker itself is installed and running.
command -v docker >/dev/null || dnf install -y docker
systemctl enable --now docker
docker pull "$IMAGE"

# Dev builds report a git-describe version (e.g. v6.2.6-591-g4734d112b); keep only vMAJOR.MINOR.PATCH.
HCVER_RAW=$(docker run --rm --gpus all "$IMAGE" hashcat --version | tail -n 1)
HCVER=$(grep -oE '^v[0-9]+\.[0-9]+\.[0-9]+' <<< "$HCVER_RAW" || echo "$HCVER_RAW")
IMDS_TOKEN=$(curl -sf -X PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 300')
INSTANCE_TYPE=$(curl -sf -H "X-aws-ec2-metadata-token: $IMDS_TOKEN" http://169.254.169.254/latest/meta-data/instance-type)
FILE=$INSTANCE_TYPE.$HCVER.cuda.txt

nvidia-smi > "$FILE"
# hashcat's exit code is no reliable success signal in benchmark mode, so the workflow checks the
# output instead; the code is logged for debugging. hashcat's errors go to stderr, i.e. the log.
docker run --rm --gpus all "$IMAGE" hashcat -I >> "$FILE" || true
rc=0
docker run --rm --gpus all "$IMAGE" hashcat -b >> "$FILE" || rc=$?
echo "hashcat -b exited with code $rc"

aws s3 cp "$FILE" "s3://$RESULTS_BUCKET/$RESULTS_PREFIX/$FILE"
