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
# Керування:
#   ./scripts/mac_home_proxy.sh status
#   ./scripts/mac_home_proxy.sh stop      # зупинити тунель (gost+ssh; LaunchAgent unload)
#   ./scripts/mac_home_proxy.sh start     # знову підняти (LaunchAgent або foreground)
#   ./scripts/mac_home_proxy.sh restart
#
# Автозапуск при логіні в macOS:
#   ./scripts/mac_home_proxy.sh install-launchagent
# Логи: ~/Library/Logs/mac_home_proxy.log
#
# Зупинити LaunchAgent назавжди:
#   ./scripts/mac_home_proxy.sh uninstall-launchagent

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${MAC_PROXY_ENV:-${SCRIPT_DIR}/mac_proxy.env}"
PLIST_LABEL="com.marketplace.mac-home-proxy"
PLIST_PATH="${HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist"
LOG_PATH="${HOME}/Library/Logs/mac_home_proxy.log"
PID_FILE="${HOME}/Library/Logs/mac_home_proxy.pid"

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
case "$cmd" in
  install-launchagent|uninstall-launchagent|stop|start|restart|status|-h|--help)
    ;;
  *)
    load_env
    ;;
esac

REMOTE="${REMOTE:-}"
LOCAL_PORT="${LOCAL_PORT:-8080}"
REMOTE_PORT="${REMOTE_PORT:-18080}"
# Optional second reverse tunnel for checkout/mac_agent.py. Empty values keep
# the existing proxy-only setup unchanged.
AGENT_LOCAL_PORT="${AGENT_LOCAL_PORT:-}"
AGENT_REMOTE_PORT="${AGENT_REMOTE_PORT:-}"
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
  echo "  $0 [user@ua-server]     # foreground tunnel loop"
  echo "  $0 status"
  echo "  $0 stop                 # stop gost/ssh (+ unload LaunchAgent if present)"
  echo "  $0 start                # start again (LaunchAgent or foreground)"
  echo "  $0 restart"
  echo "  $0 install-launchagent"
  echo "  $0 uninstall-launchagent"
  echo ""
  echo "Env file: $ENV_FILE (see mac_proxy.env.example)"
  echo "  REMOTE=user@host"
  echo "  SSH_PASSWORD=...   # optional; better use ssh key"
  echo "  LOCAL_PORT=8080 REMOTE_PORT=18080 RETRY_SECONDS=15"
  echo "  Optional agent: AGENT_LOCAL_PORT=43128 AGENT_REMOTE_PORT=43128"
  echo "  CAFFEINATE=1"
}

_gui_domain() {
  echo "gui/$(id -u)"
}

launchagent_loaded() {
  launchctl print "$(_gui_domain)/${PLIST_LABEL}" >/dev/null 2>&1
}

_pids_matching() {
  pgrep -f "$1" 2>/dev/null || true
}

status_bridge() {
  load_env
  local la="no" gost_pids ssh_pids
  if [[ -f "$PLIST_PATH" ]]; then
    if launchagent_loaded; then
      la="loaded"
    else
      la="installed-but-unloaded"
    fi
  fi
  gost_pids="$(_pids_matching "gost -L http://127.0.0.1:${LOCAL_PORT}")"
  ssh_pids="$(_pids_matching "ssh .* -R 127.0.0.1:${REMOTE_PORT}:")"
  echo "LaunchAgent: ${la} (${PLIST_LABEL})"
  echo "LOCAL_PORT=${LOCAL_PORT}  REMOTE_PORT=${REMOTE_PORT}  REMOTE=${REMOTE:-?}"
  if [[ -n "$AGENT_LOCAL_PORT" || -n "$AGENT_REMOTE_PORT" ]]; then
    echo "AGENT_LOCAL_PORT=${AGENT_LOCAL_PORT:-?}  AGENT_REMOTE_PORT=${AGENT_REMOTE_PORT:-?}"
  fi
  if [[ -n "$gost_pids" ]]; then
    echo "gost: running (pid ${gost_pids})"
  else
    echo "gost: stopped"
  fi
  if [[ -n "$ssh_pids" ]]; then
    echo "ssh reverse: running (pid ${ssh_pids})"
  else
    echo "ssh reverse: stopped"
  fi
  if [[ -n "$gost_pids" && -n "$ssh_pids" ]]; then
    echo "Overall: UP — server should see VINTED_HTTP_PROXY=http://127.0.0.1:${REMOTE_PORT}"
    return 0
  fi
  echo "Overall: DOWN — bot will use the manually uploaded Vinted proxy pool"
  return 1
}

stop_bridge() {
  load_env
  echo "Stopping Mac→UA proxy bridge…"

  # Тимчасово зняти LaunchAgent (plist лишається — start знову підхопить)
  if [[ -f "$PLIST_PATH" ]] && launchagent_loaded; then
    launchctl bootout "$(_gui_domain)/${PLIST_LABEL}" 2>/dev/null || true
    echo "LaunchAgent unloaded (plist kept for start)."
  fi

  local p
  for p in $(_pids_matching "ssh .* -R 127.0.0.1:${REMOTE_PORT}:"); do
    kill "$p" 2>/dev/null || true
  done
  for p in $(_pids_matching "mac_home_proxy.sh"); do
    if [[ "$p" != "$$" && "$p" != "$PPID" ]]; then
      kill "$p" 2>/dev/null || true
    fi
  done
  for p in $(_pids_matching "gost -L http://127.0.0.1:${LOCAL_PORT}"); do
    kill "$p" 2>/dev/null || true
  done
  for p in $(_pids_matching "caffeinate -i .*mac_home_proxy"); do
    kill "$p" 2>/dev/null || true
  done

  sleep 0.5
  for p in $(_pids_matching "ssh .* -R 127.0.0.1:${REMOTE_PORT}:") \
           $(_pids_matching "gost -L http://127.0.0.1:${LOCAL_PORT}"); do
    kill -9 "$p" 2>/dev/null || true
  done

  rm -f "$PID_FILE"
  echo "Stopped. Bot can keep running on the manually uploaded Vinted proxy pool."
  status_bridge || true
}

start_bridge() {
  load_env
  if [[ -z "${REMOTE:-}" ]]; then
    echo "Set REMOTE in $ENV_FILE first."
    exit 1
  fi

  local g s
  g="$(_pids_matching "gost -L http://127.0.0.1:${LOCAL_PORT}")"
  s="$(_pids_matching "ssh .* -R 127.0.0.1:${REMOTE_PORT}:")"
  if [[ -n "$g" && -n "$s" ]]; then
    echo "Already running."
    status_bridge
    return 0
  fi

  if [[ -f "$PLIST_PATH" ]]; then
    echo "Starting via LaunchAgent…"
    launchctl bootstrap "$(_gui_domain)" "$PLIST_PATH" 2>/dev/null || true
    launchctl enable "$(_gui_domain)/${PLIST_LABEL}" 2>/dev/null || true
    launchctl kickstart -k "$(_gui_domain)/${PLIST_LABEL}" 2>/dev/null \
      || launchctl start "$PLIST_LABEL" 2>/dev/null || true
    sleep 1.5
    status_bridge || true
    echo "Logs: $LOG_PATH"
    return 0
  fi

  echo "No LaunchAgent — starting foreground (Ctrl+C to stop)."
  echo "For background: $0 install-launchagent"
  exec "$0" "$REMOTE"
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
  launchctl bootout "$(_gui_domain)/${PLIST_LABEL}" 2>/dev/null || true
  launchctl bootstrap "$(_gui_domain)" "$PLIST_PATH"
  launchctl enable "$(_gui_domain)/${PLIST_LABEL}" 2>/dev/null || true
  launchctl kickstart -k "$(_gui_domain)/${PLIST_LABEL}" 2>/dev/null || launchctl start "$PLIST_LABEL"
  echo "Installed LaunchAgent: $PLIST_PATH"
  echo "Logs: $LOG_PATH"
  echo "Stop temporarily: $0 stop"
  echo "Start again:      $0 start"
  echo "Remove forever:   $0 uninstall-launchagent"
}

uninstall_launchagent() {
  stop_bridge 2>/dev/null || true
  launchctl bootout "$(_gui_domain)/${PLIST_LABEL}" 2>/dev/null || true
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
if [[ "${1:-}" == "stop" ]]; then
  stop_bridge
  exit 0
fi
if [[ "${1:-}" == "start" ]]; then
  start_bridge
  exit 0
fi
if [[ "${1:-}" == "restart" ]]; then
  stop_bridge
  sleep 1
  start_bridge
  exit 0
fi
if [[ "${1:-}" == "status" ]]; then
  status_bridge
  exit $?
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
  echo "$$" >"$PID_FILE" 2>/dev/null || true
  sleep 0.4
  if ! kill -0 "$GOST_PID" 2>/dev/null; then
    echo "gost failed to start"
    exit 1
  fi
}

run_bridge_loop() {
  if [[ -n "$AGENT_LOCAL_PORT" || -n "$AGENT_REMOTE_PORT" ]]; then
    if [[ -z "$AGENT_LOCAL_PORT" || -z "$AGENT_REMOTE_PORT" ]]; then
      echo "Set both AGENT_LOCAL_PORT and AGENT_REMOTE_PORT, or leave both empty."
      exit 1
    fi
  fi

  local tunnel_args=( -R "127.0.0.1:${REMOTE_PORT}:127.0.0.1:${LOCAL_PORT}" )
  if [[ -n "$AGENT_LOCAL_PORT" ]]; then
    tunnel_args+=( -R "127.0.0.1:${AGENT_REMOTE_PORT}:127.0.0.1:${AGENT_LOCAL_PORT}" )
  fi
  echo "SSH reverse tunnel → ${REMOTE}  remote:127.0.0.1:${REMOTE_PORT} → local:${LOCAL_PORT}"
  echo "Server .env: VINTED_HTTP_PROXY=http://127.0.0.1:${REMOTE_PORT}"
  if [[ -n "$AGENT_LOCAL_PORT" ]]; then
    echo "Mac checkout agent → remote:127.0.0.1:${AGENT_REMOTE_PORT} → local:${AGENT_LOCAL_PORT}"
  fi
  echo "Reconnect every ${RETRY_SECONDS}s on drop. Ctrl+C to stop — or: $0 stop"
  echo

  while true; do
    ensure_gost
    echo "$(date '+%F %T') Connecting SSH…"
    set +e
    ssh_with_auth "${SSH_OPTS[@]}" "${tunnel_args[@]}" "$REMOTE"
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
