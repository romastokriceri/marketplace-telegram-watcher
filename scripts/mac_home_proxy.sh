#!/usr/bin/env bash
# Home residential proxy (Mac DE) → UA bot via SSH reverse tunnel.
#
# Авто-reconnect якщо SSH/міст впав; пароль можна заздалегідь у env-файлі.
# Опційно тримає Mac від idle-sleep (caffeinate).
#
# --- Швидкий старт ---
#   cp scripts/mac_proxy.env.example scripts/mac_proxy.env
#   # заповни REMOTE= і SSH_PASSWORD= (або налаштуй ssh-ключ — краще)
#   chmod 600 scripts/mac_proxy.env
#   chmod +x scripts/mac_home_proxy.sh
#   ./scripts/mac_home_proxy.sh
#
# На сервері (.env):
#   VINTED_HTTP_PROXY=http://127.0.0.1:18080
#
# Автозапуск при логіні в macOS:
#   ./scripts/mac_home_proxy.sh install-launchagent
# Логи: ~/Library/Logs/mac_home_proxy.log
#
# Зупинити LaunchAgent:
#   ./scripts/mac_home_proxy.sh uninstall-launchagent

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${MAC_PROXY_ENV:-${SCRIPT_DIR}/mac_proxy.env}"
PLIST_LABEL="com.marketplace.mac-home-proxy"
PLIST_PATH="${HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist"
LOG_PATH="${HOME}/Library/Logs/mac_home_proxy.log"

load_env() {
  if [[ -f "$ENV_FILE" ]]; then
    # shellcheck disable=SC1090
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
    echo "Loaded env: $ENV_FILE"
  fi
}

cmd="${1:-}"
if [[ "$cmd" == "install-launchagent" || "$cmd" == "uninstall-launchagent" ]]; then
  :
else
  load_env
fi

REMOTE="${REMOTE:-${1:-}}"
LOCAL_PORT="${LOCAL_PORT:-8080}"
REMOTE_PORT="${REMOTE_PORT:-18080}"
RETRY_SECONDS="${RETRY_SECONDS:-15}"
SSH_PASSWORD="${SSH_PASSWORD:-}"
# 1 = caffeinate -i (не засинати від idle, поки скрипт живий)
CAFFEINATE="${CAFFEINATE:-1}"
SSH_OPTS=(
  -N
  -o ExitOnForwardFailure=yes
  -o ServerAliveInterval=20
  -o ServerAliveCountMax=3
  -o ConnectTimeout=20
  -o StrictHostKeyChecking=accept-new
)

usage() {
  echo "Usage:"
  echo "  $0 [user@ua-server]"
  echo "  $0 install-launchagent"
  echo "  $0 uninstall-launchagent"
  echo ""
  echo "Env file: $ENV_FILE (see mac_proxy.env.example)"
  echo "  REMOTE=user@host"
  echo "  SSH_PASSWORD=...   # optional; better use ssh key"
  echo "  LOCAL_PORT=8080 REMOTE_PORT=18080 RETRY_SECONDS=15"
  echo "  CAFFEINATE=1"
}

install_launchagent() {
  load_env
  if [[ -z "${REMOTE:-}" ]]; then
    echo "Set REMOTE in $ENV_FILE first (cp scripts/mac_proxy.env.example …)."
    exit 1
  fi
  mkdir -p "$(dirname "$PLIST_PATH")" "$(dirname "$LOG_PATH")"
  local bash_path
  bash_path="$(command -v bash)"
  cat >"$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${bash_path}</string>
    <string>${SCRIPT_DIR}/mac_home_proxy.sh</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${REPO_ROOT}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>20</integer>
  <key>StandardOutPath</key>
  <string>${LOG_PATH}</string>
  <key>StandardErrorPath</key>
  <string>${LOG_PATH}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>MAC_PROXY_ENV</key>
    <string>${ENV_FILE}</string>
  </dict>
</dict>
</plist>
EOF
  launchctl bootout "gui/$(id -u)/${PLIST_LABEL}" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"
  launchctl enable "gui/$(id -u)/${PLIST_LABEL}" 2>/dev/null || true
  launchctl kickstart -k "gui/$(id -u)/${PLIST_LABEL}" 2>/dev/null || launchctl start "$PLIST_LABEL"
  echo "Installed LaunchAgent: $PLIST_PATH"
  echo "Logs: $LOG_PATH"
  echo "Stop: $0 uninstall-launchagent"
}

uninstall_launchagent() {
  launchctl bootout "gui/$(id -u)/${PLIST_LABEL}" 2>/dev/null || true
  rm -f "$PLIST_PATH"
  echo "Removed LaunchAgent ${PLIST_LABEL}"
}

if [[ "${1:-}" == "install-launchagent" ]]; then
  install_launchagent
  exit 0
fi
if [[ "${1:-}" == "uninstall-launchagent" ]]; then
  uninstall_launchagent
  exit 0
fi
if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi

# Якщо REMOTE передали аргументом — пріоритет над env.
if [[ -n "${1:-}" ]]; then
  REMOTE="$1"
fi

if [[ -z "${REMOTE}" ]]; then
  usage
  exit 1
fi

if ! command -v gost >/dev/null 2>&1; then
  echo "Install gost first:  brew install gost"
  exit 1
fi

ssh_with_auth() {
  if [[ -n "$SSH_PASSWORD" ]]; then
    if command -v sshpass >/dev/null 2>&1; then
      SSHPASS="$SSH_PASSWORD" sshpass -e ssh "$@"
      return $?
    fi
    echo "SSH_PASSWORD set, but sshpass not found."
    echo "  brew install hudochenkov/sshpass/sshpass"
    echo "Or use SSH key: ssh-copy-id $REMOTE"
    exit 1
  fi
  ssh "$@"
}

GOST_PID=""
cleanup() {
  [[ -n "${GOST_PID}" ]] && kill "$GOST_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

ensure_gost() {
  if [[ -n "${GOST_PID}" ]] && kill -0 "$GOST_PID" 2>/dev/null; then
    return 0
  fi
  echo "$(date '+%F %T') Starting gost on 127.0.0.1:${LOCAL_PORT}"
  gost -L "http://127.0.0.1:${LOCAL_PORT}" &
  GOST_PID=$!
  sleep 0.4
  if ! kill -0 "$GOST_PID" 2>/dev/null; then
    echo "gost failed to start"
    exit 1
  fi
}

run_bridge_loop() {
  echo "SSH reverse tunnel → ${REMOTE}  remote:127.0.0.1:${REMOTE_PORT} → local:${LOCAL_PORT}"
  echo "Server .env: VINTED_HTTP_PROXY=http://127.0.0.1:${REMOTE_PORT}"
  echo "Reconnect every ${RETRY_SECONDS}s on drop. Ctrl+C to stop."
  echo

  while true; do
    ensure_gost
    echo "$(date '+%F %T') Connecting SSH…"
    set +e
    ssh_with_auth "${SSH_OPTS[@]}" \
      -R "127.0.0.1:${REMOTE_PORT}:127.0.0.1:${LOCAL_PORT}" \
      "$REMOTE"
    ec=$?
    set +e
    echo "$(date '+%F %T') SSH exited (code ${ec}). Retry in ${RETRY_SECONDS}s…"
    sleep "$RETRY_SECONDS"
  done
}

# Nested under caffeinate so LaunchAgent / manual run both resist idle sleep.
if [[ "$CAFFEINATE" == "1" ]] && command -v caffeinate >/dev/null 2>&1; then
  if [[ "${MAC_PROXY_INNER:-}" != "1" ]]; then
    export MAC_PROXY_INNER=1
    exec caffeinate -i -- "$0" "$@"
  fi
fi

run_bridge_loop
