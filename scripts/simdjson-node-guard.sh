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
#   D. (--ignore-args のとき) LXD が既知の壊れた dqlite/sqlite の組み合わせに
#      当たる場合だけ、更新コマンドへ渡す "--ignore sqlite" を標準出力へ出す。
#      恒常的な IgnorePkg ではなく、その回の更新だけ sqlite を除外することで
#      「上げる -> LXD クラッシュ -> 戻す」の繰り返し自体を止める。dqlite か
#      sqlite の版が変われば一度だけ再試行し、結果 (成功/失敗) を状態ファイルへ
#      記録して次回以降の判定に使う。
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
#   SIMDJSON_GUARD_STATE     既知の組み合わせ記録 (既定: /var/lib/cachyui/lxd-sqlite-guard.state)
#   SIMDJSON_GUARD_FLOCK     ガード多重実行防止ロック (既定: /run/lock/cachyui-guard.lock)
#   SIMDJSON_GUARD_LXD_ENABLED / _DQLITE_VERSION / _SQLITE_INSTALLED /
#   SIMDJSON_GUARD_SQLITE_CANDIDATE  --ignore-args 判定の上書き (テスト用)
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
STATE_FILE="${SIMDJSON_GUARD_STATE:-/var/lib/cachyui/lxd-sqlite-guard.state}"
FLOCK_FILE="${SIMDJSON_GUARD_FLOCK:-/run/lock/cachyui-guard.lock}"
SCHEDULE=0
LXD_CHECK=0
IGNORE_ARGS=0
for arg in "$@"; do
  case "$arg" in
    --schedule) SCHEDULE=1 ;;
    --lxd-check) LXD_CHECK=1 ;;
    --ignore-args) IGNORE_ARGS=1 ;;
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

ver_cmp() {
  # $1 $2 を vercmp で比較した結果 (-1/0/1) を出力
  if command -v vercmp >/dev/null 2>&1; then
    vercmp "$1" "$2" 2>/dev/null || echo 0
  else
    if [ "$1" \< "$2" ]; then echo -1; elif [ "$1" \> "$2" ]; then echo 1; else echo 0; fi
  fi
}

pkg_installed_version() {
  pacman -Q "$1" 2>/dev/null | awk '{print $2}'
}

upstream_version() {
  # 1.18.8-1.1 -> 1.18.8 / 3.55.0-1 -> 3.55.0 (epoch と pkgrel を落とす)
  local v="$1"
  v="${v#*:}"
  v="${v%-*}"
  printf '%s' "$v"
}

state_has() {
  [ -f "$STATE_FILE" ] && grep -qxF "$1" "$STATE_FILE" 2>/dev/null
}

state_add() {
  # 記録は root 実行時のみ。書けない環境では黙って諦める (判定は既知条件で効く)。
  local dir
  dir="$(dirname "$STATE_FILE")"
  mkdir -p "$dir" 2>/dev/null || return 0
  touch "$STATE_FILE" 2>/dev/null || return 0
  grep -qxF "$1" "$STATE_FILE" 2>/dev/null || echo "$1" >> "$STATE_FILE" 2>/dev/null || true
  chmod 644 "$STATE_FILE" 2>/dev/null || true
}

state_set_last_lxd_ok() {
  # $1=sqlite版 $2=dqlite版。直近に LXD 起動確認が済んだことを記録し、
  # フック経由と更新末尾の直接実行が重なったときの二重再起動を避ける。
  local dir tmp
  dir="$(dirname "$STATE_FILE")"
  mkdir -p "$dir" 2>/dev/null || return 0
  tmp="$(mktemp "$dir/.lxd-sqlite-guard.XXXXXX" 2>/dev/null)" || return 0
  if [ -f "$STATE_FILE" ]; then
    grep -v '^last_lxd_ok=' "$STATE_FILE" > "$tmp" 2>/dev/null || true
  fi
  echo "last_lxd_ok=$(date +%s) $1 $2" >> "$tmp"
  chmod 644 "$tmp" 2>/dev/null || true
  mv "$tmp" "$STATE_FILE" 2>/dev/null || rm -f "$tmp"
}

record_lxd_ok() {
  # LXD が現在の sqlite で起動できた。sqlite 3.55 以降なら「良い組み合わせ」
  # として記録し、次回以降は除外せず通常更新に戻す。
  local sqlite_ver dqlite_ver
  sqlite_ver="$(pkg_installed_version sqlite)"
  dqlite_ver="$(pkg_installed_version dqlite)"
  [ -n "$sqlite_ver" ] && [ -n "$dqlite_ver" ] || return 0
  state_set_last_lxd_ok "$sqlite_ver" "$dqlite_ver"
  if [ "$(ver_cmp "$(upstream_version "$sqlite_ver")" "3.55.0")" != "-1" ]; then
    state_add "good_pair=${dqlite_ver} $(upstream_version "$sqlite_ver")"
  fi
}

record_lxd_bad() {
  # LXD が現在の sqlite で起動できなかった組み合わせを記録する。
  # 次回以降の更新では --ignore-args がこの組み合わせを除外する。
  local sqlite_ver dqlite_ver
  sqlite_ver="$(pkg_installed_version sqlite)"
  dqlite_ver="$(pkg_installed_version dqlite)"
  [ -n "$sqlite_ver" ] && [ -n "$dqlite_ver" ] || return 0
  state_add "bad_pair=${dqlite_ver} $(upstream_version "$sqlite_ver")"
}

# --- --ignore-args: 更新コマンドへ渡す除外引数を出す (読み取りのみ) ---
# 条件: LXD 有効 + dqlite 導入済み + sqlite の更新候補が 3.55.0 以降で、
# かつ (既知の壊れた組み合わせ: dqlite 1.18.8 以前 x sqlite 3.55.0、
# または状態ファイルに記録済みの bad_pair) で、good_pair 記録がない場合。
# dqlite か sqlite の版が変われば条件から外れて一度だけ再試行され、
# その結果が record_lxd_ok / record_lxd_bad で記録される。
if [ "$IGNORE_ARGS" = 1 ]; then
  lxd_enabled="${SIMDJSON_GUARD_LXD_ENABLED:-}"
  if [ -z "$lxd_enabled" ]; then
    if systemctl is-enabled --quiet "$LXD_SERVICE" 2>/dev/null \
       || systemctl is-enabled --quiet "$LXD_SOCKET" 2>/dev/null; then
      lxd_enabled=1
    else
      lxd_enabled=0
    fi
  fi
  [ "$lxd_enabled" = 1 ] || exit 0
  dqlite_ver="${SIMDJSON_GUARD_DQLITE_VERSION:-$(pkg_installed_version dqlite)}"
  sqlite_installed="${SIMDJSON_GUARD_SQLITE_INSTALLED:-$(pkg_installed_version sqlite)}"
  sqlite_candidate="${SIMDJSON_GUARD_SQLITE_CANDIDATE:-}"
  if [ -z "$sqlite_candidate" ]; then
    sqlite_candidate="$(pacman -Si sqlite 2>/dev/null | awk '/^(Version|バージョン)[[:space:]]*:/{sub(/^[^:]*:[[:space:]]*/, ""); print; exit}')"
  fi
  [ -n "$dqlite_ver" ] && [ -n "$sqlite_installed" ] && [ -n "$sqlite_candidate" ] || exit 0
  # 更新候補が現在版より新しくなければ除外は不要
  [ "$(ver_cmp "$sqlite_candidate" "$sqlite_installed")" = "1" ] || exit 0
  candidate_up="$(upstream_version "$sqlite_candidate")"
  [ "$(ver_cmp "$candidate_up" "3.55.0")" != "-1" ] || exit 0
  state_has "good_pair=${dqlite_ver} ${candidate_up}" && exit 0
  known_bad=0
  state_has "bad_pair=${dqlite_ver} ${candidate_up}" && known_bad=1
  if [ "$(ver_cmp "$(upstream_version "$dqlite_ver")" "1.18.8")" != "1" ] \
     && [ "$candidate_up" = "3.55.0" ]; then
    known_bad=1
  fi
  if [ "$known_bad" = 1 ]; then
    echo "[simdjson-guard] LXD (dqlite ${dqlite_ver}) は sqlite ${candidate_up} で起動できない既知の組み合わせのため、今回の更新では sqlite を除外します (IgnorePkg の恒常設定ではありません。dqlite か sqlite の版が変われば再試行します)" >&2
    printf '%s' "--ignore sqlite"
  fi
  exit 0
fi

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

# --- ガード自体の多重実行を防ぐ ---
# フック経由 (transient unit) と更新末尾の直接実行が重なると、片方が
# さらに古い sqlite へ戻そうとして競合していた。flock で直列化し、
# 後発は先発の完了後に状態を見直す (直近の LXD 確認済みなら再起動も省く)。
if command -v flock >/dev/null 2>&1; then
  mkdir -p "$(dirname "$FLOCK_FILE")" 2>/dev/null || true
  # ロックファイルを開けない環境 (非root手動実行など) では直列化なしで続行する
  if exec 9>"$FLOCK_FILE" 2>/dev/null; then
    if ! flock -w 600 9; then
      log "別のガードが実行中のため中止します"
      exit 1
    fi
  fi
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

  # 直近 (180秒以内) に同じ sqlite/dqlite の組み合わせで起動確認済みなら、
  # フック経由と直接実行の重なりとみなして再起動を繰り返さない。
  if systemctl is-active --quiet "$LXD_SERVICE" 2>/dev/null && [ -f "$STATE_FILE" ]; then
    local last_line last_epoch last_sqlite last_dqlite now
    last_line="$(grep '^last_lxd_ok=' "$STATE_FILE" 2>/dev/null | tail -n 1)"
    if [ -n "$last_line" ]; then
      # shellcheck disable=SC2086
      set -- ${last_line#last_lxd_ok=}
      last_epoch="${1:-0}"; last_sqlite="${2:-}"; last_dqlite="${3:-}"
      now="$(date +%s)"
      if [ "$last_sqlite" = "$(pkg_installed_version sqlite)" ] \
         && [ "$last_dqlite" = "$(pkg_installed_version dqlite)" ] \
         && [ $((now - last_epoch)) -ge 0 ] && [ $((now - last_epoch)) -lt 180 ]; then
        log "LXD は直近に起動確認済みのため再起動を省略します"
        return 0
      fi
    fi
  fi

  if systemctl is-active --quiet "$LXD_SERVICE" 2>/dev/null; then
    log "LXD を再起動して新しいライブラリで起動するか確認します (コンテナは停止しません)"
    if lxd_start_attempt restart; then
      log "LXD は正常に再起動できました"
      record_lxd_ok
      return 0
    fi
  else
    log "LXD が起動していないため起動を試みます"
    if lxd_start_attempt start; then
      log "LXD を起動できました"
      record_lxd_ok
      return 0
    fi
  fi

  log "LXD が起動できませんでした。詰まっている起動を止め、旧 sqlite への切り戻しを試みます"
  record_lxd_bad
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
    state_set_last_lxd_ok "$candidate_ver" "$(pkg_installed_version dqlite)"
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
