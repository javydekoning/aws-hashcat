#!/usr/bin/env bash
# Prints the CloudFormation status of $STACK_NAME, or NONE if the stack does not exist.
# Any other error (e.g. access denied) exits non-zero, so callers never mistake it for NONE.
set -euo pipefail

if out=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
    --query 'Stacks[0].StackStatus' --output text 2>&1); then
  echo "$out"
elif [[ "$out" == *"does not exist"* ]]; then
  echo NONE
else
  echo "Could not look up stack $STACK_NAME: $out" >&2
  exit 1
fi
