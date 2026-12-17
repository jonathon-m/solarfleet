#!/usr/bin/env bash
set -euo pipefail
mkdir -p /data /etc/solfleet
if [[ -f /data/options.json ]]; then
  python -m solfleet.ha_options /data/options.json /etc/solfleet/orchestrator.yaml
fi
if [[ ! -f /etc/solfleet/orchestrator.yaml ]]; then
  echo "No orchestrator config. Home Assistant writes one from the add-on options." >&2
  exit 1
fi
exec python -m solfleet serve --config /etc/solfleet/orchestrator.yaml --host 0.0.0.0 --port 8741
