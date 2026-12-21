#!/bin/sh
set -eu

# install_ibc_config_helper.py installs the base systemd unit and pins the IBC
# launcher. This helper installs the final foreground supervisor that systemd
# uses for configured Gateway sessions.

RUNNER="/usr/local/bin/poma-run-ib-gateway"
ENGINE="/usr/local/bin/poma-ibc-gateway-engine"
UNIT="/etc/systemd/system/ibgateway.service"
DIAG="/usr/local/bin/poma-diagnose-ibgateway"

if [ ! -f "${UNIT}" ]; then
  echo "Missing ${UNIT}." >&2
  echo "Run 'sudo python3 ops/scripts/install_ibc_config_helper.py' before this script." >&2
  exit 1
fi

cat >"${RUNNER}" <<'RUNNER'
#!/usr/bin/env bash
set -euo pipefail

export HOME="/home/poma"
export DISPLAY="${DISPLAY:-:99}"
export IB_GATEWAY_DIR="${IB_GATEWAY_DIR:-/opt/ibgateway}"
export IBC_DIR="${IBC_DIR:-/opt/ibc}"
export IB_GATEWAY_VNC_PORT="${IB_GATEWAY_VNC_PORT:-5900}"
export TWS_SETTINGS_PATH="${TWS_SETTINGS_PATH:-/home/poma/Jts}"
export IB_GATEWAY_RUNTIME_DIR="${IB_GATEWAY_RUNTIME_DIR:-/run/poma-ibgateway}"
export IB_GATEWAY_LOG_DIR="${IB_GATEWAY_LOG_DIR:-/var/log/poma/ibgateway}"

mkdir -p "${HOME}/Jts" "${HOME}/ibc/logs" "${IB_GATEWAY_RUNTIME_DIR}" "${IB_GATEWAY_LOG_DIR}"

require_command() {
  local command="$1"
  if ! command -v "${command}" >/dev/null 2>&1; then
    echo "Missing required command: ${command}. Run IB Gateway Ops to repair the VM bootstrap." >&2
    exit 127
  fi
}

cleanup() {
  jobs -p | xargs -r kill || true
}
trap cleanup EXIT

require_command Xvfb
require_command fluxbox
require_command java
require_command x11vnc

Xvfb "${DISPLAY}" -screen 0 1280x1024x24 -nolisten tcp >"${IB_GATEWAY_LOG_DIR}/xvfb.log" 2>&1 &
sleep 2
fluxbox >"${IB_GATEWAY_LOG_DIR}/fluxbox.log" 2>&1 &
x11vnc \
  -display "${DISPLAY}" \
  -localhost \
  -forever \
  -shared \
  -nopw \
  -rfbport "${IB_GATEWAY_VNC_PORT}" \
  >"${IB_GATEWAY_LOG_DIR}/x11vnc.log" 2>&1 &

if [ -s "${HOME}/ibc/config.ini" ]; then
  exec /usr/local/bin/poma-ibc-gateway-engine
fi

gateway_executable="$(find "${IB_GATEWAY_DIR}" -type f -name ibgateway -perm -111 2>/dev/null | sort -V | tail -n1 || true)"
if [ -z "${gateway_executable}" ]; then
  echo "Unable to find an executable IB Gateway binary under ${IB_GATEWAY_DIR}." >&2
  echo "Run IB Gateway Ops to repair the VM bootstrap and install IB Gateway." >&2
  exit 127
fi

echo "IBC config is not present yet; starting raw IB Gateway only for first-time bootstrap/recovery." >&2
exec "${gateway_executable}"
RUNNER

cat >"${ENGINE}" <<'ENGINE'
#!/usr/bin/env bash
set -euo pipefail

HOME="${HOME:-/home/poma}"
IBC_DIR="${IBC_DIR:-/opt/ibc}"
LOG_DIR="${IB_GATEWAY_LOG_DIR:-/var/log/poma/ibgateway}"
CONFIG="${HOME}/ibc/config.ini"
LAUNCHER="${IBC_DIR}/gatewaystart.sh"
WRAPPER_LOG="${LOG_DIR}/gatewaystart-wrapper.log"
HOLD_SECONDS="${IB_GATEWAY_ENGINE_STARTUP_HOLD_SECONDS:-360}"
API_PORT="${IB_GATEWAY_API_PORT:-7497}"
LOGIN_DIALOG_DISPLAY_TIMEOUT="${IBC_LOGIN_DIALOG_DISPLAY_TIMEOUT_SECONDS:-240}"

log() {
  mkdir -p "${LOG_DIR}"
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >>"${WRAPPER_LOG}"
}

set_ini() {
  local key="$1"
  local value="$2"
  local tmp
  tmp="$(mktemp)"
  awk -v key="${key}" -v value="${value}" '
    BEGIN { done = 0 }
    index($0, key "=") == 1 { print key "=" value; done = 1; next }
    { print }
    END { if (!done) print key "=" value }
  ' "${CONFIG}" >"${tmp}"
  cat "${tmp}" >"${CONFIG}"
  rm -f "${tmp}"
}

ensure_runtime_config() {
  set_ini LoginDialogDisplayTimeout "${LOGIN_DIALOG_DISPLAY_TIMEOUT}"
  set_ini AutoRestartTime "11:45 PM"
  log "Pinned IBC LoginDialogDisplayTimeout=${LOGIN_DIALOG_DISPLAY_TIMEOUT} before Gateway launch."
}

api_port_open() {
  nc -z 127.0.0.1 "${API_PORT}" >/dev/null 2>&1
}

gateway_alive() {
  pgrep -u "$(id -u)" -f 'ibcalpha\.ibc\.IbcGateway|/ibgateway($|[[:space:]])' >/dev/null 2>&1
}

# Preserve login diagnostics across automatic recovery restarts.
if [ ! -s "${CONFIG}" ]; then
  log "IBC config missing at ${CONFIG}; refusing raw Gateway fallback."
  exit 127
fi
if [ ! -x "${LAUNCHER}" ]; then
  log "IBC launcher missing or not executable at ${LAUNCHER}; refusing raw Gateway fallback."
  exit 127
fi
ensure_runtime_config

log "Starting IBC gatewaystart.sh -inline for IB Gateway/TWS API on port ${API_PORT}."
# Component tracing may contain personal information. Keep ALL launcher output
# in a private directory outside the normal diagnostics paths.
if [ -d "${HOME}/ibc/private-dialog-logs" ]; then
  export POMA_IBC_LOG_PATH="${HOME}/ibc/private-dialog-logs"
  umask 077
  LAUNCH_OUTPUT="${POMA_IBC_LOG_PATH}/launcher-output.log"
  if [ -f "${POMA_IBC_LOG_PATH}/trace-next-launch" ]; then
    # Both overrides must be present before enabling any trace mode.
    grep -Fq 'LOG_PATH="${POMA_IBC_LOG_PATH:-/home/poma/ibc/logs}"' "${LAUNCHER}" || exit 1
    grep -Fq 'IBC_INI="${POMA_IBC_INI:-/home/poma/ibc/config.ini}"' "${LAUNCHER}" || exit 1
    rm -f "${POMA_IBC_LOG_PATH}/trace-next-launch"
    export POMA_IBC_INI="${POMA_IBC_LOG_PATH}/trace.ini"
    # Fail closed rather than start with a trace config in the ordinary log path.
    if [ ! -s "${POMA_IBC_INI}" ]; then
      exit 1
    fi
  else
    rm -f "${POMA_IBC_LOG_PATH}/trace.ini"
  fi
  : >"${POMA_IBC_LOG_PATH}/launch-started"
  : >"${LAUNCH_OUTPUT}"
else
  LAUNCH_OUTPUT="${WRAPPER_LOG}"
fi
(cd "${IBC_DIR}" && bash "${LAUNCHER}" -inline >>"${LAUNCH_OUTPUT}" 2>&1) &
launcher_pid="$!"
deadline=$((SECONDS + HOLD_SECONDS))

while [ "${SECONDS}" -lt "${deadline}" ]; do
  if api_port_open || gateway_alive; then
    log "Real Gateway process or API listener detected; keeping systemd foreground engine alive."
    break
  fi
  if ! kill -0 "${launcher_pid}" >/dev/null 2>&1; then
    wait "${launcher_pid}" || launcher_status="$?"
    log "gatewaystart.sh exited before Java/Gateway stayed alive; status=${launcher_status:-0}; keeping engine active for diagnostics."
    break
  fi
  sleep 2
done

while true; do
  if api_port_open || gateway_alive || [ "${SECONDS}" -lt "${deadline}" ]; then
    sleep 2
    continue
  fi
  log "Gateway process/API listener absent after startup hold deadline; exiting for systemd restart."
  exit 1
done
ENGINE

chmod 755 "${RUNNER}" "${ENGINE}"

if ! grep -q 'ExecStart=/usr/local/bin/poma-run-ib-gateway' "${UNIT}"; then
  echo "${UNIT} does not point systemd at ${RUNNER}." >&2
  exit 1
fi

if [ ! -x "${DIAG}" ]; then
  echo "Missing ${DIAG}." >&2
  exit 1
fi

if ! grep -q '_STARTUP_GRACE_STAGES' "${DIAG}" || \
   ! grep -q '_STARTUP_LOG_NOISY_STAGES' "${DIAG}" || \
   ! grep -q 'poma-ibc-gateway-engine' "${DIAG}"; then
  echo "${DIAG} is missing required IBC startup-stage diagnostics." >&2
  exit 1
fi

systemctl daemon-reload
if [ "${POMA_GATEWAY_DEFER_START:-0}" = 1 ]; then
  systemctl enable ibgateway
else
  systemctl enable --now ibgateway
fi

