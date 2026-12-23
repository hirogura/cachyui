#!/bin/bash
set -euo pipefail

# --- yes/noプロンプト関数 ---
ask_yn() {
    local prompt="$1"
    local answer
    while true; do
        read -rp "$prompt [y/n]: " answer
        case "$answer" in
            [Yy]*) return 0 ;;
            [Nn]*) return 1 ;;
            *) echo "y か n で答えてください。" ;;
        esac
    done
}

# デーモンが起動しているかだけを確認する。
# 注意: `tailscale status` は未ログインでも非ゼロを返すため、ここでは使わない
# (認証前のこの時点では「コマンドを受け付けない」と誤判定してしまう)。
tailscaled_ready() {
    sudo systemctl is-active --quiet tailscaled.service 2>/dev/null
}

# 起動直後にサービスが active になるまで少し待つ
wait_tailscaled() {
    for _ in {1..15}; do
        tailscaled_ready && return 0
        sleep 1
    done
    return 1
}

sudo timedatectl set-timezone Asia/Tokyo
# 同期後に互換ガードで判定し、LXD が壊れる既知の sqlite だけその回は除外する
# (恒常的な IgnorePkg ではない。再インストール時に導入済みガードがあれば使う)
sudo pacman -Sy --noconfirm
IGNORE_ARGS=""
if [ -x /usr/local/lib/cachyui/simdjson-node-guard.sh ] \
   && grep -q -e '--ignore-args' /usr/local/lib/cachyui/simdjson-node-guard.sh; then
  IGNORE_ARGS=$(/usr/local/lib/cachyui/simdjson-node-guard.sh --ignore-args || true)
fi
# shellcheck disable=SC2086
sudo pacman -Su --needed --noconfirm $IGNORE_ARGS curl git

# --- Tailscale インストール ---
curl -fsSL https://tailscale.com/install.sh | sudo sh

# 公式インストーラはパッケージを入れるだけでサービスを起動しないことがある。
# スナップショット復元直後も service が停止したままになり、
# `tailscale up` が「failed to connect to local tailscaled」で失敗する。
# authkey の入力より前に必ずデーモンを起動しておく。
if command -v systemctl &>/dev/null && ! tailscaled_ready; then
    echo "[info] tailscaled.service を起動します..."
    sudo systemctl enable --now tailscaled.service 2>/dev/null || \
        echo "[warn] tailscaled.service の起動に失敗しました。'sudo systemctl status tailscaled' を確認してください。"
    if ! wait_tailscaled; then
        echo "[warn] tailscaled.service が起動していません。'sudo systemctl status tailscaled' を確認してください。"
    fi
fi

echo ""
if ask_yn "Tailscale の authkey がありますか？"; then
    USE_TS_AUTHKEY=true
else
    USE_TS_AUTHKEY=false
fi

echo ""
if [ "$USE_TS_AUTHKEY" = true ]; then
    # authkey認証に失敗した場合は、別のキー再試行かブラウザ認証かを選択させる
    while true; do
        read -rsp "authkey を入力してください（tskeyから始まる文字列。入力は非表示）: " TS_AUTHKEY
        echo ""
        if [ -z "${TS_AUTHKEY:-}" ]; then
            echo "authkey が空です。もう一度入力してください。"
            continue
        fi
        if sudo tailscale up --authkey="$TS_AUTHKEY"; then
            unset TS_AUTHKEY
            break
        fi
        unset TS_AUTHKEY
        echo ""
        # `tailscale up` の失敗には authkey 以外 (デーモン未起動など) も含まれるので切り分ける。
        if ! tailscaled_ready; then
            echo "[error] tailscaled に接続できません。authkey の問題ではありません。"
            echo "        'sudo systemctl status tailscaled' / 'sudo journalctl -u tailscaled -n 50' を確認してください。"
            echo "[info] tailscaled.service の再起動を試みます..."
            if command -v systemctl &>/dev/null; then
                sudo systemctl restart tailscaled.service 2>/dev/null || true
                if wait_tailscaled; then
                    echo "[info] tailscaled が起動しました。authkey を再入力してください。"
                else
                    echo "[warn] tailscaled がまだ起動していません。上記のログを確認してください。"
                fi
            fi
        else
            echo "[error] Tailscale の認証に失敗しました（authkey が無効・期限切れの可能性があります）。"
        fi
        echo "次の方法を選択してください:"
        echo "  1) 別の Tailscale Auth key を試す"
        echo "  2) 通常の Webブラウザ認証をする"
        choice=""
        while true; do
            read -rp "選択 [1/2]: " choice
            case "$choice" in
                1|2) break ;;
                *) echo "1 か 2 で答えてください。" ;;
            esac
        done
        if [ "$choice" = "2" ]; then
            echo "[info] Webブラウザ認証フローを開始します"
            sudo tailscale up
            break
        fi
        echo "[info] 別の authkey を入力してください"
    done
else
    echo "[info] authkey未入力のためブラウザ認証フローを開始します"
    sudo tailscale up
fi

# --- cachy-UI セットアップ ---
# ブートストラップ用のクローンは一時ディレクトリに置き、作業ディレクトリを汚さない。
# アプリ本体は setup.sh が $HOME/workspace/cachyui/cachyui-main へデプロイする。
BOOTSTRAP_DIR=$(mktemp -d)
trap 'rm -rf "${BOOTSTRAP_DIR:?}"' EXIT
git clone --depth 1 https://github.com/hirogura/cachyui.git "$BOOTSTRAP_DIR"
sudo bash "$BOOTSTRAP_DIR/setup.sh"