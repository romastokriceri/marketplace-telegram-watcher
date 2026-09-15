#!/usr/bin/env bash
# Home residential proxy (Mac DE) → UA bot via SSH reverse tunnel.
#
# На Mac (з цього репо):
#   chmod +x scripts/mac_home_proxy.sh
#   ./scripts/mac_home_proxy.sh user@YOUR_UA_SERVER
#
# На сервері в .env:
#   VINTED_HTTP_PROXY=http://127.0.0.1:18080
# потім рестарт бота.
#
# Працює лише поки цей скрипт запущений і Mac онлайн.

set -euo pipefail

REMOTE="${1:-}"
LOCAL_PORT="${LOCAL_PORT:-8080}"
REMOTE_PORT="${REMOTE_PORT:-18080}"

if [[ -z "$REMOTE" ]]; then
  echo "Usage: $0 user@ua-server"
  echo "Env: LOCAL_PORT=8080 REMOTE_PORT=18080"
  exit 1
fi

if ! command -v gost >/dev/null 2>&1; then
  echo "Install gost first:"
  echo "  brew install gost"
  echo "or: https://github.com/go-gost/gost/releases"
  exit 1
fi

cleanup() {
  [[ -n "${GOST_PID:-}" ]] && kill "$GOST_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "Starting local HTTP proxy on 127.0.0.1:${LOCAL_PORT} …"
gost -L "http://127.0.0.1:${LOCAL_PORT}" &
GOST_PID=$!
sleep 0.5

echo "SSH reverse tunnel → ${REMOTE}:127.0.0.1:${REMOTE_PORT}"
echo "On server set: VINTED_HTTP_PROXY=http://127.0.0.1:${REMOTE_PORT}"
echo "Ctrl+C to stop."
echo

# -N: no shell; -R bind only on remote localhost (safer)
exec ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
  -R "127.0.0.1:${REMOTE_PORT}:127.0.0.1:${LOCAL_PORT}" \
  "$REMOTE"
