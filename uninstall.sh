#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -eq 0 && -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
  REAL_USER="${SUDO_USER}"
  REAL_UID="$(id -u "${REAL_USER}")"
  REAL_HOME="$(dscl . -read "/Users/${REAL_USER}" NFSHomeDirectory | awk '{print $2}')"
else
  REAL_USER="$(id -un)"
  REAL_UID="$(id -u)"
  REAL_HOME="${HOME}"
fi

run_as_real_user() {
  if [[ "${EUID}" -eq 0 ]]; then
    sudo -u "${REAL_USER}" "$@"
  else
    "$@"
  fi
}

LABEL="com.macgaffin.gemini-herdr-mcp-bridge"
PLIST_PATH="${REAL_HOME}/Library/LaunchAgents/${LABEL}.plist"

run_as_real_user launchctl bootout "gui/${REAL_UID}/${LABEL}" 2>/dev/null || true
rm -f "${PLIST_PATH}" "/var/root/Library/LaunchAgents/${LABEL}.plist" 2>/dev/null || true

if [[ -w "/opt/homebrew/bin" || "${EUID}" -eq 0 ]]; then
  rm -f "/opt/homebrew/bin/gemini-herdr-mcp" "/usr/local/bin/gemini-herdr-mcp" 2>/dev/null || true
else
  sudo rm -f "/opt/homebrew/bin/gemini-herdr-mcp" "/usr/local/bin/gemini-herdr-mcp" 2>/dev/null || true
fi

rm -rf "/private/tmp/gemini-herdr-mcp-bridge-${REAL_UID}"

echo "Uninstalled gemini-herdr-mcp binary and launchd bridge for ${REAL_USER}."
