#!/usr/bin/env bash
#
# create-isopart.sh
#
# CachyOS デフォルトインストール後に、対象ドライブの Btrfs パーティションを
# 縮小し、ドライブ後半に ext4 (ラベル: iso) の ISO パーティションを作成して
# /iso に永続マウント (/etc/fstab 登録) するスクリプト。
#
# ライセンス: MIT
#
set -euo pipefail
export LC_ALL=C

# ---------- 設定 ----------
ISO_LABEL="iso"                   # 作成するパーティションのラベル
ISO_MOUNT="/iso"                  # マウント先
FS_TYPE="ext4"                    # ファイルシステム
FSTAB="/etc/fstab"                # fstab のパス
SECTOR=512                        # セクタサイズ (byte)
ALIGN=$((1024 * 1024 / SECTOR))   # アライメント (1MiB = 2048 セクタ)
MIN_ISO_BYTES=$((2 * 1024 ** 3))  # ISO パーティションの最小サイズ (2GiB)
MARGIN_BYTES=$((1 * 1024 ** 3))   # btrfs 縮小後に確保する最低マージン (1GiB)

die() {
    echo "エラー: $*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
使い方:
    sudo create-isopart.sh [ドライブ] [ISOパーティションサイズ]

引数 (省略時は対話的に入力):
    ドライブ                : 対象デバイス (例: /dev/sda, /dev/nvme0n1)
    ISOパーティションサイズ : 作成する ISO パーティションのサイズ (例: 20G, 10GiB, 512M)

動作:
    1. 対象ドライブを選択
    2. 縮小する Btrfs パーティションと ISO パーティションサイズを確認
    3. 確認後、Btrfs パーティションを縮小し、ドライブ後半に ext4 (ラベル: iso) パーティションを作成
    4. /etc/fstab に登録し、/iso にマウント

注意:
    - root で実行してください
    - 実行前に必ずデータのバックアップを取ってください
EOF
}

# サイズ文字列 (例: 20G, 512M, 10GiB, 123456) をバイト数に変換する
parse_size() {
    local s="$1" num unit
    s="${s^^}"          # 大文字化
    s="${s//IB/}"       # GiB -> G
    num="${s%[KMGT]}"   # 数値部分
    unit="${s##*[0-9]}" # 単位部分
    case "$unit" in
        K) echo $((num * 1024)) ;;
        M) echo $((num * 1024 ** 2)) ;;
        G) echo $((num * 1024 ** 3)) ;;
        T) echo $((num * 1024 ** 4)) ;;
        "") echo "$num" ;;
        *) return 1 ;;
    esac
}

# バイト数を人間が読みやすい形式にする
human() {
    numfmt --to=iec "$1" 2>/dev/null || echo "${1}B"
}

align_down() {
    echo $((($1 / ALIGN) * ALIGN))
}

align_up() {
    echo $((($1 + ALIGN - 1) / ALIGN * ALIGN))
}

# デバイス名からパーティション番号を抽出する (loop1p2 -> 2, sda2 -> 2)
part_number() {
    echo "${1##*[^0-9]}"
}

# パーティションデバイス名を組み立てる (loop1,2 -> loop1p2 / sda,2 -> sda2)
node_path() {
    local d="$1" n="$2"
    case "$d" in
        *[0-9]) echo "${d}p${n}" ;;
        *) echo "${d}${n}" ;;
    esac
}

# 対象ドライブを対話的に選択する (結果は SELECTED_DISK に格納)
select_disk() {
    local -a disks=()
    local line n i=0
    echo "=== 対象ドライブの選択 ===" >&2
    while IFS= read -r line; do
        disks+=("$line")
    done < <(lsblk -dnpo NAME,SIZE,TYPE,MODEL | awk '$3 == "disk" && $1 !~ /zram|sr[0-9]+/ {print $1, $2}')
    ((${#disks[@]} > 0)) || die "対象ドライブが見つかりません"
    for line in "${disks[@]}"; do
        i=$((i + 1))
        printf '%2d) %s\n' "$i" "$line" >&2
    done
    read -r -p "番号を選択してください (1-$i): " n
    [[ "$n" =~ ^[0-9]+$ ]] && ((n >= 1 && n <= ${#disks[@]})) || die "不正な番号です"
    SELECTED_DISK=$(echo "${disks[$((n - 1))]}" | awk '{print $1}')
}

main() {
    local DISK="${1:-}" ISO_BYTES="${2:-}"
    local B_NODE B_NUM B_MNT B_START B_END F_END FREE_SZ
    local B_NEW_END B_NEW_BYTES USED ISO_START ISO_END ISO_NODE ISO_UUID
    local line ans

    if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
        usage
        exit 0
    fi

    ((EUID == 0)) || die "root で実行してください (sudo を使用)"
    command -v parted >/dev/null || die "parted が見つかりません"
    command -v btrfs >/dev/null || die "btrfs-progs が見つかりません"
    command -v mkfs.ext4 >/dev/null || die "e2fsprogs が見つかりません"

    # ---------- ドライブ選択 ----------
    if [[ -z "$DISK" ]]; then
        select_disk
        DISK=$SELECTED_DISK
    fi
    [[ -b "$DISK" ]] || die "存在しないデバイスです: $DISK"
    DISK=$(readlink -f "$DISK")

    # ---------- Btrfs パーティション検出 ----------
    mapfile -t bt < <(lsblk -rno NAME,FSTYPE "$DISK" | awk '$2 == "btrfs" {print $1}')
    ((${#bt[@]} == 1)) || die "btrfs パーティションが1つだけのドライブを対象にしてください (検出: ${#bt[@]}個)"
    B_NODE="/dev/${bt[0]}"
    B_NUM=$(part_number "${bt[0]}")
    # btrfs ルートは複数マウントポイント (/home, /srv, ...) を持つため先頭 (通常は /) を採用する
    B_MNT=$(findmnt -n -o TARGET --source "$B_NODE" 2>/dev/null | head -1) || true
    [[ -n "$B_MNT" ]] || die "$B_NODE がマウントされていません (btrfs はマウント状態で縮小します)"

    # ---------- 既存 iso パーティションのチェック ----------
    findmnt "$ISO_MOUNT" >/dev/null 2>&1 && die "$ISO_MOUNT はすでにマウントされています"
    grep -qE "^[^#]*[[:space:]]${ISO_MOUNT}[[:space:]]" "$FSTAB" && die "/etc/fstab に ${ISO_MOUNT} のエントリが既に存在します"
    if lsblk -rno NAME,LABEL "$DISK" | awk -v l="$ISO_LABEL" '$2 == l' | grep -q .; then
        die "ドライブにラベル「$ISO_LABEL」のパーティションが既に存在します"
    fi

    # ---------- パーティション情報取得 (parted) ----------
    local b_start= b_end= f_end=
    while IFS= read -r line; do
        if [[ $line =~ ^[[:space:]]*([0-9]+)[[:space:]]+([0-9]+)s[[:space:]]+([0-9]+)s ]]; then
            if [[ ${BASH_REMATCH[1]} == "$B_NUM" ]]; then
                b_start=${BASH_REMATCH[2]}
                b_end=${BASH_REMATCH[3]}
            fi
        elif [[ $line =~ ^[[:space:]]+([0-9]+)s[[:space:]]+([0-9]+)s[[:space:]]+[0-9]+s[[:space:]]+Free ]]; then
            if [[ -n "$b_end" && ${BASH_REMATCH[1]} -gt b_end ]]; then
                f_end=${BASH_REMATCH[2]}
            fi
        fi
    done < <(parted -s "$DISK" unit s print free)
    [[ -n "$b_start" ]] || die "パーティション情報を取得できませんでした"
    B_START=$b_start
    B_END=$b_end
    F_END=${f_end:-$B_END}          # btrfs 直後の空き領域の終端 (なければ btrfs 終端 = ディスク終端)
    FREE_SZ=$((F_END - B_END))      # btrfs 直後の空きセクタ数

    # ---------- ISO パーティションサイズ入力 ----------
    if [[ -z "$ISO_BYTES" ]]; then
        read -r -p "ISO パーティションのサイズを入力してください (例: 20G, 512M): " ISO_BYTES
    fi
    ISO_BYTES=$(parse_size "$ISO_BYTES") || die "サイズの形式が不正です: $ISO_BYTES"
    ((ISO_BYTES >= MIN_ISO_BYTES)) || die "ISO パーティションは $(human $MIN_ISO_BYTES) 以上にしてください"

    local S
    S=$(((ISO_BYTES / SECTOR + ALIGN - 1) / ALIGN * ALIGN))   # セクタ数 (1MiB 単位に切り上げ)
    local max_s=$((FREE_SZ + (B_END - B_START + 1) - ALIGN))  # btrfs を 1MiB 以上残して確保できる最大セクタ数
    ((S <= max_s)) || die "ドライブの空き容量が不足しています (最大: $(human $((max_s * SECTOR))))"

    # ---------- 縮小の要否と新パーティション位置 ----------
    local shrink=0
    if ((S > FREE_SZ)); then
        local need=$((S - FREE_SZ))
        B_NEW_END=$(((B_END - need) / ALIGN * ALIGN))
        B_NEW_BYTES=$(((B_NEW_END - B_START + 1) * SECTOR))
        USED=$(btrfs filesystem usage -b "$B_MNT" | awk '/Used:/{print $2}' | head -1)
        USED=${USED:-0}
        ((B_NEW_BYTES - USED >= MARGIN_BYTES)) || die "btrfs の使用量 ($(human "$USED")) が多く、指定サイズでは縮小できません"
        shrink=1
        ISO_START=$((B_NEW_END + ALIGN))   # btrfs と 1MiB の間隔を空ける
    else
        B_NEW_END=$B_END
        B_NEW_BYTES=$(((B_END - B_START + 1) * SECTOR))
        local tail_start=$(((F_END - S + 1) / ALIGN * ALIGN))         # 空き領域の終端側 (ドライブ後半) に配置
        local after_btrfs=$(((B_END + ALIGN) / ALIGN * ALIGN))        # btrfs 終端より後ろでアライメント済みの位置
        ISO_START=$tail_start
        ((ISO_START < after_btrfs)) && ISO_START=$after_btrfs
    fi
    ISO_END=$F_END
    ((ISO_START + ALIGN <= ISO_END)) || die "計算エラー: ISO パーティション位置が不正です"

    # ---------- 確認表示 ----------
    local iso_size_b=$(((ISO_END - ISO_START + 1) * SECTOR))
    echo
    echo "===== 実行内容の確認 ====="
    echo "対象ドライブ            : $DISK ($(lsblk -dno SIZE "$DISK" | head -1))"
    echo "縮小するパーティション  : $B_NODE (btrfs, マウント先: $B_MNT)"
    if ((shrink)); then
        echo "  - 縮小後サイズ         : $(human $B_NEW_BYTES)"
    else
        echo "  - (縮小不要: 後半に十分な空き領域があります)"
    fi
    echo "作成するパーティション  : ドライブ後半 ($FS_TYPE, ラベル: $ISO_LABEL, サイズ: $(human $iso_size_b))"
    echo "マウント先              : $ISO_MOUNT (/etc/fstab に永続登録)"
    echo "=========================="
    read -r -p "実行するには yes を入力してください (キャンセル: Enter): " ans
    case "${ans,,}" in
        yes | y) ;;
        *) die "キャンセルしました" ;;
    esac

    # ---------- 実行 ----------
    echo
    if ((shrink)); then
        echo ">>> btrfs を $(human $B_NEW_BYTES) に縮小中..."
        btrfs filesystem resize "$B_NEW_BYTES" "$B_MNT"
        echo ">>> パーティションを縮小中..."
        # マウント中のパーティションに対する確認 (2件) に自動回答する
        printf 'y\ny\ny\ny\n' | parted ---pretend-input-tty "$DISK" resizepart "$B_NUM" "${B_NEW_END}s"
        partprobe "$DISK" >/dev/null 2>&1 || true
        udevadm settle >/dev/null 2>&1 || true
    fi

    echo ">>> ISO パーティションを作成中 (${ISO_START}s - ${ISO_END}s)..."
    parted -s "$DISK" mkpart primary "$FS_TYPE" "${ISO_START}s" "${ISO_END}s" || {
        echo ">>> 1MiB ずらして再試行します..."
        parted -s "$DISK" mkpart primary "$FS_TYPE" "$((ISO_START + ALIGN))s" "${ISO_END}s"
    }
    partprobe "$DISK" >/dev/null 2>&1 || true
    udevadm settle >/dev/null 2>&1 || true

    ISO_NUM=$((B_NUM + 1))
    ISO_NODE=$(node_path "$DISK" "$ISO_NUM")
    for _ in {1..20}; do
        [[ -b "$ISO_NODE" ]] && break
        sleep 0.5
    done
    [[ -b "$ISO_NODE" ]] || die "パーティションデバイス $ISO_NODE が見つかりません"

    echo ">>> ext4 でフォーマット中 (ラベル: $ISO_LABEL)..."
    mkfs.ext4 -L "$ISO_LABEL" "$ISO_NODE"
    ISO_UUID=$(blkid -s UUID -o value "$ISO_NODE") || die "UUID を取得できませんでした"

    # ---------- fstab バックアップ & 追記 ----------
    local fstab_bak="$FSTAB.bak.$(date +%Y%m%d-%H%M%S)"
    cp -a "$FSTAB" "$fstab_bak"
    echo "UUID=$ISO_UUID  $ISO_MOUNT  $FS_TYPE  defaults,noatime  0  2" >>"$FSTAB"

    # ---------- マウント ----------
    mkdir -p "$ISO_MOUNT"
    mount "$ISO_NODE" "$ISO_MOUNT"
    findmnt -n "$ISO_MOUNT" >/dev/null || die "マウントに失敗しました"

    echo
    echo "===== 完了 ====="
    echo "ISO パーティション: $ISO_NODE (UUID: $ISO_UUID, ラベル: $ISO_LABEL)"
    echo "実サイズ          : $(human $iso_size_b)"
    echo "マウント先        : $ISO_MOUNT"
    echo "fstab エントリ    : UUID=$ISO_UUID  $ISO_MOUNT  $FS_TYPE  defaults,noatime  0  2"
    echo "fstab バックアップ: $fstab_bak"
    echo
    echo "元に戻す場合:"
    echo "  sudo umount $ISO_MOUNT"
    echo "  /etc/fstab の該当行を削除し、parted で ISO パーティションを削除して btrfs を元のサイズに戻してください"
}

main "$@"