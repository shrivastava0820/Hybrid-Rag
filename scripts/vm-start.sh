#!/usr/bin/env bash
# Start the Azure VM (if it is deallocated) and wait until the app answers.
#
#   scripts/vm-start.sh            # uses the defaults below
#   AZURE_VM_NAME=other scripts/vm-start.sh
#
# Needs the Azure CLI, logged in (`az login`). Only starts an existing VM:
# it never creates, resizes or deletes anything. The VM bills compute
# (~$0.025/h) from the moment it starts until scripts/vm-stop.sh.
set -euo pipefail

RG="${AZURE_RESOURCE_GROUP:-hybrid-rag-rg}"
VM="${AZURE_VM_NAME:-hybrid-rag-vm}"
DOMAIN="${DEPLOY_DOMAIN:-rag-priyanshu.centralindia.cloudapp.azure.com}"
HEALTH_WAIT_SECONDS="${HEALTH_WAIT_SECONDS:-600}"

command -v az >/dev/null || { echo "vm-start: install the Azure CLI first" >&2; exit 1; }

power_state() {
  az vm get-instance-view -g "$RG" -n "$VM" \
    --query "instanceView.statuses[?starts_with(code, 'PowerState/')].code | [0]" -o tsv | tr -d '\r'
}

state="$(power_state)"
echo "vm-start: $VM is ${state#PowerState/}"
if [[ "$state" != "PowerState/running" ]]; then
  echo "vm-start: starting $VM (takes ~1-2 minutes)"
  az vm start -g "$RG" -n "$VM" -o none
  echo "vm-start: $VM is $(power_state | sed 's#PowerState/##')"
fi

# Containers restart on boot; the first request after that also loads the models.
echo "vm-start: waiting for https://$DOMAIN/health (up to ${HEALTH_WAIT_SECONDS}s)"
deadline=$((SECONDS + HEALTH_WAIT_SECONDS))
until body="$(curl -fsS --max-time 5 "https://$DOMAIN/health" 2>/dev/null)" && [[ "$body" == *'"ok"'* ]]; do
  if ((SECONDS >= deadline)); then
    echo "vm-start: the VM is running but /health is not ok yet: ssh in and run 'docker ps'" >&2
    echo "vm-start: (it is still billing; run scripts/vm-stop.sh when done)" >&2
    exit 1
  fi
  sleep 10
done
echo "vm-start: up: https://$DOMAIN/  (run scripts/vm-stop.sh when you are done)"
