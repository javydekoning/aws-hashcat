#!/usr/bin/env bash
# Terminates any benchmark instance that is still running, then deletes the per-run CDK stack
# ($STACK_NAME). The long-lived HashCatBaseStack (VPC, bucket, role) is left in place.
# The instance normally terminates itself; this covers cancelled and timed-out runs. It does not
# rely on CloudFormation terminating the fleet's instance when it deletes the fleet.
set -euo pipefail
stack=${STACK_NAME:?STACK_NAME must be set}
cd "$(dirname "$0")/../../cdk"

terminate_leftovers() {
  local ids
  read -ra ids <<<"$(aws ec2 describe-instances \
    --filters Name=tag-key,Values=hashcat-run-id \
    Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down \
    --query 'Reservations[].Instances[].InstanceId' --output text)"
  if ((${#ids[@]} > 0)); then
    echo "Terminating benchmark instances that are still running: ${ids[*]}"
    aws ec2 terminate-instances --instance-ids "${ids[@]}" >/dev/null
    # The waiter gives up after 10 minutes; don't let a slow instance block the delete.
    aws ec2 wait instance-terminated --instance-ids "${ids[@]}" ||
      echo "::warning::Instances ${ids[*]} have not terminated yet"
  fi
}

terminate_leftovers
if ! npx cdk destroy "$stack" --exclusively --force; then
  echo "::warning::cdk destroy failed; terminating benchmark instances again and retrying once"
  terminate_leftovers
  npx cdk destroy "$stack" --exclusively --force
fi
# After a cancelled deploy the fleet can still launch its instance after the first sweep. The fleet
# is gone now, so nothing new can start: sweep once more.
terminate_leftovers
