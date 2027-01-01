#!/bin/bash
# ============================================================
# cachy-UI Setup Script for CachyOS
# ============================================================
# serv-UI (Ubuntu/GRUB/apt) を CachyOS (Limine/pacman) に移植した
# cachy-UI のセットアップスクリプト。
#
# Usage: sudo bash setup.sh [--branch <name>] [--no-restart] [--skip-sysupdate]
#                           [--skip-bundled-sync <app>[,<app>...]]
#
# Options:
#   --branch <name>   Install from the given branch (default: main)
#   --no-restart      Deploy files only; restart cachy-UI manually
#   --skip-sysupdate  システム全体更新 (pacman -Syu) を行わず cachy-UIのみ更新する
#   --skip-bundled-sync <list>
#                     指定した同梱アプリの同期を setup.sh では行わない
#                     (本体アップデート側で結果付きで実行する場合に使う)
#
# This script:
# 1. Installs system dependencies (pacman)
# 2. Creates a dedicated user for cachy-UI
# 3. Sets up sudoers for management commands
# 4. Clones from GitHub and deploys cachy-UI
# 5. Creates systemd service
# 6. Configures Tailscale serve (HTTPS)
# 7. Syncs bundled selfcode / Disk Manager sources to installed copies
# ============================================================

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

APP_NAME="cachy-ui"
APP_PORT=3355
REPO_URL="https://github.com/hirogura/cachyui.git"
BRANCH="main"
NO_RESTART=0
SKIP_SYSUPDATE=0
SKIP_BUNDLED_SYNC=""

# インストール先はプライマリユーザーのホーム配下に統一する。
# sudo 経由でも uid 1000 (なければ SUDO_USER) のホームを解決する。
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
APP_DIR="$WORKSPACE_DIR/cachyui-main"    # git ワークスペース (コードのみ)
DATA_DIR="$WORKSPACE_DIR/cachyui-data"   # 個人情報などはワークスペース外に保存

log() { echo -e "${GREEN}[✔]${NC} $1"; }
warn() { echo -e "${YELLOW}[!]${NC} $1"; }
err() { echo -e "${RED}[✘]${NC} $1"; exit 1; }
info() { echo -e "${CYAN}[i]${NC} $1"; }

ask_yn() {
  local prompt="$1" answer
  while true; do
    read -rp "$prompt [y/n]: " answer
    case "$answer" in
      [Yy]*) return 0 ;;
      [Nn]*) return 1 ;;
      *) echo "y か n で答えてください。" ;;
    esac
  done
}

# --- Parse arguments ---
while [[ $# -gt 0 ]]; do
  case "$1" in
    --branch)
      [[ $# -ge 2 ]] || err "--branch requires a value"
      BRANCH="$2"
      shift 2
      ;;
    --no-restart)
      NO_RESTART=1
      shift
      ;;
    --skip-sysupdate)
      SKIP_SYSUPDATE=1
      shift
      ;;
    --skip-bundled-sync)
      [[ $# -ge 2 ]] || err "--skip-bundled-sync requires a value"
      SKIP_BUNDLED_SYNC="$2"
      shift 2
      ;;
    *)
      err "Unknown option: $1"
      ;;
  esac
done

# --- Root check ---
if [[ $EUID -ne 0 ]]; then
  err "This script must be run as root (sudo bash setup.sh)"
fi

info "Installing cachy-UI from branch: ${BRANCH}"

# --- pacmanロック残留の対策 (中断したpacmanがdb.lckを残すと更新できないため) ---
# pacman実行中でなければ残留ロックを除去する。実行中なら中断して再実行を促す。
remove_stale_pacman_lock() {
  if [[ -e /var/lib/pacman/db.lck ]]; then
    if pgrep -x pacman >/dev/null 2>&1 || pgrep -f "pacman -S" >/dev/null 2>&1; then
      err "pacmanが実行中のため中断します (db.lck存在)。完了後に再実行してください。"
    else
      warn "残留ロック /var/lib/pacman/db.lck を削除します (pacman実行なし確認済み)"
      rm -f /var/lib/pacman/db.lck
    fi
  fi
}
remove_stale_pacman_lock

# --- Tailscale: インストール・ログイン (旧 cachyos-cachyui/install.sh と同じ手順) ---
if ! command -v tailscale &>/dev/null; then
  warn "Tailscale is not installed. Installing now..."
  # 旧 install.sh と同じく公式スクリプトで導入する (curl が無い場合は pacman にフォールバック)
  if command -v curl &>/dev/null; then
    curl -fsSL https://tailscale.com/install.sh | sh
  else
    remove_stale_pacman_lock
    pacman -S --needed --noconfirm tailscale
  fi
fi

if ! command -v tailscale &>/dev/null; then
  err "Tailscale のインストールに失敗しました。"
fi

# 公式スクリプト/pacman 途中でデーモンが止まっている場合に備えて起動を保証する
if command -v systemctl &>/dev/null; then
  if ! systemctl is-active --quiet tailscaled.service 2>/dev/null; then
    log "Starting tailscaled.service..."
    systemctl enable --now tailscaled.service 2>/dev/null || \
      warn "tailscaled.service の起動に失敗しました。手動で 'sudo systemctl enable --now tailscaled' を実行してください。"
  fi
fi

# デーモン起動直後はソケットが用意できるまで少し待つ
for _ in {1..10}; do
  tailscale status &>/dev/null && break
  sleep 1
done

TAILSCALE_CONNECTED=1
if ! tailscale status &>/dev/null; then
  if [[ -n "${TAILSCALE_AUTHKEY:-}" ]]; then
    # 非対話環境では環境変数の authkey を使う (キーは画面に出さない)
    log "TAILSCALE_AUTHKEY で Tailscale にログインします..."
    tailscale up --authkey="$TAILSCALE_AUTHKEY" >/dev/null 2>&1 || \
      warn "authkey でのログインに失敗しました。"
  elif [[ -t 0 ]]; then
    # 旧 install.sh と同じ対話フロー: authkey 入力 → 失敗時は再入力 or ブラウザ認証
    echo ""
    if ask_yn "Tailscale の authkey がありますか？"; then
      while true; do
        read -rsp "authkey を入力してください（tskeyから始まる文字列。入力は非表示）: " TS_AUTHKEY
        echo ""
        if [[ -z "${TS_AUTHKEY:-}" ]]; then
          warn "authkey が空です。もう一度入力してください。"
          continue
        fi
        if tailscale up --authkey="$TS_AUTHKEY"; then
          unset TS_AUTHKEY
          break
        fi
        unset TS_AUTHKEY
        warn "authkey での認証に失敗しました (無効・期限切れの可能性があります)。"
        if ask_yn "ブラウザ認証をしますか？"; then
          tailscale up || warn "Tailscale のログインに失敗しました。"
          break
        fi
      done
    else
      info "authkey未入力のためブラウザ認証フローを開始します"
      tailscale up || warn "Tailscale のログインに失敗しました。"
    fi
  fi

  if ! tailscale status &>/dev/null; then
    warn "Tailscale にログインしていません。cachy-UI のインストールは続行します。"
    warn "後で 'sudo tailscale up' を実行し、以下で serve を設定してください:"
    warn "  sudo tailscale serve --bg --https $APP_PORT http://127.0.0.1:$APP_PORT"
    TAILSCALE_CONNECTED=0
  fi
fi

# --- Install dependencies (CachyOS/pacman) ---
# --skip-sysupdate 指定時 (cachy-UIアップデート経由) はシステム全体更新を行わず、
# 不足パッケージのみ導入する (Arch系はシステム更新トラブルが多いためUI更新と分離)。
if [[ $SKIP_SYSUPDATE -eq 1 ]]; then
  log "システム更新をスキップします (cachy-UIのみ更新)..."
  SYSDEPS=(python python-pip python-virtualenv git \
    networkmanager iw wpa_supplicant wget efibootmgr tailscale \
    pacman-contrib parted dosfstools e2fsprogs)
  MISSING=()
  for pkg in "${SYSDEPS[@]}"; do
    pacman -Q "$pkg" &>/dev/null || MISSING+=("$pkg")
  done
  if [[ ${#MISSING[@]} -eq 0 ]]; then
    info "依存パッケージは充足済みのため pacman を実行しません"
  else
    warn "不足パッケージを導入します (システム全体は更新しません): ${MISSING[*]}"
    remove_stale_pacman_lock
    pacman -S --needed --noconfirm "${MISSING[@]}"
  fi
else
  log "Installing system dependencies..."
  remove_stale_pacman_lock
  # 同期後に互換ガードで判定し、LXD が壊れる既知の sqlite だけその回は除外する
  # (恒常的な IgnorePkg ではない)。判定スクリプトは導入済みガード、無ければ
  # この setup.sh と同梱の scripts/ 版を使う。旧版ガードは誤実行を避けて使わない。
  pacman -Sy --noconfirm
  IGNORE_ARGS=""
  for guard_cand in /usr/local/lib/cachyui/simdjson-node-guard.sh \
                    "$(dirname "$0")/scripts/simdjson-node-guard.sh"; do
    if [[ -x "$guard_cand" ]] && grep -q -e '--ignore-args' "$guard_cand"; then
      IGNORE_ARGS=$("$guard_cand" --ignore-args || true)
      break
    fi
  done
  # shellcheck disable=SC2086
  pacman -Su --needed --noconfirm $IGNORE_ARGS python python-pip python-virtualenv git \
    networkmanager iw wpa_supplicant wget efibootmgr tailscale \
    pacman-contrib parted dosfstools e2fsprogs
fi

# --- Sudoers for primary user (terminal access without password) ---
if [[ -n "$PRIMARY_USER" ]]; then
  USER_SUDOERS="/etc/sudoers.d/${PRIMARY_USER}-nopasswd"
  log "Configuring sudoers for $PRIMARY_USER (terminal)..."
  cat > "$USER_SUDOERS" << EOF
# Allow $PRIMARY_USER to run management commands without password (terminal)
Defaults:$PRIMARY_USER env_keep += "DEBIAN_FRONTEND"
$PRIMARY_USER ALL=(ALL) NOPASSWD: ALL
EOF
  chmod 440 "$USER_SUDOERS"
  visudo -cf "$USER_SUDOERS" || err "Invalid sudoers file for $PRIMARY_USER"
fi

# --- Deploy app from GitHub ---
log "Cloning cachy-UI from GitHub..."
TEMP_DIR=$(mktemp -d)
trap 'rm -rf "${TEMP_DIR:?}"' EXIT

if [[ -d "$APP_DIR/.git" ]]; then
  info "Existing installation found. Updating..."
  cd "$APP_DIR"
  if ! git config --global --get-all safe.directory 2>/dev/null | grep -qxF "$APP_DIR"; then
    git config --global --add safe.directory "$APP_DIR"
  fi
  git fetch origin "$BRANCH"
  git reset --hard FETCH_HEAD
else
  git clone --depth 1 -b "$BRANCH" "$REPO_URL" "$TEMP_DIR"
  mkdir -p "$APP_DIR"
  # ドットファイルも含めてコピーし、.gitもデプロイする (APP_DIR自体がgitリポジトリになる)。
  # 新しい環境でここをワークスペースとして開いても git init 不要にするため。
  # TEMP_DIRはEXITトラップで削除される。
  cp -a "$TEMP_DIR/." "$APP_DIR/"
fi

# --- simdjson / nodejs / LXD 互換ガード (pacman フック + 起動時チェック) ---
# cachyupdate で simdjson の SONAME が変わると旧版にリンクされた node が
# 起動できなくなり selfcode / easy-lxd が止まる。また sqlite 等の更新で
# LXD (dqlite) が起動時にクラッシュすると lxd.service の start-post が
# 詰まり easy-lxd の起動までブロックされる。
# 全 pacman トランザクション後のフックと起動時サービスで条件付きに自動復旧する。
# UI経由でない更新 (デスクトップ版 Cachy-Update / 端末の pacman) でも効く。
log "Installing simdjson/node/LXD guard (pacman hooks)..."
mkdir -p /usr/local/lib/cachyui /etc/pacman.d/hooks
install -m 755 "$APP_DIR/scripts/simdjson-node-guard.sh" /usr/local/lib/cachyui/simdjson-node-guard.sh
install -m 644 "$APP_DIR/scripts/99-cachyui-simdjson-guard.hook" /etc/pacman.d/hooks/99-cachyui-simdjson-guard.hook
install -m 644 "$APP_DIR/scripts/99-cachyui-lxd-guard.hook" /etc/pacman.d/hooks/99-cachyui-lxd-guard.hook
install -m 644 "$APP_DIR/scripts/cachyui-guard-lxd.service" /etc/systemd/system/cachyui-guard-lxd.service
systemctl daemon-reload
systemctl enable cachyui-guard-lxd.service >/dev/null 2>&1 \
  || warn "cachyui-guard-lxd.service の有効化に失敗しました (手動で systemctl enable cachyui-guard-lxd を実行してください)"
# 本セットアップ自体の pacman -Syu で壊れていればここで直しておく (正常時は無言)
if ! /usr/local/lib/cachyui/simdjson-node-guard.sh --lxd-check; then
  warn "互換ガードで復旧できませんでした。journalctl -t cachyui-simdjson-guard を確認してください"
fi

# --- データディレクトリ (個人情報はワークスペース外へ) ---
log "Preparing data directory: $DATA_DIR"
mkdir -p "$DATA_DIR"
chmod 700 "$DATA_DIR"
if [[ -n "$PRIMARY_USER" ]] && id "$PRIMARY_USER" &>/dev/null; then
  chown "$PRIMARY_USER:$PRIMARY_USER" "$DATA_DIR"
fi
# 旧 /opt/cachy-ui に fleet pins があれば引き継ぐ (旧環境のファイルは残す)
if [[ -f /opt/cachy-ui/cachyui_fleet_pins.json && ! -f "$DATA_DIR/cachyui_fleet_pins.json" ]]; then
  log "Migrating fleet pins to $DATA_DIR"
  cp /opt/cachy-ui/cachyui_fleet_pins.json "$DATA_DIR/cachyui_fleet_pins.json"
  chmod 600 "$DATA_DIR/cachyui_fleet_pins.json"
fi

# --- Python venv ---
log "Setting up Python virtual environment..."
if [[ ! -d "$APP_DIR/venv" ]]; then
  python3 -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

# --- Set ownership ---
# アプリ本体はユーザーが編集するワークスペースなのでプライマリユーザー所有にする
if [[ -n "$PRIMARY_USER" ]] && id "$PRIMARY_USER" &>/dev/null; then
  chown -R "$PRIMARY_USER:$PRIMARY_USER" "$APP_DIR"
else
  warn "プライマリユーザーを特定できませんでした。$APP_DIR の所有者は変更しません。"
fi

# --- Systemd service ---
log "Creating systemd service..."
cat > /etc/systemd/system/cachyui.service << EOF
[Unit]
Description=cachy-UI - Web-based CachyOS Management Interface
After=network.target

[Service]
Type=simple
# Run as root to allow setpriv-based user switching for the terminal (like selfcode)
# The web UI is only accessible via Tailscale serve (HTTPS), so this is safe.
User=root
Group=root
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port $APP_PORT
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable cachyui.service

if [[ $NO_RESTART -eq 1 ]]; then
  log "Update deployed. Restart cachy-UI manually to apply the new version."
else
  systemctl restart cachyui.service

  sleep 2
  if systemctl is-active --quiet cachyui.service; then
    log "cachy-UI is running on port $APP_PORT"
  else
    err "Failed to start cachy-UI. Check: journalctl -u cachyui -f"
  fi
fi

# --- 同梱アプリ (selfcode / Disk Manager) のソースをインストール先へ反映 ---
# cachy-UI を更新した際に同梱版も最新版になるようにする。未インストールならスキップ。
# 本体アップデート (selfupdate) から呼ばれた場合は、selfcode / EasyLXD / selfEx /
# VMmanager の4アプリは --skip-bundled-sync で除かれ、呼び出し側で結果付きで
# 実行される (二重実行の回避)。旧版から更新する場合はこの指定が無いため、ここで4アプリも
# 同期される。結果は __CACHYUI_SYNC_RESULT__ マーカーとしてログに残し、
# 未インストール (skipped) と失敗 (failed) を区別する。同期の失敗で
# セットアップ全体は失敗扱いにしない。
for bundled_app in selfcode diskmanager selfex vmmanager easylxd selfrdp ventoyui; do
  sync_script="$APP_DIR/sync-${bundled_app}.sh"
  case ",${SKIP_BUNDLED_SYNC}," in
    *",${bundled_app},"*)
      log "Bundled ${bundled_app} sync is handled by the caller; skipping in setup.sh"
      continue
      ;;
  esac
  if [[ -f "$sync_script" ]]; then
    log "Syncing bundled ${bundled_app} source..."
    sync_tmp=$(mktemp)
    sync_rc=0
    bash "$sync_script" 2>&1 | tee "$sync_tmp" || sync_rc=${PIPESTATUS[0]}
    if [[ $sync_rc -eq 0 ]]; then
      echo "__CACHYUI_SYNC_RESULT__ app=${bundled_app} status=success"
    elif grep -q "インストール先が見つかりません" "$sync_tmp"; then
      warn "${bundled_app} は未インストールのため同期をスキップしました"
      echo "__CACHYUI_SYNC_RESULT__ app=${bundled_app} status=skipped"
    else
      warn "${bundled_app} の同期に失敗しました (exit ${sync_rc})。セットアップは続行します"
      echo "__CACHYUI_SYNC_RESULT__ app=${bundled_app} status=failed"
    fi
    rm -f "$sync_tmp"
  fi
done

# --- Tailscale serve configuration ---
if [[ $TAILSCALE_CONNECTED -eq 1 ]]; then
  log "Configuring Tailscale serve (HTTPS on port $APP_PORT)..."

  TS_HOSTNAME=$(tailscale status --json | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['Self']['DNSName'].rstrip('.'))" 2>/dev/null || echo "")
  if [[ -z "$TS_HOSTNAME" ]]; then
    warn "Could not determine Tailscale hostname."
    warn "Please run manually: tailscale serve --bg --https $APP_PORT http://127.0.0.1:$APP_PORT"
  else
    info "Tailscale hostname: $TS_HOSTNAME"
    info "URL: https://$TS_HOSTNAME:$APP_PORT"
  fi

  tailscale serve --bg --https "$APP_PORT" "http://127.0.0.1:$APP_PORT" 2>/dev/null || {
    warn "Tailscale serve configuration failed."
    warn "Run this manually after the script completes:"
    warn "  tailscale serve --bg --https $APP_PORT http://127.0.0.1:$APP_PORT"
  }
else
  warn "Tailscale 未ログインのため serve 設定はスキップしました。"
  warn "ログイン後に 'sudo tailscale serve --bg --https $APP_PORT http://127.0.0.1:$APP_PORT' を実行してください。"
fi

# --- OpenCode バックグラウンドサービスの確認 ---
# 49374 が空いていなければプライマリユーザーで起動する。既に待ち受けている場合は
# cachy-UI 自身のサービスなので止めず、そのまま Tailscale Serve の対象にする。
if [[ -n "$PRIMARY_USER" ]] && id "$PRIMARY_USER" &>/dev/null; then
  OC_BIN="/usr/bin/opencode"
  [[ -x "$OC_BIN" ]] || OC_BIN=$(command -v opencode 2>/dev/null || echo "")
  if [[ -n "$OC_BIN" ]]; then
    OC_HOME=$(getent passwd "$PRIMARY_USER" | cut -d: -f6)
    OC_UID=$(id -u "$PRIMARY_USER")
    OC_RUNTIME="/run/user/$OC_UID"
    OC_ENV=(env HOME="$OC_HOME")
    # ユーザーセッションが無いと /run/user/<uid> が存在しないため、その場合は渡さない。
    [[ -d "$OC_RUNTIME" ]] && OC_ENV+=("XDG_RUNTIME_DIR=$OC_RUNTIME")
    if ss -ltn 'sport = :49374' 2>/dev/null | grep -q ':49374'; then
      log "ポート 49374 は既に待ち受け中です。既存の OpenCode サービスを利用します"
    elif sudo -u "$PRIMARY_USER" "${OC_ENV[@]}" "$OC_BIN" service start >/dev/null 2>&1; then
      log "OpenCode サービスを $PRIMARY_USER で起動しました (49374)"
    else
      warn "OpenCode サービスを $PRIMARY_USER で起動できませんでした"
    fi
    if [[ $TAILSCALE_CONNECTED -eq 1 ]]; then
      if tailscale serve --bg --https=3379 http://127.0.0.1:49374 >/dev/null 2>&1; then
        log "Tailscale serve (HTTPS 3379 → 49374) を設定しました"
      else
        warn "Tailscale serve (3379) の設定に失敗しました"
      fi
    fi
  fi
fi

# --- Done ---
echo ""
echo -e "${GREEN}============================================${NC}"
echo -e "${GREEN}  ✅ cachy-UI Setup Complete!${NC}"
echo -e "${GREEN}============================================${NC}"
echo ""
echo -e "  ${CYAN}Local URL:${NC}  http://127.0.0.1:$APP_PORT"
if [[ -n "$TS_HOSTNAME" ]]; then
  echo -e "  ${CYAN}Tailscale:${NC}  https://$TS_HOSTNAME:$APP_PORT"
fi
echo ""
echo -e "  ${CYAN}Service:${NC}    systemctl status cachyui"
echo -e "  ${CYAN}Logs:${NC}       journalctl -u cachyui -f"
echo -e "  ${CYAN}Dir:${NC}        $APP_DIR"
echo -e "  ${CYAN}Data:${NC}       $DATA_DIR"
echo ""
echo -e "${YELLOW}⚠  Only accessible from within Tailnet!${NC}"
echo -e "${YELLOW}   LAN access is blocked by Tailscale serve.${NC}"
echo ""
