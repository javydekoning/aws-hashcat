#!/usr/bin/env bash
# Terminates any benchmark instance that is still running, then deletes the CDK stack.
# The instance normally terminates itself; this covers cancelled and timed-out runs, so the VPC
# can be deleted without an instance still holding a network interface in it.
set -euo pipefail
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
    # The waiter gives up after 10 minutes. Don't let that block the delete; the retry below
    # handles an instance that is slow to go.
    aws ec2 wait instance-terminated --instance-ids "${ids[@]}" ||
      echo "::warning::Instances ${ids[*]} have not terminated yet"
  fi
}

terminate_leftovers
if ! npx cdk destroy --force; then
  # After a cancelled deploy the fleet can still launch its instance, which blocks deleting the VPC.
  echo "::warning::cdk destroy failed; terminating benchmark instances again and retrying once"
  terminate_leftovers
  npx cdk destroy --force
fi
