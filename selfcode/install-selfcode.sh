#!/usr/bin/env bash
# ============================================================
# selfcode インストールスクリプト
#
# GitHub (https://github.com/hirogura/selfcode) からソースを取得して
# インストールします。opencode / freebuff / Antigravity CLI (agy) は
# インストール後に selfcode アプリ上からインストールしてください。
#
# systemd サービス登録と Tailscale serve 設定は自動で行われます。
#
# 使い方:
#   sudo bash install-selfcode.sh [インストール先ディレクトリ]
#
#   例:
#   sudo bash install-selfcode.sh                 # ~/workspace/selfcode/selfcode-main に導入
#   sudo bash install-selfcode.sh /srv/selfcode   # 別の場所に導入
# ============================================================
set -euo pipefail

# SELFCODE_REPO_URL でフォーク等への付け替え可（既定は本家 selfcode。CachyOS も同一スクリプトを使う）
REPO_URL="${SELFCODE_REPO_URL:-https://github.com/hirogura/selfcode.git}"
BRANCH="main"
# cachy-UI に同梱されたソースから導入する場合は SELFCODE_LOCAL_SRC にそのディレクトリを指定する。
# この場合は git clone せずローカルのファイルをコピーする。
LOCAL_SRC="${SELFCODE_LOCAL_SRC:-}"
# cachy-UI の /selfcode/ プロキシ経由で使うため、別ポート (3339) の公開は不要。
SKIP_SERVE="${SELFCODE_SKIP_SERVE:-0}"
# インストール先はプライマリユーザーのホーム配下の専用 workspace にする。
# cachy-UI の git ワークスペース外に置く。サーバーは Rust バイナリ (musl 静的リンク)。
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
DEFAULT_DIR="$TARGET_HOME/workspace/selfcode/selfcode-main"
# beacon.sh (Agent Beacon) のデータ置き場。BEACON_DATA_DIR 環境変数で上書き可（sudo -E で引き継ぎ）
BEACON_DATA_DIR="${BEACON_DATA_DIR:-$TARGET_HOME/workspace/selfcode/data/beacon}"

# ---- 引数解析 ----
INSTALL_DIR="$DEFAULT_DIR"
FORCE=0
for arg in "$@"; do
  case "$arg" in
    -h|--help)
      echo "使い方: sudo bash install-selfcode.sh [オプション] [インストール先ディレクトリ]"
      echo "  -f, --force  ローカルの変更を破棄して強制的に最新版に更新する"
      exit 0
      ;;
    -y|--yes)
      # 確認なしで進める（このスクリプト自体に対話入力は無いため何もしない）
      ;;
    -f|--force)
      FORCE=1
      ;;
    *) INSTALL_DIR="$arg" ;;
  esac
done

# ---- 表示ヘルパー ----
info() { printf '\033[1;32m[install]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[install]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[install]\033[0m %s\n' "$*" >&2; exit 1; }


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

# ---- 前提条件チェック（Ubuntu/Debian と Arch/CachyOS を自動判別） ----
pkg_install_hint() {
  if command -v pacman >/dev/null 2>&1; then
    echo "sudo pacman -S --needed --noconfirm git curl python"
  elif command -v apt-get >/dev/null 2>&1; then
    echo "sudo apt-get install -y git curl python3"
  else
    echo "パッケージマネージャで git / curl / python3 をインストール"
  fi
}
# ---- 足りない前提パッケージの自動インストール ----
# Debian/Ubuntu 系では eatmydata が使えれば apt の fsync 待ちが消え、
# 大量の .deb 展開 (node 関連パッケージなど) が大幅に速くなる。
MISSING=""
for cmd in git curl python3; do
  command -v "$cmd" >/dev/null 2>&1 || MISSING="$MISSING $cmd"
done
if [ -n "$MISSING" ]; then
  map_pkgs() {
    PKGS=""
    for cmd in $MISSING; do
      case "$cmd" in
        python3) PKGS="$PKGS $1" ;;
        *) PKGS="$PKGS $cmd" ;;
      esac
    done
  }
  if command -v apt-get >/dev/null 2>&1; then
    map_pkgs python3
    info "不足している依存パッケージをインストール中:$PKGS"
    command -v eatmydata >/dev/null 2>&1 || maybe_sudo apt-get install -y eatmydata >/dev/null
    if command -v eatmydata >/dev/null 2>&1; then
      maybe_sudo eatmydata apt-get install -y $PKGS
    else
      maybe_sudo apt-get install -y $PKGS
    fi
  elif command -v pacman >/dev/null 2>&1; then
    map_pkgs python
    info "不足している依存パッケージをインストール中:$PKGS"
    maybe_sudo pacman -S --needed --noconfirm $PKGS
  else
    die "不足コマンド:$MISSING 先にインストールしてください (例: $(pkg_install_hint))"
  fi
fi

info "インストール先: $INSTALL_DIR"
if [ -n "$LOCAL_SRC" ]; then
  info "ソース: ローカル同梱 ($LOCAL_SRC)"
else
  info "リポジトリ: $REPO_URL"
fi

# ---- ソース取得（同梱ソースのコピー、またはリポジトリから取得） ----
if [ -n "$LOCAL_SRC" ]; then
  [ -f "$LOCAL_SRC/public/index.html" ] || die "同梱ソースが見つかりません: $LOCAL_SRC"
  maybe_sudo mkdir -p "$INSTALL_DIR"
  maybe_sudo tar -C "$LOCAL_SRC" --exclude=node_modules --exclude=rust/target --exclude=selfcode -cf - . | maybe_sudo tar -C "$INSTALL_DIR" -xf -
elif [ -d "$INSTALL_DIR/.git" ]; then
  warn "$INSTALL_DIR に既存のクローンがあります。最新版に更新します。"
  git -C "$INSTALL_DIR" fetch origin "$BRANCH"
  git -C "$INSTALL_DIR" checkout "$BRANCH"
  if [ "$FORCE" -eq 1 ]; then
    warn "--force 指定のためローカルの変更を破棄して最新版に合わせます。"
    git -C "$INSTALL_DIR" reset --hard "origin/$BRANCH"
  else
    git -C "$INSTALL_DIR" pull --ff-only origin "$BRANCH"
  fi
else
  maybe_sudo mkdir -p "$(dirname "$INSTALL_DIR")"
  maybe_sudo git clone --branch "$BRANCH" --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

# ---- Rust バイナリ取得 (Release 優先、無ければ cargo build) ----
fetch_rust_binary "selfcode-x86_64-unknown-linux-musl" "$INSTALL_DIR/selfcode" "$INSTALL_DIR/rust" "selfcode" \
  || die "Rustバイナリの取得に失敗しました"

# ---- フロント資産 (monaco / xterm) ----
# npm は使わず、npm レジストリの tarball を直接取得して node_modules へ展開する。
fetch_npm_tarball() {
  local pkg="$1" ver="$2" dest="$3"
  if [ -d "$dest" ] && [ -n "$(ls -A "$dest" 2>/dev/null)" ]; then
    info "フロント資産は取得済みのためスキップ: $pkg"
    return 0
  fi
  local name="${pkg##*/}"
  local url="https://registry.npmjs.org/${pkg}/-/${name}-${ver}.tgz"
  local tmp
  tmp="$(mktemp)"
  info "フロント資産を取得中: $pkg@$ver"
  curl -fsSL -o "$tmp" "$url" || die "フロント資産の取得に失敗しました: $url"
  maybe_sudo mkdir -p "$dest"
  maybe_sudo tar -xzf "$tmp" --strip-components=1 -C "$dest"
  rm -f "$tmp"
}
fetch_npm_tarball "monaco-editor" "0.52.2" "$INSTALL_DIR/node_modules/monaco-editor"
fetch_npm_tarball "@xterm/xterm" "6.0.0" "$INSTALL_DIR/node_modules/@xterm/xterm"
fetch_npm_tarball "@xterm/addon-fit" "0.11.0" "$INSTALL_DIR/node_modules/@xterm/addon-fit"

# ---- systemd サービス登録（自動） ----
if [ -d /etc/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
  info "systemd サービス (selfcode.service) を登録中..."
  UNIT_SRC="$INSTALL_DIR/selfcode.service"
  UNIT_DST="/etc/systemd/system/selfcode.service"
  # インストール先に関わらず WorkingDirectory / ExecStart を実際のパスに置き換える
  tmp="$(mktemp)"
  sed -e "s|__SELFCODE_DIR__|$INSTALL_DIR|g" \
      -e "s|__BEACON_DATA_DIR__|$BEACON_DATA_DIR|g" "$UNIT_SRC" > "$tmp"
  maybe_sudo install -m 644 "$tmp" "$UNIT_DST"
  rm -f "$tmp"
  maybe_sudo systemctl daemon-reload
  maybe_sudo systemctl enable --now selfcode
  info "selfcode サービスを起動しました"
  # beacon.sh (Agent Beacon) のデータ置き場（BEACON_DATA_DIR）をユニットにも反映する
  # （既存環境への上書きインストール時はユニットが古い場合があるため、無ければ追記する）
  if ! grep -q '^Environment=BEACON_DATA_DIR=' /etc/systemd/system/selfcode.service 2>/dev/null; then
    info "BEACON_DATA_DIR を selfcode.service に追記中..."
    maybe_sudo sh -c "printf 'Environment=BEACON_DATA_DIR=%s\n' '$BEACON_DATA_DIR' >> /etc/systemd/system/selfcode.service"
    maybe_sudo systemctl daemon-reload
  fi
else
  warn "systemd が見つかりません。手動起動は README.md を参照してください。"
fi

# ---- beacon.sh (Agent Beacon) のデータ置き場と環境変数の準備 ----
# beacon CLI 自体は selfcode アプリ上の「AI設定 → beacon.sh」カードからオンデマンドで
# インストールできるため、ここでは収集データの置き場作成と環境変数の永続化のみ行う。
maybe_sudo mkdir -p "$BEACON_DATA_DIR"
info "beacon.sh データ置き場を確保しました: $BEACON_DATA_DIR"
# /etc/environment に永続化（systemd / シェルの両方で BEACON_DATA_DIR を参照できるようにする）
if [ -d /etc ]; then
  if grep -q '^BEACON_DATA_DIR=' /etc/environment 2>/dev/null; then
    info "BEACON_DATA_DIR を /etc/environment で更新中..."
    maybe_sudo sed -i "s|^BEACON_DATA_DIR=.*|BEACON_DATA_DIR=$BEACON_DATA_DIR|" /etc/environment
  else
    info "BEACON_DATA_DIR を /etc/environment に永続化中..."
    maybe_sudo sh -c "printf 'BEACON_DATA_DIR=%s\n' '$BEACON_DATA_DIR' >> /etc/environment"
  fi
fi

# ---- Tailscale serve（自動設定。cachy-UI 経由では不要なためスキップ可） ----
TAILNET_URL=""
if [ "$SKIP_SERVE" != "1" ] && command -v tailscale >/dev/null 2>&1 && tailscale status >/dev/null 2>&1; then
  TAILNET_DNS=""
  TAILNET_DNS="$(tailscale status --json 2>/dev/null | python3 -c "import json,sys; print(json.load(sys.stdin)['Self']['DNSName'].rstrip('.'))" 2>/dev/null || true)"
  if [ -n "$TAILNET_DNS" ]; then
    info "Tailscale serve を設定中..."
    if tailscale serve --bg --https=3339 http://127.0.0.1:3339 2>/dev/null; then
      TAILNET_URL="https://$TAILNET_DNS:3339"
      info "Tailscale serve を設定しました: $TAILNET_URL"
    else
      warn "tailscale serve の設定に失敗しました。次を実行してください: sudo tailscale serve --bg --https=3339 http://127.0.0.1:3339"
    fi
  else
    warn "Tailnet アドレスを取得できませんでした。serve 設定は手動で行ってください。"
  fi
else
  warn "Tailscale が見つかりません。tailscale serve 設定は手動で行ってください。"
fi

# ---- 完了表示 ----
if [ -n "$TAILNET_URL" ]; then
  BROWSER_LINE=" ブラウザ       : $TAILNET_URL"
  SCOPE_LINE=" 公開範囲       : Tailnet 内のみ（LAN 非公開・https）"
  SERVE_HINT=""
elif [ "$SKIP_SERVE" = "1" ]; then
  BROWSER_LINE=" ブラウザ       : cachy-UI の右ペイン (selfcode タブ) から利用"
  SCOPE_LINE=" 公開範囲       : cachy-UI と同じポート経由（別ポートの公開なし）"
  SERVE_HINT=""
else
  BROWSER_LINE=" ブラウザ       : http://localhost:3339"
  SCOPE_LINE=" 公開範囲       : このマシンのみ（Tailscale serve 未設定）"
  SERVE_HINT=" Tailnet 公開   : sudo tailscale serve --bg --https=3339 http://127.0.0.1:3339"
fi
cat <<EOF

============================================
 selfcode のインストールが完了しました
--------------------------------------------
 インストール先 : $INSTALL_DIR
 ポート         : 3339 (PORT 環境変数で変更可)
$BROWSER_LINE
$SCOPE_LINE$SERVE_HINT
 beacon データ  : $BEACON_DATA_DIR (BEACON_DATA_DIR)

 ログ           : journalctl -u selfcode -f
 停止/再起動    : sudo systemctl stop|restart selfcode
 アンインストール: README.md の「アンインストール」を参照
============================================
EOF
