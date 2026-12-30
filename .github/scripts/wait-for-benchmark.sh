#!/usr/bin/env bash
# Usage: wait-for-benchmark.sh <run-id> <fleet-id>
# Blocks until the instance tagged hashcat-run-id=<run-id> has terminated, which the instance does
# by itself once it has uploaded its benchmark. Fails if the EC2 Fleet never launches an instance.
set -euo pipefail

run_id=$1
fleet_id=$2
launch_timeout=${LAUNCH_TIMEOUT_SECONDS:-900}
poll_seconds=${POLL_SECONDS:-20}
max_failures=5

# call VAR CMD...: runs CMD and stores its output in VAR. A few failed calls in a row (throttling,
# network) are tolerated, so a hiccup does not end a paid benchmark run.
failures=0
errors=$(mktemp)
call() {
  local var=$1 out
  shift
  if out=$("$@" 2>"$errors"); then
    failures=0
    printf -v "$var" '%s' "$out"
    return 0
  fi
  failures=$((failures + 1))
  echo "::warning::$1 $2 $3 failed ($failures in a row): $(cat "$errors")"
  if ((failures >= max_failures)); then
    echo "::error::Giving up after $failures failed AWS calls in a row"
    exit 1
  fi
  return 1
}

start=$SECONDS
last=
states='' activity='' # set by call
while :; do
  if call states aws ec2 describe-instances \
      --filters "Name=tag:hashcat-run-id,Values=$run_id" \
      --query 'Reservations[].Instances[].[InstanceId,State.Name]' --output text; then
    if [[ -n "$states" ]]; then
      if [[ "$states" != "$last" ]]; then
        echo "$(date -u +%H:%M:%S) $states"
        last=$states
      fi
      # Done once every instance of this run has terminated.
      if ! grep -qv 'terminated$' <<<"$states"; then
        exit 0
      fi
    else
      # No instance yet. The timeout is checked on its own, so a describe-fleets call that keeps
      # failing cannot keep the loop alive.
      activity=unknown
      call activity aws ec2 describe-fleets --fleet-ids "$fleet_id" \
        --query 'Fleets[0].ActivityStatus' --output text || true
      if [[ "$activity" == error ]] || ((SECONDS - start > launch_timeout)); then
        echo "::error::EC2 Fleet $fleet_id launched no instance (activity status: $activity). The instance type may have no capacity in this region right now."
        exit 1
      fi
    fi
  fi
  sleep "$poll_seconds"
done
