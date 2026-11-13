#!/usr/bin/env bash
# LaunchAgent for the local Vinted checkout agent: starts at login, restarts after a crash,
# keeps the Mac awake on AC power (caffeinate -s). The SSH tunnel has its own LaunchAgent:
#   ./scripts/mac_home_proxy.sh install-launchagent
#
# Usage:  scripts/install_launchd.sh [install|uninstall|start|stop|status] [--dry-run]
#   install    write the plist, load it, wait for /health, show the Pay mode
#   uninstall  unload and remove the plist
#   stop       unload (the plist stays): use this before running the agent by hand with flags
#   start      load again
#   status     loaded or not, /health, Pay mode from the log
#   --dry-run  print what would happen; nothing is written and launchctl is never called
#
# Pay is never enabled here: install refuses if the env file turns MAC_AGENT_ALLOW_PAY on
# or MAC_AGENT_PAY_DRY off, and the plist sets neither.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${MAC_AGENT_ENV:-${SCRIPT_DIR}/mac_proxy.env}"
LABEL="com.marketplace.mac-vinted-agent"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
TUNNEL_PLIST="${HOME}/Library/LaunchAgents/com.marketplace.mac-home-proxy.plist"
TEMPLATE="${SCRIPT_DIR}/launchd/${LABEL}.plist.template"
LOG_PATH="${HOME}/Library/Logs/mac_vinted_agent.log"
DOMAIN="gui/$(id -u)"

ACTION="${1:-}"
DRY=0
for arg in "$@"; do
  [[ "$arg" == "--dry-run" ]] && DRY=1
done

usage() {
  sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

run() {
  if [[ "$DRY" == "1" ]]; then
    echo "+ $*"
  else
    "$@"
  fi
}

env_value() {
  # value of KEY= from the env file (last assignment wins; quotes and "export" stripped); empty if none
  [[ -f "$ENV_FILE" ]] || return 0
  grep -E "^[[:space:]]*(export[[:space:]]+)?$1=" "$ENV_FILE" 2>/dev/null | tail -1 \
    | sed -E "s/^[[:space:]]*(export[[:space:]]+)?$1=//; s/^[\"']//; s/[\"'][[:space:]]*$//; s/[[:space:]]+#.*$//" || true
}

port() {
  local p
  p="$(env_value MAC_AGENT_PORT)"
  echo "${p:-43128}"
}

check_env() {
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "Немає $ENV_FILE (скопіюйте scripts/mac_proxy.env.example і задайте MAC_AGENT_SECRET)." >&2
    exit 1
  fi
  if [[ -z "$(env_value MAC_AGENT_SECRET)" ]]; then
    echo "MAC_AGENT_SECRET порожній або відсутній у $ENV_FILE." >&2
    exit 1
  fi
  local allow dry
  allow="$(env_value MAC_AGENT_ALLOW_PAY | tr '[:upper:]' '[:lower:]')"
  dry="$(env_value MAC_AGENT_PAY_DRY | tr '[:upper:]' '[:lower:]')"
  if [[ "$allow" == "1" || "$allow" == "true" || "$allow" == "yes" ]]; then
    echo "ВІДМОВА: $ENV_FILE вмикає MAC_AGENT_ALLOW_PAY. Автозапуск з увімкненою оплатою не встановлюється." >&2
    echo "Приберіть цей рядок (прапори оплати задають лише вручну, на час тесту)." >&2
    exit 1
  fi
  if [[ "$dry" == "0" || "$dry" == "false" || "$dry" == "no" ]]; then
    echo "ВІДМОВА: $ENV_FILE вимикає MAC_AGENT_PAY_DRY. Автозапуск з реальним кліком Pay не встановлюється." >&2
    echo "Приберіть цей рядок (прапори оплати задають лише вручну, на час тесту)." >&2
    exit 1
  fi
}

esc_xml() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
esc_sed() { printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'; }

render() {
  local repo log envf
  repo="$(esc_sed "$(esc_xml "$REPO_ROOT")")"
  log="$(esc_sed "$(esc_xml "$LOG_PATH")")"
  envf="$(esc_sed "$(esc_xml "$ENV_FILE")")"
  sed -e "s|__REPO__|${repo}|g" -e "s|__LOG__|${log}|g" -e "s|__ENV_FILE__|${envf}|g" "$TEMPLATE"
}

lint_plist() {
  if command -v plutil >/dev/null 2>&1; then
    plutil -lint "$1" >/dev/null
  else
    python3 -c 'import plistlib,sys;plistlib.load(open(sys.argv[1],"rb"))' "$1"
  fi
}

health_ok() {
  curl -s -m 2 "http://127.0.0.1:$(port)/health" 2>/dev/null | grep -q '"service"'
}

pay_banner() {
  [[ -f "$LOG_PATH" ]] && grep -a '^\[pay\] ALLOW_PAY=' "$LOG_PATH" | tail -1 || true
}

loaded() {
  launchctl print "${DOMAIN}/${LABEL}" >/dev/null 2>&1
}

do_install() {
  check_env
  [[ -f "$TEMPLATE" ]] || { echo "Немає шаблону $TEMPLATE" >&2; exit 1; }
  if [[ ! -x "${REPO_ROOT}/.venv/bin/python" && -z "$(env_value MAC_AGENT_PYTHON)" ]]; then
    echo "Увага: немає ${REPO_ROOT}/.venv/bin/python й MAC_AGENT_PYTHON; агент спробує python3 з PATH LaunchAgent." >&2
  fi
  if [[ -z "$(env_value AGENT_LOCAL_PORT)" || -z "$(env_value AGENT_REMOTE_PORT)" ]]; then
    echo "Увага: у $ENV_FILE не задано AGENT_LOCAL_PORT і AGENT_REMOTE_PORT: тунель не пробросить агента на сервер." >&2
  fi
  local tmp
  tmp="$(mktemp)"
  render >"$tmp"
  lint_plist "$tmp"
  if [[ "$DRY" == "1" ]]; then
    echo "# plist, який було б записано в $PLIST:"
    cat "$tmp"
    rm -f "$tmp"
  else
    mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG_PATH")"
    mv "$tmp" "$PLIST"
    chmod 644 "$PLIST"
  fi
  run launchctl bootout "${DOMAIN}/${LABEL}" 2>/dev/null || true
  run launchctl bootstrap "$DOMAIN" "$PLIST"
  run launchctl enable "${DOMAIN}/${LABEL}"
  run launchctl kickstart -k "${DOMAIN}/${LABEL}"
  if [[ "$DRY" == "1" ]]; then
    return 0
  fi
  local waited=0 limit="${MAC_AGENT_HEALTH_WAIT_S:-40}"
  while (( waited < limit )); do
    if health_ok; then
      echo "Агент відповідає на /health (порт $(port))."
      local banner
      banner="$(pay_banner)"
      echo "Режим оплати з логу: ${banner:-невідомо (рядка [pay] у логу ще немає)}"
      break
    fi
    sleep 1
    waited=$((waited + 1))
  done
  if (( waited >= limit )); then
    echo "Агент не відповів на /health за ${limit} с. Дивіться лог: $LOG_PATH" >&2
  fi
  if [[ -f "$TUNNEL_PLIST" ]]; then
    echo "Тунель уже має свій LaunchAgent (com.marketplace.mac-home-proxy)."
  else
    echo "Тунель ще не в автозапуску. Увімкніть його окремо: ./scripts/mac_home_proxy.sh install-launchagent"
  fi
  echo "Лог агента: $LOG_PATH"
  echo "Для ручного запуску з прапорами спершу: scripts/install_launchd.sh stop"
}

do_uninstall() {
  run launchctl bootout "${DOMAIN}/${LABEL}" 2>/dev/null || true
  run rm -f "$PLIST"
  echo "LaunchAgent ${LABEL} видалено (тунель не чіпали)."
}

do_stop() {
  run launchctl bootout "${DOMAIN}/${LABEL}" 2>/dev/null || true
  echo "LaunchAgent вивантажено, plist лишається. Знову: scripts/install_launchd.sh start"
}

do_start() {
  [[ "$DRY" == "1" || -f "$PLIST" ]] || { echo "Немає $PLIST: спершу install." >&2; exit 1; }
  if [[ "$DRY" != "1" ]] && loaded; then
    echo "Сервіс уже завантажений: перезапуск."
  elif ! run launchctl bootstrap "$DOMAIN" "$PLIST"; then
    echo "launchctl bootstrap не вдався: сервіс не завантажено (причина вище)." >&2
    exit 1
  fi
  run launchctl enable "${DOMAIN}/${LABEL}"
  if ! run launchctl kickstart -k "${DOMAIN}/${LABEL}"; then
    echo "launchctl kickstart не вдався." >&2
    exit 1
  fi
}

do_status() {
  if [[ -f "$PLIST" ]]; then
    if loaded; then echo "LaunchAgent: завантажено (${LABEL})"; else echo "LaunchAgent: встановлено, але не завантажено"; fi
  else
    echo "LaunchAgent: не встановлено"
  fi
  if health_ok; then echo "/health: відповідає (порт $(port))"; else echo "/health: не відповідає (порт $(port))"; fi
  local banner
  banner="$(pay_banner)"
  echo "Режим оплати з логу: ${banner:-невідомо}"
  if [[ -f "$TUNNEL_PLIST" ]]; then echo "Тунель: LaunchAgent встановлено"; else echo "Тунель: LaunchAgent не встановлено"; fi
}

case "$ACTION" in
  install) do_install ;;
  uninstall) do_uninstall ;;
  stop) do_stop ;;
  start) do_start ;;
  status) do_status ;;
  -h|--help) usage ;;
  *) usage >&2; exit 2 ;;
esac
