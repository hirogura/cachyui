#!/usr/bin/env bash
# Tailscale Serve で 127.0.0.1:5555 を https://<ホスト名>:5555 として tailnet に公開する。
# 既存の Tailscale Serve 設定は触らず、5555 を追加するだけ。
set -euo pipefail

tailscale serve --bg --https=5555 http://127.0.0.1:5555
