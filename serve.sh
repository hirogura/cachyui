#!/usr/bin/env bash
# このフォルダのコピーを開発用に 127.0.0.1:5555 で起動する。
# LAN には公開せず、Tailscale Serve 経由でのみ HTTPS 公開する。
set -euo pipefail

cd "$(dirname "$0")"
exec venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 5555
