#!/bin/bash
# ============================================================
# simdjson / nodejs / LXD 互換ガード (cachy-UI)
# ============================================================
# cachyupdate (pacman -Syu) には、更新直後に壊れる依存が2種類ある。
#   1. simdjson の SONAME 変更: 旧 SONAME にリンクされた /usr/bin/node が
#      起動できなくなり、selfcode / easy-lxd が起動不能になる。
#   2. sqlite 等の更新: LXD (dqlite) が新しい sqlite で起動時にクラッシュし、
#      lxd.service の start-post (waitready) が10分間詰まることで、
#      後続の easy-lxd の起動もブロックされる。
# pacman の依存はパッケージ名単位のため、いずれも自動検出されない
# (rebuild-detector のフックは警告のみで復旧はしない)。
#
# このスクリプトは次の条件付き復旧を行う (正常なときは何もしない):
#   A. node が必要とする libsimdjson の SONAME を ldd で確認し、不足している
#      場合のみ、その SONAME を含むキャッシュ済み simdjson へ pacman -U で
#      合わせ直し、selfcode / easy-lxd を再起動する。
#   B. (--lxd-check のとき) LXD を再起動/起動して確認し、クラッシュする場合は
#      LXD データベースをバックアップしたうえで、キャッシュ内の旧 sqlite へ
#      pacman -U で戻して起動し直す。
#   C. selfcode / easy-lxd が有効化済みなのに起動していない場合は起動する。
# いずれもバージョンは固定せずキャッシュから選択し、IgnorePkg は設定しない。
#
# 実行経路:
#   1. ALPM フック (99-cachyui-simdjson-guard.hook / 99-cachyui-lxd-guard.hook) の
#      PostTransaction から --schedule モードで呼ばれ、systemd transient unit
#      経由で実行される (pacman ロック保持中にネストで pacman を呼ばないため)。
#   2. 起動時チェック用 systemd サービス (cachyui-guard-lxd.service) から
#      --lxd-check 付きで実行される (再起動後に初めて顕在化する障害向け)。
#   3. cachy-UI の各更新 API / ターミナル版 Cachy-Update から直接呼ばれる。
# setup.sh が /usr/local/lib/cachyui/simdjson-node-guard.sh へ配置する。
#
# 環境変数による上書き (テスト用。既定値は本番パス):
#   SIMDJSON_GUARD_NODE      対象 node (既定: /usr/bin/node)
#   SIMDJSON_GUARD_CACHE     pacman キャッシュ (既定: /var/cache/pacman/pkg)
#   SIMDJSON_GUARD_LOCK      pacman ロックファイル (既定: /var/lib/pacman/db.lck)
#   SIMDJSON_GUARD_SERVICES  対象サービス (空白区切り)
#   SIMDJSON_GUARD_WAIT      ロック解放待ちの上限秒 (既定: 180)
#   SIMDJSON_GUARD_LXD_WAIT  LXD 起動完了待ちの上限秒 (既定: 120)
# ============================================================

set -u

NODE_BIN="${SIMDJSON_GUARD_NODE:-/usr/bin/node}"
CACHE_DIR="${SIMDJSON_GUARD_CACHE:-/var/cache/pacman/pkg}"
LOCK_FILE="${SIMDJSON_GUARD_LOCK:-/var/lib/pacman/db.lck}"
SERVICES="${SIMDJSON_GUARD_SERVICES:-selfcode.service easy-lxd.service}"
MAX_WAIT="${SIMDJSON_GUARD_WAIT:-180}"
LXD_WAIT="${SIMDJSON_GUARD_LXD_WAIT:-120}"
LXD_SERVICE="lxd.service"
LXD_SOCKET="lxd.socket"
LXD_DB_DIR="/var/lib/lxd/database"
SCHEDULE=0
LXD_CHECK=0
for arg in "$@"; do
  case "$arg" in
    --schedule) SCHEDULE=1 ;;
    --lxd-check) LXD_CHECK=1 ;;
  esac
done
if [ "$LXD_CHECK" = 1 ]; then
  UNIT_NAME="cachyui-lxd-guard"
else
  UNIT_NAME="cachyui-simdjson-guard"
fi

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
if [ "$SCHEDULE" = 1 ]; then
  SELF="$(readlink -f "$0" 2>/dev/null || echo "$0")"
  if systemctl is-active --quiet "${UNIT_NAME}.service" 2>/dev/null; then
    log "ガード (${UNIT_NAME}) は既に実行中のためスケジュールをスキップします"
    exit 0
  fi
  RUN_ARGS=()
  [ "$LXD_CHECK" = 1 ] && RUN_ARGS+=(--lxd-check)
  if command -v systemd-run >/dev/null 2>&1 \
     && systemd-run --collect --unit="$UNIT_NAME" "$SELF" "${RUN_ARGS[@]}" >/dev/null 2>&1; then
    exit 0
  fi
  # systemd-run が使えない環境では少し遅らせて直接起動を試みる
  log "systemd-run でのスケジュールに失敗しました。遅延起動を試みます"
  # shellcheck disable=SC2068
  ( sleep 5; "$SELF" ${RUN_ARGS[@]+${RUN_ARGS[@]}} ) >/dev/null 2>&1 &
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

RESULT=0

# ============================================================
# A. simdjson / nodejs
# ============================================================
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
  # simdjson-2:5.4.1-1.1-x86_64_v3.pkg.tar.zst -> 2:5.4.1-1.1
  local b="${1##*/}"
  b="${b#*-}"
  b="${b%.pkg.tar.*}"
  b="${b%-*}"
  printf '%s' "$b"
}

ver_cmp() {
  # $1 $2 を vercmp で比較した結果 (-1/0/1) を出力
  if command -v vercmp >/dev/null 2>&1; then
    vercmp "$1" "$2" 2>/dev/null || echo 0
  else
    if [ "$1" \< "$2" ]; then echo -1; elif [ "$1" \> "$2" ]; then echo 1; else echo 0; fi
  fi
}

fix_simdjson() {
  local needed candidate="" candidate_ver="" pkg ver cmp still svc
  needed="$(missing_soname)"
  if [ -z "$needed" ]; then
    log "nodejs は正常です (不足している libsimdjson はありません)"
    return 0
  fi
  log "nodejs に ${needed} が不足しています。キャッシュから該当版を探します"
  for pkg in "$CACHE_DIR"/simdjson-*.pkg.tar.*; do
    [ -e "$pkg" ] || continue
    case "$pkg" in
      *.sig) continue ;;
    esac
    pkg_contains "$pkg" "usr/lib/${needed}" || continue
    ver="$(pkg_version "$pkg")"
    if [ -z "$candidate" ] || [ "$(ver_cmp "$candidate_ver" "$ver")" = "-1" ]; then
      candidate="$pkg"; candidate_ver="$ver"
    fi
  done
  if [ -z "$candidate" ]; then
    log "エラー: ${needed} を含む simdjson のキャッシュがありません (${CACHE_DIR}/ を確認してください)"
    return 1
  fi
  log "simdjson を ${candidate} に合わせます"
  # shellcheck disable=SC2086
  if ! $SUDO pacman -U --noconfirm "$candidate"; then
    log "エラー: pacman -U による simdjson の合わせ直しに失敗しました"
    return 1
  fi
  still="$(missing_soname)"
  if [ -n "$still" ]; then
    log "エラー: 合わせ直し後も ${still} が不足しています"
    return 1
  fi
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
  return 0
}

fix_simdjson || RESULT=1

# ============================================================
# B. LXD / sqlite (--lxd-check のときだけ)
# ============================================================
lxd_start_attempt() {
  # $1=start|restart。start-post (waitready) でクライアントが長く待つため背景で投げてポーリングする。
  # restart の場合は「active になった」だけでは成功にしない (ジョブ開始直後は
  # 旧デーモンがまだ active のため)。メインプロセスが入れ替わるまで待つ。
  # クラッシュは start-post 中にデーモンが死んでいることで検知する
  # (waitready のタイムアウトまで待たない)。
  local action="${1:-start}" oldpid="" state sub mainpid result waited=0 limit="$LXD_WAIT"
  oldpid="$(systemctl show "$LXD_SERVICE" -p MainPID --value 2>/dev/null)"
  # shellcheck disable=SC2086
  setsid timeout 30 $SUDO systemctl "$action" "$LXD_SERVICE" >/dev/null 2>&1 </dev/null &
  while [ "$waited" -lt "$limit" ]; do
    state="$(systemctl show "$LXD_SERVICE" -p ActiveState --value 2>/dev/null)"
    sub="$(systemctl show "$LXD_SERVICE" -p SubState --value 2>/dev/null)"
    mainpid="$(systemctl show "$LXD_SERVICE" -p MainPID --value 2>/dev/null)"
    result="$(systemctl show "$LXD_SERVICE" -p Result --value 2>/dev/null)"
    if [ "$state" = "active" ]; then
      if [ "$action" = "start" ]; then
        return 0
      fi
      if [ -n "$mainpid" ] && [ "$mainpid" != "0" ] && [ "$mainpid" != "$oldpid" ]; then
        return 0
      fi
    fi
    # 起動直後は前回のクラッシュ状態 (failed / 死んだ MainPID) が残ることがあるため、
    # クラッシュ判定は数秒待ってから行う (本物のクラッシュでは start-post のまま進まない)
    [ "$state" = "failed" ] && [ "$waited" -ge 6 ] && return 1
    if [ "$sub" = "start-post" ] && [ -n "$mainpid" ] && [ "$mainpid" != "0" ] \
       && ! kill -0 "$mainpid" 2>/dev/null && [ "$waited" -ge 6 ]; then
      return 1
    fi
    # デーモンがクラッシュした痕跡 (core-dump) がある場合も即失敗とする
    # (ただし新しいデーモンが起動中のときは前回の Result が残るため、MainPID 不在時のみ。
    #  起動直後の一瞬は MainPID がまだ 0 のことがあるため数秒待ってから判定する)
    if [ "$sub" = "start-post" ] && [ "$result" = "core-dump" ] && [ "$mainpid" = "0" ] \
       && [ "$waited" -ge 6 ]; then
      return 1
    fi
    # start-post で MainPID が無いまま=デーモン不在 (クラッシュ後に消えた状態)
    if [ "$sub" = "start-post" ] && [ "$mainpid" = "0" ] && [ "$waited" -ge 10 ]; then
      return 1
    fi
    sleep 2
    waited=$((waited + 2))
  done
  state="$(systemctl show "$LXD_SERVICE" -p ActiveState --value 2>/dev/null)"
  mainpid="$(systemctl show "$LXD_SERVICE" -p MainPID --value 2>/dev/null)"
  [ "$state" = "active" ] && { [ "$action" = "start" ] || [ "$mainpid" != "$oldpid" ]; }
}

fix_lxd() {
  if ! systemctl cat "$LXD_SERVICE" >/dev/null 2>&1; then
    log "LXD は導入されていません。LXD チェックをスキップします"
    return 0
  fi
  if ! systemctl is-enabled --quiet "$LXD_SERVICE" 2>/dev/null \
     && ! systemctl is-enabled --quiet "$LXD_SOCKET" 2>/dev/null; then
    log "LXD は無効化されているため LXD チェックをスキップします"
    return 0
  fi

  if systemctl is-active --quiet "$LXD_SERVICE" 2>/dev/null; then
    log "LXD を再起動して新しいライブラリで起動するか確認します (コンテナは停止しません)"
    if lxd_start_attempt restart; then
      log "LXD は正常に再起動できました"
      return 0
    fi
  else
    log "LXD が起動していないため起動を試みます"
    if lxd_start_attempt start; then
      log "LXD を起動できました"
      return 0
    fi
  fi

  log "LXD が起動できませんでした。詰まっている起動を止め、旧 sqlite への切り戻しを試みます"
  # shellcheck disable=SC2086
  $SUDO systemctl stop "$LXD_SOCKET" >/dev/null 2>&1 || true
  # shellcheck disable=SC2086
  $SUDO systemctl stop "$LXD_SERVICE" >/dev/null 2>&1 || true
  sleep 2

  if [ -d "$LXD_DB_DIR" ]; then
    local backup="/root/lxd-database-backup-$(date +%Y%m%d%H%M%S)"
    if cp -a "$LXD_DB_DIR" "$backup" 2>/dev/null; then
      log "LXD データベースを ${backup} にバックアップしました"
    fi
  fi

  local installed_ver candidate="" candidate_ver="" pkg ver
  installed_ver="$(pacman -Q sqlite 2>/dev/null | awk '{print $2}')"
  if [ -n "$installed_ver" ]; then
    for pkg in "$CACHE_DIR"/sqlite-*.pkg.tar.*; do
      [ -e "$pkg" ] || continue
      case "$pkg" in
        *.sig) continue ;;
      esac
      ver="$(pkg_version "$pkg")"
      [ "$(ver_cmp "$ver" "$installed_ver")" = "-1" ] || continue
      if [ -z "$candidate" ] || [ "$(ver_cmp "$candidate_ver" "$ver")" = "-1" ]; then
        candidate="$pkg"; candidate_ver="$ver"
      fi
    done
  fi
  if [ -z "$candidate" ]; then
    log "エラー: 旧 sqlite のキャッシュが無いため切り戻しできません (${CACHE_DIR}/ を確認してください)"
    return 1
  fi

  log "sqlite を ${candidate} に戻します"
  # shellcheck disable=SC2086
  if ! $SUDO pacman -U --noconfirm "$candidate"; then
    log "エラー: pacman -U による sqlite の切り戻しに失敗しました"
    return 1
  fi
  # shellcheck disable=SC2086
  $SUDO systemctl start "$LXD_SOCKET" >/dev/null 2>&1 || true
  if lxd_start_attempt start; then
    log "完了: sqlite を ${candidate_ver} に戻して LXD を復旧しました"
    return 0
  fi
  log "エラー: sqlite を戻しても LXD が起動できません。/var/log/lxd/lxd.log を確認してください"
  return 1
}

if [ "$LXD_CHECK" = 1 ]; then
  fix_lxd || RESULT=1
fi

# ============================================================
# C. selfcode / easy-lxd が有効なのに起動していない場合は起動する
# ============================================================
for svc in $SERVICES; do
  if systemctl is-enabled --quiet "$svc" 2>/dev/null \
     && ! systemctl is-active --quiet "$svc" 2>/dev/null; then
    log "${svc} が起動していないため起動します"
    # shellcheck disable=SC2086
    if timeout 60 $SUDO systemctl start "$svc" >/dev/null 2>&1 \
       && systemctl is-active --quiet "$svc" 2>/dev/null; then
      log "${svc} を起動しました"
    else
      log "警告: ${svc} の起動に失敗しました (systemctl start ${svc} を実行してください)"
    fi
  fi
done

exit "$RESULT"
