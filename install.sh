#!/usr/bin/env bash
set -euo pipefail

# One-step installer for Gemini for macOS Local MCP ("本地 MCP").
# Compatible with macOS built-in Bash 3.2 (`set -u` safe) and works with or without `sudo`.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

if [[ "${EUID}" -eq 0 ]]; then
  if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
    REAL_USER="${SUDO_USER}"
  else
    REAL_USER="$(stat -f '%Su' /dev/console)"
  fi
  if [[ -z "${REAL_USER}" || "${REAL_USER}" == "root" ]]; then
    echo "Error: Do not run install.sh as pure root without an active macOS GUI user session." >&2
    exit 1
  fi
  REAL_UID="$(id -u "${REAL_USER}")"
  REAL_GID="$(id -g "${REAL_USER}")"
  REAL_HOME="$(dscl . -read "/Users/${REAL_USER}" NFSHomeDirectory | awk '{print $2}')"
else
  REAL_USER="$(id -un)"
  REAL_UID="$(id -u)"
  REAL_GID="$(id -g)"
  REAL_HOME="${HOME}"
fi

run_as_real_user() {
  if [[ "${EUID}" -eq 0 ]]; then
    sudo -u "${REAL_USER}" "$@"
  else
    "$@"
  fi
}

if [[ -d "/opt/homebrew/bin" ]]; then
  INSTALL_DIR="/opt/homebrew/bin"
elif [[ -d "/usr/local/bin" ]]; then
  INSTALL_DIR="/usr/local/bin"
else
  echo "Error: Neither /opt/homebrew/bin nor /usr/local/bin exists." >&2
  exit 1
fi

TARGET_BIN="${INSTALL_DIR}/gemini-herdr-mcp"
PYTHON_BIN="$(command -v python3)"
TMP_BUILD="/private/tmp/gemini-herdr-mcp-build-${REAL_UID}"

echo "[1/4] Building standalone executable -> ${TARGET_BIN}"
"${PYTHON_BIN}" "${REPO_ROOT}/scripts/build_standalone.py" "${REPO_ROOT}/bin/gemini-herdr-mcp" "${TMP_BUILD}"

if [[ "${EUID}" -eq 0 ]]; then
  chown "${REAL_UID}:${REAL_GID}" "${REPO_ROOT}/bin/gemini-herdr-mcp"
  mv -f "${TMP_BUILD}" "${TARGET_BIN}"
  chown "${REAL_UID}:${REAL_GID}" "${TARGET_BIN}" 2>/dev/null || true
elif [[ -w "${INSTALL_DIR}" ]]; then
  mv -f "${TMP_BUILD}" "${TARGET_BIN}"
else
  echo "Requesting sudo only to copy binary into ${INSTALL_DIR}..."
  sudo mv -f "${TMP_BUILD}" "${TARGET_BIN}"
fi

echo "[2/4] Clearing macOS quarantine/provenance attributes & setting permissions"
if [[ "${EUID}" -eq 0 || -w "${TARGET_BIN}" ]]; then
  xattr -cr "${TARGET_BIN}" 2>/dev/null || true
  chmod 755 "${TARGET_BIN}"
else
  sudo xattr -cr "${TARGET_BIN}" 2>/dev/null || true
  sudo chmod 755 "${TARGET_BIN}"
fi

BRIDGE_DIR="/private/tmp/gemini-herdr-mcp-bridge-${REAL_UID}"
mkdir -p "${BRIDGE_DIR}"
if [[ "${EUID}" -eq 0 ]]; then
  chown -R "${REAL_UID}:${REAL_GID}" "${BRIDGE_DIR}"
fi
chmod 700 "${BRIDGE_DIR}"

LABEL="com.macgaffin.gemini-herdr-mcp-bridge"
PLIST_DIR="${REAL_HOME}/Library/LaunchAgents"
PLIST_PATH="${PLIST_DIR}/${LABEL}.plist"
mkdir -p "${PLIST_DIR}"
if [[ "${EUID}" -eq 0 ]]; then
  chown "${REAL_UID}:${REAL_GID}" "${PLIST_DIR}"
  rm -f "/var/root/Library/LaunchAgents/${LABEL}.plist" 2>/dev/null || true
fi

echo "[3/4] Installing & starting launchd host bridge (${LABEL} in gui/${REAL_UID})"
cat > "${PLIST_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${TARGET_BIN}</string>
    <string>bridge</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>HOME</key>
    <string>${REAL_HOME}</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${BRIDGE_DIR}/bridge.log</string>
  <key>StandardErrorPath</key>
  <string>${BRIDGE_DIR}/bridge.log</string>
</dict>
</plist>
EOF

if [[ "${EUID}" -eq 0 ]]; then
  chown "${REAL_UID}:${REAL_GID}" "${PLIST_PATH}"
fi
chmod 644 "${PLIST_PATH}"

run_as_real_user launchctl bootout "gui/${REAL_UID}/${LABEL}" 2>/dev/null || true
# Wait briefly for launchd to finish unloading the previous job to avoid error 5 races
UNLOAD_WAIT=0
while [[ "${UNLOAD_WAIT}" -lt 12 ]]; do
  if ! run_as_real_user launchctl print "gui/${REAL_UID}/${LABEL}" >/dev/null 2>&1; then
    break
  fi
  UNLOAD_WAIT=$((UNLOAD_WAIT + 1))
  sleep 0.2
done

# Remove the previous heartbeat so the check below cannot mistake stale data
# for a freshly started bridge.
run_as_real_user rm -f "${BRIDGE_DIR}/heartbeat.json"
if ! run_as_real_user launchctl bootstrap "gui/${REAL_UID}" "${PLIST_PATH}" 2>/dev/null; then
  # If already loaded in gui domain, reload in place via kickstart -k
  run_as_real_user launchctl enable "gui/${REAL_UID}/${LABEL}" 2>/dev/null || true
  run_as_real_user launchctl kickstart -k "gui/${REAL_UID}/${LABEL}"
else
  run_as_real_user launchctl kickstart -k "gui/${REAL_UID}/${LABEL}" 2>/dev/null || true
fi

# Wait for a fresh heartbeat (not merely an old heartbeat file left by a
# previous installation). The bridge refreshes this timestamp every 2 seconds.
ATTEMPT=0
while [[ "${ATTEMPT}" -lt 40 ]]; do
  if [[ -f "${BRIDGE_DIR}/heartbeat.json" ]] && run_as_real_user "${PYTHON_BIN}" -c 'import json,sys,time; d=json.load(open(sys.argv[1])); raise SystemExit(0 if time.time()-float(d.get("timestamp",0)) <= 12 else 1)' "${BRIDGE_DIR}/heartbeat.json" >/dev/null 2>&1; then
    break
  fi
  ATTEMPT=$((ATTEMPT + 1))
  sleep 0.25
done

echo "[4/4] Checking installation:"
DOCTOR_OUTPUT="$(run_as_real_user "${TARGET_BIN}" doctor)"
if [[ "${INSTALL_VERBOSE:-0}" == "1" ]]; then
  printf '%s\n' "${DOCTOR_OUTPUT}"
else
  printf '%s\n' "${DOCTOR_OUTPUT}" | "${PYTHON_BIN}" -c '
import json
import sys

d = json.load(sys.stdin)
status = d.get("herdr_status") or {}
server = status.get("server") or {}

print("  MCP executable: OK")
print("  Herdr CLI: " + (d.get("herdr_version") or "unavailable"))
server_state = server.get("status", "unknown")
if server_state == "running" and server.get("compatible") is True:
    server_state += " (compatible)"
print("  Herdr server: " + server_state)
print("  Herdr socket: " + ("accessible" if d.get("direct_socket_accessible") else "not accessible"))
print("  Host bridge: " + ("running" if d.get("host_bridge_alive") else "not confirmed"))
print("  Agent mirror: " + ("ready (agents.json)" if d.get("agent_state_file_exists") else "pending"))
print("  Shell jobs dir: " + ("ready (jobs/)" if d.get("shell_jobs_dir_exists") else "pending"))
print("  MCP tools: {0} ({1} read-only)".format(
    d.get("tool_count", 0), d.get("read_only_tool_count", 0)
))
if not d.get("host_bridge_alive"):
    print("  Warning: bridge heartbeat is not fresh; run gemini-herdr-mcp doctor for details.")
'
fi

cat <<EOF

====================================================================
 安装完成！请继续在 Gemini App 中完成最后两步配置：
--------------------------------------------------------------------
 1. 绑定本地 MCP（连接器 -> 设置自定义的关联应用 -> 本地 MCP）：
    Name    : herdr
    Command : ${TARGET_BIN} --transport stdio

 2. 导入配套 Skill（设置 -> Skills -> 上传技能文件）：
    文件路径 : ${REPO_ROOT}/skills/herdr/SKILL.md
    （也可在 Gemini 对话中直接发送：请帮我导入 ${REPO_ROOT}/skills/herdr/SKILL.md）
====================================================================
EOF
