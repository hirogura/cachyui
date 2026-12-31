#!/bin/bash
# ============================================================
# Easy LXD UI Installer (Ubuntu / CachyOS・Arch Linux 対応)
#
# /etc/os-release の ID / ID_LIKE で OS を判別し、パッケージ導入方法を
# 切り替える。
#   - Arch 系 (CachyOS 等): pacman で依存パッケージ (curl git python3
#     pciutils usbutils jq tailscale lxd dkms btrfs-progs) と
#     カーネルヘッダを導入。LXD は pacman 版 (snap 不使用) のため
#     lxd.socket / lxd.service 前提の systemd ユニットを生成する。
#   - Ubuntu / Debian 系: apt-get で curl / pciutils 等を導入。
#     LXD は snap 前提。
#   - サーバーは Rust バイナリ (musl 静的リンク)。GitHub Releases から
#     取得し、無ければ cargo build にフォールバックする。Node/npm 不要。
# 共通:
#   - Btrfs 環境では /opt/lxd-pool・/opt/lxd-data を事前に独立サブボリューム
#     として作成 (snapper のシステムスナップショットから除外するため。
#     非Btrfs 環境や空でない既存ディレクトリでは通常ディレクトリのまま)。
#   - tarball の正当性検証を行う。
# ============================================================
set -euo pipefail

# cachy-UI に同梱されたソースから導入する場合は EASYLXD_LOCAL_SRC にそのディレクトリを指定する。
LOCAL_SRC="${EASYLXD_LOCAL_SRC:-}"
# cachy-UI の /easylxd/ プロキシ経由で使うため、別ポート (3329) の公開は不要。
SKIP_SERVE="${EASYLXD_SKIP_SERVE:-0}"

# インストール先はプライマリユーザーのホーム配下の専用 workspace にする。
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
INSTALL_DIR="$TARGET_HOME/workspace/easylxd/easylxd-main"
LXD_POOL_DIR="${LXD_POOL_DIR:-$TARGET_HOME/workspace/easylxd/lxd-pool}"
LXD_DATA_DIR="${LXD_DATA_DIR:-$TARGET_HOME/workspace/lxd-data}"
LEGACY_LXD_POOL_DIR="/opt/lxd-pool"
LEGACY_LXD_DATA_DIR="/opt/lxd-data"
PORT=3329
REPO_URL="https://github.com/hirogura/easylxd"
GIT_BRANCH="main"


# ---- Rust バイナリ取得 ----
# GitHub Releases の musl 静的バイナリを優先し、取得できない場合は
# 同梱ソースから cargo build (musl 静的リンク) にフォールバックする。
# Node / npm / node-pty は不要。
RELEASE_REPO="${CACHYUI_RELEASE_REPO:-hirogura/cachyui}"
RELEASE_TAG="${CACHYUI_RELEASE_TAG:-}"
maybe_sudo() {
  if [ "$(id -u)" -eq 0 ]; then "$@"; else sudo "$@"; fi
}
fetch_rust_binary() {
  local asset="$1" dest="$2" rust_dir="$3" bin_name="$4"
  local url tmp
  if [ -n "$RELEASE_TAG" ]; then
    url="https://github.com/${RELEASE_REPO}/releases/download/${RELEASE_TAG}/${asset}"
  else
    url="https://github.com/${RELEASE_REPO}/releases/latest/download/${asset}"
  fi
  tmp="$(mktemp)"
  printf '[install] Rustバイナリを取得中: %s\n' "$url"
  if curl -fsSL -o "$tmp" "$url" && [ -s "$tmp" ]; then
    install -m 0755 "$tmp" "$dest"
    rm -f "$tmp"
    printf '[install] Releaseバイナリを配置しました: %s\n' "$dest"
    return 0
  fi
  rm -f "$tmp"
  printf '[install] Releaseバイナリを取得できませんでした。cargo build にフォールバックします\n'
  [ -f "$rust_dir/Cargo.toml" ] || { echo "ERROR: Rustソースが見つかりません: $rust_dir" >&2; return 1; }
  export PATH="$TARGET_HOME/.cargo/bin:$HOME/.cargo/bin:$PATH"
  if ! command -v cargo >/dev/null 2>&1; then
    printf '[install] cargo が無いため rustup をインストールします\n'
    curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal
    export PATH="$HOME/.cargo/bin:$PATH"
  fi
  if ! command -v musl-gcc >/dev/null 2>&1; then
    printf '[install] musl-gcc をインストールします\n'
    if command -v pacman >/dev/null 2>&1; then
      maybe_sudo pacman -S --needed --noconfirm musl
    elif command -v apt-get >/dev/null 2>&1; then
      maybe_sudo apt-get install -y musl-tools
    fi
  fi
  command -v musl-gcc >/dev/null 2>&1 || { echo "ERROR: musl-gcc が必要です (pacman -S musl / apt-get install musl-tools)" >&2; return 1; }
  if [ "$(id -u)" -eq 0 ] && [ -n "${PRIMARY_USER:-}" ] && [ "$PRIMARY_USER" != "root" ] && [ -x "$TARGET_HOME/.cargo/bin/cargo" ]; then
    runuser -u "$PRIMARY_USER" -- env HOME="$TARGET_HOME" PATH="$TARGET_HOME/.cargo/bin:/usr/local/bin:/usr/bin:/bin" bash -c "cd '$rust_dir' && (rustup target add x86_64-unknown-linux-musl >/dev/null 2>&1 || true) && cargo build --release --target x86_64-unknown-linux-musl"
  else
    (cd "$rust_dir" && (rustup target add x86_64-unknown-linux-musl >/dev/null 2>&1 || true) && cargo build --release --target x86_64-unknown-linux-musl)
  fi
  install -m 0755 "$rust_dir/target/x86_64-unknown-linux-musl/release/$bin_name" "$dest"
}

echo "=== Easy LXD UI Installer (GitHub版) ==="
echo ""

# ------------------------------------------------------------
# OS 判別 (/etc/os-release の ID / ID_LIKE で判定)
# ------------------------------------------------------------
IS_ARCH=false
if [ -r /etc/os-release ]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  echo "OS: ${PRETTY_NAME:-$ID}"
  case "${ID_LIKE:-} ${ID:-}" in
    *arch*)
      IS_ARCH=true
      echo "Arch 系として検出しました。pacman で導入します。"
      ;;
    *)
      echo "Debian/Ubuntu 系として検出しました。apt-get で導入します。"
      ;;
  esac
fi

# --- LXD ---
# LXD のインストール・初期化はソース取得後に lxd-setup.sh で必ず実施する。
# (Ubuntu Server は lxd snap がプリインストールされているため未初期化のまま
#  見逃され、「No root disk device found」エラーの原因になっていた)
# snap 版 lxc が /snap/bin にある環境向けに PATH を通す (存在しない環境では無害)。
if [ -d /snap/bin ]; then
  export PATH="/snap/bin:$PATH"
fi

if [ "$IS_ARCH" = true ]; then
  # ------------------------------------------------------------
  # Arch 系 (CachyOS 等): pacman で依存パッケージを一括導入
  # ------------------------------------------------------------
  command -v pacman &>/dev/null || { echo "ERROR: pacman が見つかりません。CachyOS/Arch 系でのみ動作します。"; exit 1; }
  if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: root 権限が必要です。sudo で実行してください。"
    exit 1
  fi
  # lxd 本体 / Node.js / ビルドツール / GPU・チューナー検出用 / Tailscale を一括導入。
  echo "依存パッケージを確認・インストール中 (pacman)..."
  pacman -Sy --needed --noconfirm \
    curl git python3 \
    pciutils usbutils jq procps-ng \
    tailscale lxd dkms btrfs-progs \
    || { echo "ERROR: pacman での依存パッケージ導入に失敗しました"; exit 1; }

  # カーネルヘッダ (px4_drv の DKMS ビルド時に必要。無くても本体動作には支障なし)
  KVER="$(uname -r)"
  if [[ "$KVER" == *cachyos* ]]; then
    pacman -Sy --needed --noconfirm linux-cachyos-headers \
      || echo "WARNING: linux-cachyos-headers を導入できませんでした (px4_drv の DKMS 時に手動導入してください)"
  else
    pacman -Sy --needed --noconfirm linux-headers \
      || echo "WARNING: linux-headers を導入できませんでした (px4_drv の DKMS 時に手動導入してください)"
  fi

else
  # ------------------------------------------------------------
  # Ubuntu / Debian 系: apt-get で導入 (従来どおり)
  # ------------------------------------------------------------
  # --- curl (GitHubからの取得に必要) ---
  if ! command -v curl &>/dev/null; then
    echo "curl をインストールします..."
    apt-get install -y curl
  fi

  # --- 基本パッケージ (curl は上で導入済み) ---
  for pkg_cmd in python3 jq; do
    if ! command -v "$pkg_cmd" &>/dev/null; then
      echo "$pkg_cmd をインストールします..."
      apt-get install -y "$pkg_cmd"
    fi
  done

  # --- pciutils ---
  if ! command -v lspci &>/dev/null; then
    echo "pciutils をインストールします..."
    apt-get install -y pciutils
  fi
fi

# --- tailscale (Serveに必要) ---
command -v tailscale &>/dev/null || { echo "ERROR: tailscale is not installed"; exit 1; }
if ! tailscale status &>/dev/null; then
  echo "WARNING: tailscale にログインしていません。'tailscale up' でログインしてから Serve 設定を確認してください。"
fi

# --- 既存停止 ---
if pgrep -f "easy-lxd/server.js|easylxd-main/easy-lxd" &>/dev/null; then
  echo "既存の Easy LXD を停止します..."
  pkill -f "easy-lxd/server.js|easylxd-main/easy-lxd" 2>/dev/null || true
  sleep 1
fi

# --- ディレクトリ ---
mkdir -p "$INSTALL_DIR"

# --- LXD プール・共有データを Btrfs サブボリュームとして事前作成 ---
# CachyOS既定ではホーム配下も @ サブボリューム内のため、独立サブボリューム化して
# snapperのシステムスナップショットからコンテナ実体・共有データを除外する。
# (fstab追記不要。非Btrfs環境では通常ディレクトリになる。lxd-setup.sh側でも
#  同じ保証を行うため二重化しても安全。空でない既存ディレクトリは保護のため維持。)
ensure_btrfs_subvolume() {
  local dir="$1"
  command -v btrfs &>/dev/null || { mkdir -p "$dir"; return 0; }
  local parent
  parent="$(dirname "$dir")"
  [ -d "$parent" ] || mkdir -p "$parent"
  if [ "$(stat -f -c %T "$parent" 2>/dev/null)" != "btrfs" ]; then
    mkdir -p "$dir"
    return 0
  fi
  if [ -d "$dir" ] || [ -e "$dir" ]; then
    if btrfs subvolume show "$dir" &>/dev/null; then
      echo "[SKIP] $dir は既に Btrfs サブボリュームです"
      return 0
    fi
    if [ -d "$dir" ] && [ -z "$(ls -A "$dir" 2>/dev/null)" ]; then
      echo "空ディレクトリ $dir をサブボリュームに置き換えます..."
      rmdir "$dir"
    else
      echo "[WARN] $dir は空でないためサブボリューム化をスキップします"
      return 0
    fi
  fi
  echo "Btrfs サブボリューム $dir を作成します..."
  btrfs subvolume create "$dir"
}
ensure_btrfs_subvolume "$LXD_POOL_DIR" || true
ensure_btrfs_subvolume "$LXD_DATA_DIR" || true

# 旧 /opt 配置にデータが残っていて新置き場が空なら移行する (後方互換)
for pair in "$LEGACY_LXD_POOL_DIR:$LXD_POOL_DIR" "$LEGACY_LXD_DATA_DIR:$LXD_DATA_DIR"; do
  legacy="${pair%%:*}"
  target="${pair##*:}"
  if [ -d "$legacy" ] && [ -d "$target" ] && [ -z "$(ls -A "$target" 2>/dev/null)" ]; then
    echo "旧 $legacy のデータを $target へ移行します..."
    cp -a "$legacy"/. "$target"/ || true
  fi
done

# --- 共有データディレクトリ作成と権限設定 ---
if [ ! -d "$LXD_DATA_DIR" ]; then
  echo "$LXD_DATA_DIR ディレクトリを作成します..."
  mkdir -p "$LXD_DATA_DIR"
fi

# raw.idmap "both 1000 1000" はコンテナ内 UID/GID 1000 をシフトせずホストにそのまま通す設定。
# ユーザー名の存在有無に依存せず、数値UID/GIDで直接 chown することで確実に権限を合わせる。
echo "$LXD_DATA_DIR の権限を UID/GID 1000 に設定します..."
chown -R 1000:1000 "$LXD_DATA_DIR"
chmod -R 775 "$LXD_DATA_DIR"

# --- ソースを配置 ---
if [ -n "$LOCAL_SRC" ]; then
  echo "同梱ソースをコピー中..."
  [ -f "$LOCAL_SRC/public/index.html" ] || { echo "ERROR: 同梱ソースが見つかりません: $LOCAL_SRC" >&2; exit 1; }
  mkdir -p "$INSTALL_DIR"
  tar -C "$LOCAL_SRC" --exclude=node_modules --exclude=rust/target --exclude=easy-lxd --exclude=apps.json --exclude=dtv.json -cf - . | tar -C "$INSTALL_DIR" -xf -
  echo "同梱ソースのコピーが完了しました"
else
  echo "GitHub からソースを取得中..."
  echo "  URL: ${REPO_URL}/archive/refs/heads/${GIT_BRANCH}.tar.gz"
  TMP_TAR="$(mktemp)"
  curl -fsSL -o "$TMP_TAR" "${REPO_URL}/archive/refs/heads/${GIT_BRANCH}.tar.gz"
  # 展開前に正規のアプリ内容か検証する
  # (リポジトリ未push時などの不完全な tarball による破壊を防ぐ)。
  if ! tar -tzf "$TMP_TAR" | grep -q "public/index.html"; then
    echo "ERROR: tarball に public/index.html が含まれていません。"
    echo "リポジトリ (${REPO_URL}) の push 状態を確認してください。"
    rm -f "$TMP_TAR"
    exit 1
  fi
  mkdir -p "$INSTALL_DIR"
  tar -xzf "$TMP_TAR" --strip-components=1 -C "$INSTALL_DIR"
  rm -f "$TMP_TAR"
  echo "GitHub からの取得が完了しました"
fi

# --- 取得ファイルの確認 ---
for f in public/index.html lxd-setup.sh; do
  if [ ! -f "$INSTALL_DIR/$f" ]; then
    echo "ERROR: $INSTALL_DIR/$f が取得できませんでした。リポジトリの公開状態を確認してください。"
    exit 1
  fi
done
echo "ソースファイルの確認 OK"

# --- LXD セットアップ（冪等。未導入なら導入、未初期化なら初期化し、
#     ストレージプールと default プロファイルの root ディスクを必ず保証する）---
# OS 判別 (snap / pacman) は lxd-setup.sh 側で行う。
if [ "$IS_ARCH" = true ]; then
  : # Arch 系は pacman 前提のため snap チェック不要
elif ! command -v snap &>/dev/null; then
  echo "ERROR: snap が見つかりません。LXD を手動でインストールしてから再実行してください。"
  exit 1
fi
echo "LXD セットアップを実行します..."
bash "$INSTALL_DIR/lxd-setup.sh"
command -v lxc &>/dev/null || { echo "ERROR: LXD のセットアップに失敗しました (lxc コマンドが見つかりません)"; exit 1; }
echo "LXD: $(lxc version 2>/dev/null || lxc --version)"

# --- Rust バイナリ取得 (Release 優先、無ければ cargo build) ---
fetch_rust_binary "easy-lxd-x86_64-unknown-linux-musl" "$INSTALL_DIR/easy-lxd" "$INSTALL_DIR/rust" "easy-lxd" \
  || { echo "ERROR: Rustバイナリの取得に失敗しました"; exit 1; }
echo "Rustバイナリ配置完了: $INSTALL_DIR/easy-lxd"

# --- systemd ---
# Arch 系 (CachyOS 等) は lxd が socket activation のため After に lxd.socket を含める。
# lxd.service 自体は After に入れない: LXD デーモンがクラッシュして
# start-post (waitready) が長時間詰まると、その完了待ちで EasyLXD UI の
# 起動までブロックされてしまうため。UI 自体は LXD API の応答が無くても
# 起動してエラー表示できるので、デーモンの状態から切り離す。
# Ubuntu (snap) では lxd.service のみで動作する (socket activation なし)。
if [ "$IS_ARCH" = true ]; then
  LXD_AFTER="network-online.target lxd.socket"
else
  LXD_AFTER="network.target lxd.service"
fi
SERVICE_FILE="/etc/systemd/system/easy-lxd.service"
if [ -w /etc/systemd/system ] 2>/dev/null || [ "$(id -u)" -eq 0 ]; then
  cat > "$SERVICE_FILE" << SVCEOF
[Unit]
Description=Easy LXD UI
After=${LXD_AFTER}

[Service]
Type=simple
ExecStart=${INSTALL_DIR}/easy-lxd
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
SVCEOF
  systemctl daemon-reload
  systemctl enable easy-lxd
  systemctl restart easy-lxd
  echo "Systemd サービスをインストールし起動しました"
else
  echo ""
  echo "NOTE: root 権限がないため systemd サービスを作成できません。"
  echo "手動起動: setsid ${INSTALL_DIR}/easy-lxd </dev/null > /tmp/easy-lxd.log 2>&1 &"
fi

# --- Tailscale Serve (cachy-UI 経由では不要なためスキップ可) ---
TAILSCALE_PORT=$PORT
TAILSCALE_DOMAIN=""
if [ "$SKIP_SERVE" = "1" ]; then
  echo ""
  echo "cachy-UI の /easylxd/ プロキシ経由で利用するため別ポートは公開しません。"
else
  # Serve 登録の失敗 (未ログイン等) でインストール全体を失敗扱いにしない。
  # サービス本体は既に起動しているため、Serve だけ後から手動登録できる。
  echo ""
  echo "Tailscale Serve を設定中..."
  # 冪等性確保のため一旦offにしてから再登録（tailscale serve reset は使わない）
  tailscale serve --https="${TAILSCALE_PORT}" off >/dev/null 2>&1 || true
  if tailscale serve --bg --https="${TAILSCALE_PORT}" "http://127.0.0.1:${PORT}"; then
    echo "Tailscale Serve を登録しました"
  else
    echo "WARNING: Tailscale Serve の登録に失敗しました (未ログインの可能性があります)。"
    echo "         'tailscale up' でログイン後、以下で手動登録してください:"
    echo "           tailscale serve --bg --https=${TAILSCALE_PORT} http://127.0.0.1:${PORT}"
  fi

  if command -v jq &>/dev/null; then
    TAILSCALE_DOMAIN=$(tailscale status --json | jq -r '.Self.DNSName' | sed 's/\.$//')
  else
    TAILSCALE_DOMAIN=$(tailscale status --json | python3 -c "import json,sys;print(json.load(sys.stdin)['Self']['DNSName'].rstrip('.'))" 2>/dev/null || echo "")
  fi

  if [ -n "$TAILSCALE_DOMAIN" ]; then
    echo "Tailscale Serve 設定完了: https://${TAILSCALE_DOMAIN}:${TAILSCALE_PORT}"
  else
    echo "WARNING: Tailscale ドメインの取得に失敗しました。'tailscale serve status' で確認してください。"
  fi
fi

echo ""
echo "=== インストール完了 ==="
echo "  Bin:   ${INSTALL_DIR}/easy-lxd (Rust musl 静的バイナリ)"
if [ -n "$TAILSCALE_DOMAIN" ]; then
  echo "  URL:   https://${TAILSCALE_DOMAIN}:${TAILSCALE_PORT}  (Tailnet内のみ)"
else
  echo "  URL:   tailscale serve status で確認してください"
fi
echo "  Dir:   ${INSTALL_DIR}"

# --- 起動確認 (応答が無ければ原因切り分けの手がかりを表示) ---
echo ""
echo "起動を確認中..."
if systemctl is-active --quiet easy-lxd 2>/dev/null \
  && curl -fsSL -m 10 "http://127.0.0.1:${PORT}/api/instances" >/dev/null 2>&1; then
  echo "起動確認 OK: http://127.0.0.1:${PORT} が応答しました"
else
  echo "WARNING: easy-lxd サービスが応答しません。以下で原因を確認してください:"
  echo "  systemctl status easy-lxd"
  echo "  journalctl -u easy-lxd -n 50"
  echo "  lxc info / lxc list (LXD デーモンの状態)"
fi
echo ""
