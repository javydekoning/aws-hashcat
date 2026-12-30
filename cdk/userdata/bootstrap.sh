#!/bin/bash
# User data for a RunBenchmark instance; cdk/index.ts exports RESULTS_BUCKET and RESULTS_PREFIX first.
# The instance never talks to GitHub: it uploads hashcat's raw JSON output and some metadata to S3,
# and the workflow combines them into results/<instance>.<version>.cuda.json (.github/scripts/build_result.py).
set -uo pipefail
export HOME=/root # cloud-init does not always set it

# However this script ends, upload what it collected and its logs (the workflow shows them when a run
# fails) and terminate. Instance-initiated shutdown is set to terminate in the launch template.
# systemd's own messages, with seconds since boot, show host events (unit starts, reloads) to line up
# with hashcat's output.
WORK=$(mktemp -d)
finish() {
  journalctl -b --no-pager -o short-monotonic _PID=1 > "$WORK/systemd.log" 2>&1 || true
  cp /var/log/cloud-init-output.log "$WORK/" || true
  aws s3 cp "$WORK" "s3://${RESULTS_BUCKET:-}/${RESULTS_PREFIX:-}/" --recursive --no-progress || true
  shutdown -h now
}
trap finish EXIT
shutdown -h +150 # hard stop in case anything hangs
set -e
cd "$WORK"

IMAGE=ghcr.io/javydekoning/hashcat:cuda

# The DLAMI ships the NVIDIA driver and Container Toolkit; make sure Docker itself is installed and running.
command -v docker >/dev/null || dnf install -y docker
systemctl enable --now docker
docker pull "$IMAGE"

# On g7 and g7e hashcat lost the GPUs exactly 135 s after boot, at different hash modes, with
# "cuCtxCreate(): operation not permitted". That matches GPUs that reach the container only through
# --gpus (the NVIDIA runtime hook) being taken away when systemd reloads its units. Naming the device
# nodes with --device as well keeps them; see "Containers losing access to GPUs" in
# https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/troubleshooting.html
gpu_run() {
  local devices=() dev
  for dev in /dev/nvidia* /dev/nvidia-caps/*; do
    if [[ -c "$dev" ]]; then devices+=(--device "$dev"); fi
  done
  docker run --rm --gpus all "${devices[@]}" "$IMAGE" "$@"
}

# Read the instance metadata now: the IMDS token expires long before the benchmark is done.
IMDS_TOKEN=$(curl -sf -X PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 300')
imds() { curl -sf -H "X-aws-ec2-metadata-token: $IMDS_TOKEN" "http://169.254.169.254/latest/meta-data/$1"; }
INSTANCE_TYPE=$(imds instance-type)
AVAILABILITY_ZONE=$(imds placement/availability-zone)
REGION=$(imds placement/region)
AMI_ID=$(imds ami-id)
IMAGE_DIGEST=$(docker image inspect --format '{{index .RepoDigests 0}}' "$IMAGE")
STARTED_AT=$(date -u +%FT%TZ)

# With --json --quiet hashcat prints JSON on stdout, but warnings go there as well (the result
# builder copes with that); errors go to hashcat.stderr.log.
gpu_run hashcat --version > hashcat-version.txt
gpu_run hashcat --backend-info --json --quiet > backend-info.json 2>> hashcat.stderr.log || true
gpu_run hashcat --hash-info --json --quiet > hash-info.json 2>> hashcat.stderr.log || true # names of the hash modes
nvidia-smi --query-gpu=index,name,driver_version,memory.total,power.limit,pci.bus_id \
  --format=csv,noheader,nounits > nvidia-smi.csv
# One JSON line per hash mode of the default benchmark list. hashcat skips a mode that fails and
# carries on, and only exits non-zero when it aborts the whole run, so the exit code is recorded.
rc=0
gpu_run hashcat --benchmark --json --quiet > benchmark.jsonl 2>> hashcat.stderr.log || rc=$?
echo "hashcat --benchmark exited with code $rc"

# Written last: the result builder takes a missing metadata.txt as a run that did not finish.
cat > metadata.txt <<EOF
runtime=cuda
instance_type=$INSTANCE_TYPE
availability_zone=$AVAILABILITY_ZONE
region=$REGION
ami_id=$AMI_ID
image=$IMAGE_DIGEST
started_at=$STARTED_AT
finished_at=$(date -u +%FT%TZ)
hashcat_exit_code=$rc
EOF
