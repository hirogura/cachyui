#!/bin/bash
# ============================================================
# cachy-UI Uninstall Script (CachyOS)
# ============================================================
# Usage: sudo bash uninstall.sh
#
# This script:
# 1. Stops and disables the systemd service
# 2. Removes the systemd service file
# 3. Removes sudoers configuration created for the primary user
# 4. Removes the app directory (~/workspace/cachyui/cachyui-main)
# 5. Keeps personal data in ~/workspace/cachyui/cachyui-data
# ============================================================

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

SERVICE_FILE="/etc/systemd/system/cachyui.service"

# インストール先は setup.sh と同じくプライマリユーザーのホーム配下
PRIMARY_USER=$(getent passwd 1000 | cut -d: -f1 2>/dev/null || echo "")
if [[ -z "$PRIMARY_USER" && -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
  PRIMARY_USER="$SUDO_USER"
fi
if [[ -n "$PRIMARY_USER" ]]; then
  TARGET_HOME=$(getent passwd "$PRIMARY_USER" | cut -d: -f6)
else
  TARGET_HOME="${SUDO_USER:+$(getent passwd "$SUDO_USER" | cut -d: -f6)}"
  TARGET_HOME="${TARGET_HOME:-$HOME}"
fi
WORKSPACE_DIR="$TARGET_HOME/workspace/cachyui"
APP_DIR="$WORKSPACE_DIR/cachyui-main"
DATA_DIR="$WORKSPACE_DIR/cachyui-data"

log() { echo -e "${GREEN}[✔]${NC} $1"; }
warn() { echo -e "${YELLOW}[!]${NC} $1"; }
err() { echo -e "${RED}[✘]${NC} $1"; exit 1; }
info() { echo -e "${CYAN}[i]${NC} $1"; }

# --- Root check ---
if [[ $EUID -ne 0 ]]; then
  err "This script must be run as root (sudo bash uninstall.sh)"
fi

echo ""
echo -e "${YELLOW}⚠  This will completely remove cachy-UI from this server.${NC}"
echo ""
read -p "Are you sure? (y/N): " CONFIRM
if [[ "$CONFIRM" != "y" && "$CONFIRM" != "Y" ]]; then
  echo "Aborted."
  exit 0
fi

# --- Stop & disable service ---
if systemctl is-active --quiet cachyui.service 2>/dev/null; then
  log "Stopping cachyui service..."
  systemctl stop cachyui.service
fi
if systemctl is-enabled --quiet cachyui.service 2>/dev/null; then
  log "Disabling cachyui service..."
  systemctl disable cachyui.service
fi

# --- Remove systemd service file ---
if [[ -f "$SERVICE_FILE" ]]; then
  log "Removing systemd service file..."
  rm -f "$SERVICE_FILE"
  systemctl daemon-reload
fi

# --- Remove simdjson/node/LXD guard (pacman hooks + boot check) ---
if [[ -f "/etc/pacman.d/hooks/99-cachyui-simdjson-guard.hook" || -f "/usr/local/lib/cachyui/simdjson-node-guard.sh" ]]; then
  log "Removing simdjson/node/LXD guard (pacman hooks)..."
  systemctl stop cachyui-simdjson-guard.service cachyui-lxd-guard.service 2>/dev/null || true
  systemctl disable cachyui-guard-lxd.service 2>/dev/null || true
  rm -f /etc/pacman.d/hooks/99-cachyui-simdjson-guard.hook
  rm -f /etc/pacman.d/hooks/99-cachyui-lxd-guard.hook
  rm -f /etc/systemd/system/cachyui-guard-lxd.service
  rm -f /usr/local/lib/cachyui/simdjson-node-guard.sh
  rm -f /var/lib/cachyui/lxd-sqlite-guard.state
  systemctl daemon-reload 2>/dev/null || true
fi

# --- Remove Tailscale serve config ---
if command -v tailscale &>/dev/null; then
  log "Removing Tailscale serve configuration..."
  tailscale serve --https=3355 --bg off 2>/dev/null || true
fi

# --- Remove primary user sudoers ---
PRIMARY_USER=$(getent passwd 1000 | cut -d: -f1 2>/dev/null || echo "")
if [[ -n "$PRIMARY_USER" && -f "/etc/sudoers.d/${PRIMARY_USER}-nopasswd" ]]; then
  log "Removing sudoers for $PRIMARY_USER..."
  rm -f "/etc/sudoers.d/${PRIMARY_USER}-nopasswd"
fi

# --- Remove app directory ---
if [[ -d "$APP_DIR" ]]; then
  log "Removing application directory ($APP_DIR)..."
  rm -rf "$APP_DIR"
fi

# --- Done ---
echo ""
echo -e "${GREEN}============================================${NC}"
echo -e "${GREEN}  ✅ cachy-UI Uninstalled${NC}"
echo -e "${GREEN}============================================${NC}"
echo ""
echo -e "  ${CYAN}Removed:${NC}"
echo -e "    - Systemd service: cachyui.service"
echo -e "    - simdjson/node guard (pacman hook)"
echo -e "    - Sudoers: /etc/sudoers.d/${PRIMARY_USER}-nopasswd"
echo -e "    - Application: $APP_DIR"
echo -e "    - Tailscale serve: HTTPS:3355"
echo ""
echo -e "  ${YELLOW}Kept:${NC}      $DATA_DIR (個人情報などのデータは保持されます)"
echo ""
echo -e "  なお /boot/isos や limine.conf の ISO Boot 項目、/iso パーティションは保持されます。"
echo -e "  不要な場合は cachy-isoboot / create-isopart の手順で手動削除してください。"
echo -e "  データディレクトリも不要な場合は手動で削除してください: $DATA_DIR"
echo ""
