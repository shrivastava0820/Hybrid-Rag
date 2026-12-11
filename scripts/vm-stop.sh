#!/usr/bin/env bash
# Deallocate the Azure VM so it stops billing for compute.
#
#   scripts/vm-stop.sh
#
# Uses `az vm deallocate`, not `az vm stop`: a VM that is only "stopped" still
# holds its hardware and is billed as if running. The OS disk, data and the
# public IP/DNS name are kept (and keep billing; see docs/DEPLOY.md > Cost).
# Never deletes anything. Needs the Azure CLI, logged in (`az login`).
set -euo pipefail

RG="${AZURE_RESOURCE_GROUP:-hybrid-rag-rg}"
VM="${AZURE_VM_NAME:-hybrid-rag-vm}"

command -v az >/dev/null || { echo "vm-stop: install the Azure CLI first" >&2; exit 1; }

power_state() {
  az vm get-instance-view -g "$RG" -n "$VM" \
    --query "instanceView.statuses[?starts_with(code, 'PowerState/')].code | [0]" -o tsv | tr -d '\r'
}

state="$(power_state)"
if [[ "$state" == "PowerState/deallocated" ]]; then
  echo "vm-stop: $VM is already deallocated"
  exit 0
fi
echo "vm-stop: $VM is ${state#PowerState/}; deallocating (containers shut down cleanly with the OS)"
az vm deallocate -g "$RG" -n "$VM" -o none
state="$(power_state)"
[[ "$state" == "PowerState/deallocated" ]] || { echo "vm-stop: unexpected state $state" >&2; exit 1; }
echo "vm-stop: $VM is deallocated; compute billing stopped"
