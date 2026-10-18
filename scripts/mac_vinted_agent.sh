#!/usr/bin/env bash
# Run the local-only Vinted checkout agent on the buyer's Mac.
# It does not open an SSH tunnel itself and it never presses Pay.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${MAC_AGENT_ENV:-${SCRIPT_DIR}/mac_proxy.env}"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  source "$ENV_FILE"
  set +a
fi

if [[ -z "${MAC_AGENT_SECRET:-}" ]]; then
  echo "MAC_AGENT_SECRET is missing in $ENV_FILE"
  exit 1
fi

PYTHON_BIN="${MAC_AGENT_PYTHON:-}"
if [[ -z "$PYTHON_BIN" && -x "${REPO_ROOT}/.venv/bin/python" ]]; then
  PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
fi
PYTHON_BIN="${PYTHON_BIN:-python3}"

cd "$REPO_ROOT"
exec "$PYTHON_BIN" -m checkout.mac_agent
