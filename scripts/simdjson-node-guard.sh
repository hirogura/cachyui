#!/bin/bash
# ============================================================
# simdjson / nodejs 互換ガード (cachy-UI)
# ============================================================
# cachyupdate (pacman -Syu) で simdjson が更新され SONAME が変わると、
# 旧 SONAME にリンクされた /usr/bin/node が起動できなくなり、
# node 依存の selfcode / easy-lxd サービスが起動不能になる。
# pacman の依存はパッケージ名単位のため、この不整合は自動検出されない
# (rebuild-detector のフックは警告のみで復旧はしない)。
#
# このスクリプトは node が必要とする libsimdjson の SONAME を ldd で確認し、
# 不足している場合のみ、その SONAME を含むキャッシュ済み simdjson
# パッケージへ pacman -U で合わせ直し、selfcode / easy-lxd を再起動する。
# node が正常なときは何もしない (無条件に旧版へ戻すことはしないため、
# nodejs が再ビルド済みの環境で逆に壊すこともない)。
#
# 実行経路:
#   1. ALPM フック (99-cachyui-simdjson-guard.hook) の PostTransaction から
#      --schedule モードで呼ばれ、systemd transient unit 経由で実行される
#      (pacman のロック保持中にネストで pacman を呼ばないため)。
#   2. cachy-UI の各更新 API / ターミナル版 Cachy-Update から直接呼ばれる
#      (フック未導入環境での保険)。
# setup.sh が /usr/local/lib/cachyui/simdjson-node-guard.sh へ配置する。
#
# 環境変数による上書き (テスト用。既定値は本番パス):
#   SIMDJSON_GUARD_NODE      対象 node (既定: /usr/bin/node)
#   SIMDJSON_GUARD_CACHE     pacman キャッシュ (既定: /var/cache/pacman/pkg)
#   SIMDJSON_GUARD_LOCK      pacman ロックファイル (既定: /var/lib/pacman/db.lck)
#   SIMDJSON_GUARD_SERVICES  再起動対象サービス (空白区切り)
#   SIMDJSON_GUARD_WAIT      ロック解放待ちの上限秒 (既定: 180)
# ============================================================

set -u

NODE_BIN="${SIMDJSON_GUARD_NODE:-/usr/bin/node}"
CACHE_DIR="${SIMDJSON_GUARD_CACHE:-/var/cache/pacman/pkg}"
LOCK_FILE="${SIMDJSON_GUARD_LOCK:-/var/lib/pacman/db.lck}"
SERVICES="${SIMDJSON_GUARD_SERVICES:-selfcode.service easy-lxd.service}"
MAX_WAIT="${SIMDJSON_GUARD_WAIT:-180}"
UNIT_NAME="cachyui-simdjson-guard"

log() {
  echo "[simdjson-guard] $*"
  if command -v logger >/dev/null 2>&1; then
    logger -t cachyui-simdjson-guard -- "$*" 2>/dev/null || true
  fi
}

# root 実行が前提 (フック / systemd-run / sudo)。非 root なら sudo を前置する。
SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  if command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
  else
    log "root 権限 (または sudo) が必要です"
    exit 1
  fi
fi

# --- --schedule: pacman フックから transient unit として起動する ---
if [ "${1:-}" = "--schedule" ]; then
  SELF="$(readlink -f "$0" 2>/dev/null || echo "$0")"
  if systemctl is-active --quiet "${UNIT_NAME}.service" 2>/dev/null; then
    log "ガードは既に実行中のためスケジュールをスキップします"
    exit 0
  fi
  if command -v systemd-run >/dev/null 2>&1 \
     && systemd-run --collect --unit="$UNIT_NAME" "$SELF" >/dev/null 2>&1; then
    exit 0
  fi
  # systemd-run が使えない環境では少し遅らせて直接起動を試みる
  log "systemd-run でのスケジュールに失敗しました。遅延起動を試みます"
  ( sleep 5; "$SELF" ) >/dev/null 2>&1 &
  exit 0
fi

# --- pacman ロックが解放されるまで待つ (hook 経由の遅延実行対策) ---
# db.lck が残っているだけでは「使用中」とみなさない (中断やスナップショット
# ロールバックで空の残留ロックが残ることがある)。pacman 実行中、または
# flock でロック保持中のときだけ待つ。
lock_busy() {
  if pgrep -x pacman >/dev/null 2>&1; then
    return 0
  fi
  if [ -e "$LOCK_FILE" ] && command -v flock >/dev/null 2>&1; then
    flock -n "$LOCK_FILE" true >/dev/null 2>&1 || return 0
  fi
  return 1
}
wait=0
while lock_busy && [ "$wait" -lt "$MAX_WAIT" ]; do
  sleep 3
  wait=$((wait + 3))
done
if lock_busy; then
  log "pacman が ${MAX_WAIT}s 待っても終了しないため中止します"
  exit 1
fi
# pacman もロック保持者もいないのに db.lck が残っている場合は残留ロックとして除去する
# (中断やスナップショットからのロールバックで残ることがあり、そのままだと
#  pacman -U 自体が「データベースをロックできません」で失敗するため)
if [ -e "$LOCK_FILE" ] && ! pgrep -x pacman >/dev/null 2>&1; then
  log "残留ロック (${LOCK_FILE}) を除去します (pacman 未実行を確認済み)"
  rm -f "$LOCK_FILE"
fi

# --- node が必要とするが存在しない libsimdjson の SONAME を返す ---
missing_soname() {
  [ -x "$NODE_BIN" ] || return 0
  ldd "$NODE_BIN" 2>/dev/null \
    | awk '/libsimdjson\.so[^ ]* => not found/{print $1; exit}'
}

pkg_contains() {
  # $1=パッケージパス $2=含むべきファイル (usr/lib/libsimdjson.so.NN)
  local listing=""
  listing="$(tar --zstd -tf "$1" 2>/dev/null | head -n 200)" || true
  if [ -z "$listing" ]; then
    listing="$(bsdtar -tf "$1" 2>/dev/null | head -n 200)" || true
  fi
  printf '%s\n' "$listing" | grep -qx "$2"
}

pkg_version() {
  local b="${1##*/}"
  b="${b#simdjson-}"
  b="${b%.pkg.tar.*}"
  b="${b%-*}"
  printf '%s' "$b"
}

needed="$(missing_soname)"
if [ -z "$needed" ]; then
  log "nodejs は正常です (不足している libsimdjson はありません)。何も行いません"
  exit 0
fi
log "nodejs に ${needed} が不足しています。キャッシュから該当版を探します"

# 必要な SONAME を含むキャッシュ済み最新パッケージを選ぶ
candidate=""
candidate_ver=""
for pkg in "$CACHE_DIR"/simdjson-*.pkg.tar.*; do
  [ -e "$pkg" ] || continue
  case "$pkg" in
    *.sig) continue ;;
  esac
  pkg_contains "$pkg" "usr/lib/${needed}" || continue
  ver="$(pkg_version "$pkg")"
  if [ -z "$candidate" ]; then
    candidate="$pkg"; candidate_ver="$ver"; continue
  fi
  if command -v vercmp >/dev/null 2>&1; then
    cmp="$(vercmp "$candidate_ver" "$ver" 2>/dev/null || echo 0)"
  else
    cmp=0
    [ "$ver" \< "$candidate_ver" ] && cmp=-1
    [ "$ver" \> "$candidate_ver" ] && cmp=1
  fi
  if [ "${cmp:-0}" = "-1" ]; then
    candidate="$pkg"; candidate_ver="$ver"
  fi
done

if [ -z "$candidate" ]; then
  log "エラー: ${needed} を含む simdjson のキャッシュがありません (${CACHE_DIR}/ を確認してください)"
  exit 1
fi

log "simdjson を ${candidate} に合わせます"
# shellcheck disable=SC2086
if ! $SUDO pacman -U --noconfirm "$candidate"; then
  log "エラー: pacman -U による simdjson の合わせ直しに失敗しました"
  exit 1
fi

still="$(missing_soname)"
if [ -n "$still" ]; then
  log "エラー: 合わせ直し後も ${still} が不足しています"
  exit 1
fi

# node 依存サービスを再起動する (有効化済み・稼働中だったものだけ)
for svc in $SERVICES; do
  if systemctl is-enabled --quiet "$svc" 2>/dev/null \
     || systemctl is-active --quiet "$svc" 2>/dev/null; then
    # shellcheck disable=SC2086
    if $SUDO systemctl restart "$svc"; then
      log "${svc} を再起動しました"
    else
      log "警告: ${svc} の再起動に失敗しました (systemctl restart ${svc} を実行してください)"
    fi
  fi
done

log "完了: nodejs (${needed}) 互換を復旧しました"
exit 0
