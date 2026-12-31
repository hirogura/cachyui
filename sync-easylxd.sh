#!/usr/bin/env bash
# cachy-UI に同梱された Easy LXD ソースをインストール先へ反映する。
# node_modules / apps.json / dtv.json（ランタイムデータ）はそのまま残し、ソースファイルだけ上書きする。
# サーバーは Rust 版のため、反映先で cargo build --release してバイナリを配置する。
set -euo pipefail

# sudo 経由でも対象ユーザーのホームを使う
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

SRC="$TARGET_HOME/workspace/cachyui/cachyui-main/easylxd"
NEW_DEST="$TARGET_HOME/workspace/easylxd/easylxd-main"
LEGACY_DEST="/opt/easy-lxd"

[[ -d "$SRC" ]] || { echo "同梱ソースが見つかりません: $SRC" >&2; exit 1; }
if [[ -d "$NEW_DEST" ]]; then
  DEST="$NEW_DEST"
elif [[ -d "$LEGACY_DEST" ]]; then
  DEST="$LEGACY_DEST"
else
  echo "Easy LXD のインストール先が見つかりません。先にインストールしてください。" >&2
  exit 1
fi

# sudo 経由では対象ユーザーの ~/.cargo/bin が PATH に無いことがある
export PATH="$TARGET_HOME/.cargo/bin:$PATH"
command -v cargo >/dev/null 2>&1 || {
  echo "cargo が見つかりません。Rustツールチェーンをインストールしてください (例: sudo pacman -S rustup && rustup default stable)。" >&2
  exit 1
}

echo "同梱ソースを反映します: $SRC -> $DEST"
tar -C "$SRC" --exclude=node_modules --exclude=rust/target --exclude=easy-lxd --exclude=apps.json --exclude=dtv.json -cf - . | tar -C "$DEST" -xf -

echo "Rust版 Easy LXD をビルドします..."
# rustup のツールチェーンは対象ユーザー側にあるため、root 実行時はそのユーザーでビルドする
if [[ "$(id -u)" -eq 0 && -n "$PRIMARY_USER" && "$PRIMARY_USER" != "root" ]]; then
  runuser -u "$PRIMARY_USER" -- env HOME="$TARGET_HOME" PATH="$TARGET_HOME/.cargo/bin:/usr/local/bin:/usr/bin:/bin" bash -c "cd '$DEST/rust' && cargo build --release"
else
  (cd "$DEST/rust" && cargo build --release)
fi
install -m 0755 "$DEST/rust/target/release/easy-lxd" "$DEST/easy-lxd"

systemctl restart easy-lxd.service
echo "Easy LXD (Rust版) を反映し、サービスを再起動しました。"
