#!/usr/bin/env bash
# Card states that Windows (and macOS/Linux) can leave an Equip-1 SD card in,
# and what boot does with them. Every state is a real GPT/MBR disk image
# (sparse file) built by tests/lib/fakecard.py from genimage.cfg; S15data runs
# unmodified under dash against it, with fake device tools on PATH and the real
# sgdisk on the image file. Boot-critical checks for every state:
#   - the kernel (no "gpt" parameter) still finds PARTLABEL=rootfs and U-Boot
#     still finds a bootable partition with extlinux.conf;
#   - rootfs and the bootloader area are byte-for-byte unchanged;
#   - S15data returns (no hang) and either mounts /data or lets boot continue;
#   - no volume with user files is ever formatted.
# See src/docs/sd-card-layout.md for where each Windows behaviour comes from.
set -euo pipefail

root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root"

FAKE="$root/src/tests/lib/fakecard.py"
S15="${S15DATA_UNDER_TEST:-$root/src/buildroot/overlay/etc/init.d/S15data}"
CFG_ROCK="${GENIMAGE_CFG_UNDER_TEST:-$root/src/buildroot/configs/genimage.cfg}"
CFG_PI5="$root/src/buildroot/configs/genimage-pi5.cfg"
SHELL_UNDER_TEST="$(command -v dash || command -v sh)"
GIB=$((1024 * 1024 * 1024))

if ! command -v sgdisk >/dev/null 2>&1; then
  echo "skip - sgdisk (gptfdisk) not installed; brew install gptfdisk / apt install gdisk"
  exit 0
fi

T="$(mktemp -d "${TMPDIR:-/tmp}/equip1-cards.XXXXXX")"
trap 'rm -rf "$T"' EXIT
REAL_SGDISK="$(command -v sgdisk)"

fail() { echo "FAIL [$CASE]: $*" >&2; echo "--- boot-crumb.log" >&2; cat "$T/log/boot-crumb.log" >&2 2>/dev/null || true; exit 1; }
ok() { echo "ok - $CASE"; }
py() { python3 -I "$FAKE" "$@"; }

# --- fake device tools ------------------------------------------------------
mkdir -p "$T/bin"
cat >"$T/bin/blkid" <<'EOF'
#!/bin/sh
for a in "$@"; do case "$a" in -o|-s|value|TYPE|LABEL|UUID) exit 2 ;; esac; done
exec python3 -I "$FAKE" blkid "$CARD" "$SYS" "$@"
EOF
cat >"$T/bin/mount" <<'EOF'
#!/bin/sh
type=""; opts=""
while [ $# -gt 2 ]; do
  case "$1" in -t) type="$2"; shift 2 ;; -o) opts="$2"; shift 2 ;; *) shift ;; esac
done
if [ -n "${FAKE_MOUNT_HANG:-}" ] && [ "$2" = "$EQUIP1_DATA_MNT" ]; then trap '' TERM; sleep 600; fi
exec python3 -I "$FAKE" mount "$CARD" "$SYS" "$EQUIP1_PROC_MOUNTS" "$type" "$opts" "$1" "$2"
EOF
cat >"$T/bin/umount" <<'EOF'
#!/bin/sh
exec python3 -I "$FAKE" umount "$EQUIP1_PROC_MOUNTS" "$1"
EOF
cat >"$T/bin/mkfs.exfat" <<'EOF'
#!/bin/sh
label=""
while [ $# -gt 1 ]; do case "$1" in -n|-L) label="$2"; shift 2 ;; *) shift ;; esac; done
if [ -n "${FAKE_MKFS_HANG:-}" ]; then trap '' TERM; sleep 600; fi
exec python3 -I "$FAKE" mkfs "$CARD" "$SYS" "$1" "$label"
EOF
cat >"$T/bin/exfatlabel" <<'EOF'
#!/bin/sh
exec python3 -I "$FAKE" label "$CARD" "$SYS" "$1" "$2"
EOF
for tool in partprobe blockdev mdev; do
  cat >"$T/bin/$tool" <<'EOF'
#!/bin/sh
exec python3 -I "$FAKE" partprobe "$CARD" "$SYS" "$DEVDIR"
EOF
done
cat >"$T/bin/sgdisk" <<'EOF'
#!/bin/sh
# The real sgdisk, run on the card image instead of /dev/mmcblk0.
n=$#; i=0
for a in "$@"; do
  i=$((i + 1))
  [ "$a" = /dev/mmcblk0 ] && a="$CARD"
  set -- "$@" "$a"
done
shift "$n"
echo "sgdisk $*" >>"$CARD.calls"
exec "$REAL_SGDISK" "$@"
EOF
cat >"$T/bin/parted" <<'EOF'
#!/bin/sh
args=""
for a in "$@"; do [ "$a" = /dev/mmcblk0 ] || args="$args $a"; done
exec python3 -I "$FAKE" parted "$CARD" $args
EOF
printf '#!/bin/sh\nexit 0\n' >"$T/bin/dmesg"
chmod +x "$T/bin"/*

cat >"$T/hooks.sh" <<'EOF'
is_blockdev() { [ -e "$DEVDIR/$(basename "$1")" ]; }
raw_dev() { case "$1" in /dev/mmcblk0) echo "$CARD" ;; *) echo "$1" ;; esac; }
EOF

# --- card lifecycle -----------------------------------------------------------
# new_card NAME LAYOUT CARD_BYTES [CFG]: flash an image to a card.
new_card() {
  CARD="$T/$1.img"
  case "${4:-}" in *pi5*) BOARD=pi5 ;; *) BOARD=rock2f ;; esac
  STATE="$T/$1.state"   # /var/lib/equip1 on that card's rootfs
  rm -rf "$STATE"; mkdir -p "$STATE"
  py make "$CARD" "$3" "$2" "${4:-$CFG_ROCK}"
  FP="$(py fingerprint "$CARD")"
  : >"$CARD.calls"
}

# boot: the kernel reads the table, then S15data runs. Fails the case if the
# card would not boot. Sets S15_SECONDS.
boot() {
  SYS="$T/sys"; DEVDIR="$T/dev"
  py boot "$CARD" "$SYS" "$DEVDIR" >"$T/boot.out" || fail "kernel finds no rootfs: $(cat "$T/boot.out")"
  bootloader_finds_rootfs "$SYS" || fail "bootloader finds no rootfs"
  rm -rf "$T/run" "$T/log"
  mkdir -p "$T/run" "$T/log"
  : >"$T/mounts"
  [ -L "$T/data" ] && rm "$T/data"
  rm -rf "$T/data"; mkdir -p "$T/data"
  start=$(date +%s)
  env -i PATH="$T/bin:/usr/bin:/bin:/usr/sbin:/sbin" HOME="$T" \
    CARD="$CARD" SYS="$SYS" DEVDIR="$DEVDIR" FAKE="$FAKE" REAL_SGDISK="$REAL_SGDISK" \
    FAKE_MKFS_HANG="${FAKE_MKFS_HANG:-}" FAKE_MOUNT_HANG="${FAKE_MOUNT_HANG:-}" \
    EQUIP1_SYSFS="$SYS" EQUIP1_PROC_MOUNTS="$T/mounts" EQUIP1_RUN_DIR="$T/run" \
    EQUIP1_STATE_DIR="$STATE" EQUIP1_LOG_DIR="$T/log" EQUIP1_DATA_MNT="$T/data" \
    EQUIP1_S15DATA_HOOKS="$T/hooks.sh" \
    EQUIP1_DATA_BOOT_DEADLINE="${DEADLINE:-60}" EQUIP1_DATA_MKFS_TIMEOUT="${MKFS_TIMEOUT:-30}" \
    EQUIP1_DATA_MOUNT_TIMEOUT="${MOUNT_TIMEOUT:-10}" \
    "$SHELL_UNDER_TEST" "$S15" start >"$T/s15.out" 2>&1 || fail "S15data exited non-zero: $(cat "$T/s15.out")"
  S15_SECONDS=$(( $(date +%s) - start ))
  # The card must still boot next time, with rootfs/bootloader untouched.
  py boot "$CARD" "$T/sys-next" "$T/dev-next" >/dev/null || fail "card no longer boots after S15data"
  bootloader_finds_rootfs "$T/sys-next" || fail "bootloader no longer finds rootfs after S15data"
  [ "$(py fingerprint "$CARD")" = "$FP" ] || fail "rootfs or bootloader area changed"
}

# Rock 2F: U-Boot scans bootable GPT partitions for extlinux.conf.
# Pi 5: the firmware reads the FAT boot partition; cmdline says root=/dev/mmcblk0p2.
bootloader_finds_rootfs() {
  if [ "$BOARD" = pi5 ]; then
    [ "$(py blkid "$CARD" "$1" /dev/mmcblk0p2 | sed -n 's/.* LABEL="\([^"]*\)".*/\1/p')" = rootfs ] &&
      [ -n "$(py blkid "$CARD" "$1" /dev/mmcblk0p1)" ]
  else
    py uboot "$CARD" >/dev/null
  fi
}

data_line() { awk -v d="$T/data" '$2 == d' "$T/mounts"; }
expect_mounted() {   # TYPE [LABEL]
  line="$(data_line)"
  [ -n "$line" ] || fail "/data not mounted"
  [ "$(echo "$line" | awk '{print $3}')" = "$1" ] || fail "/data is $(echo "$line" | awk '{print $3}'), want $1"
  if [ $# -ge 2 ]; then
    dev="$(echo "$line" | awk '{print $1}')"
    got="$(py blkid "$CARD" "$SYS" "$dev" | sed -n 's/.* LABEL="\([^"]*\)".*/\1/p')"
    [ "$got" = "$2" ] || fail "label '$got', want '$2'"
  fi
}
expect_unmounted() { [ -z "$(data_line)" ] || fail "/data unexpectedly mounted: $(data_line)"; }
expect_log() { grep -q -- "$1" "$T/log/boot-crumb.log" || fail "log lacks: $1"; }
expect_file() { [ -f "$T/data/$1" ] || fail "file $1 lost"; }
expect_no_mkfs() { ! grep -q '^mkfs' "$CARD.calls" || fail "formatted: $(grep '^mkfs' "$CARD.calls")"; }
expect_mkfs() { grep -q '^mkfs' "$CARD.calls" || fail "expected a format"; }
data_size() { echo "$(data_line)" | awk '{print $1}' | xargs -I{} cat "$SYS/block/mmcblk0/$(basename "$(data_line | awk '{print $1}')")/size"; }
expect_grown() {     # data partition reaches the end of the card
  size="$(cat "$T/sys-next/block/mmcblk0/size")"
  dev="$(basename "$(data_line | awk '{print $1}')")"
  ps="$(cat "$T/sys-next/block/mmcblk0/$dev/start")"; pz="$(cat "$T/sys-next/block/mmcblk0/$dev/size")"
  [ $((ps + pz)) -ge $((size - 2048)) ] || fail "data partition ends at $((ps + pz)), card has $size sectors"
  [ $((ps % 2048)) -eq 0 ] || fail "data partition start $ps not 1 MiB aligned"
}
expect_small() {
  dev="$(basename "$(data_line | awk '{print $1}')")"
  pz="$(cat "$T/sys-next/block/mmcblk0/$dev/size")"
  [ "$pz" -le $((256 * 2048)) ] || fail "data partition was resized to $pz sectors"
}
gpt_backup_at_end() {
  [ "$(py gpt "$CARD" alt)" -eq $(( $(cat "$T/sys-next/block/mmcblk0/size") - 1 )) ] || fail "backup GPT not at the end of the card"
}
add_recording() { mkdir -p "$T/data/captures"; echo dv >"$T/data/captures/$1"; }

# --- the image layout itself ----------------------------------------------------

CASE="image layout: FirstUsableLBA 34, entries at LBA 2, bootloader covered, rootfs p1 bootable, recordings p2 basic data"
new_card layout new $((32 * GIB))
[ "$(py gpt "$CARD" first)" = 34 ] || fail "FirstUsableLBA $(py gpt "$CARD" first), Windows needs entries_lba+32 = 34"
[ "$(py gpt "$CARD" entries_lba)" = 2 ] || fail "entries not at LBA 2"
py entries "$CARD" >"$T/entries"
grep -q '^1 0fc63daf-8483-4772-8e79-3d69d8477de4 32768 .* 0xc000000000000004 rootfs$' "$T/entries" || fail "rootfs entry: $(cat "$T/entries")"
grep -q '^2 ebd0a0a2-b9e5-4433-87c0-68b6b72699c7 2129920 2260991 0x0 recordings$' "$T/entries" || fail "recordings entry: $(cat "$T/entries")"
grep -q '^3 8da63339-0007-60c0-c436-083ac8230908 34 32767 0xc000000000000000 bootloader$' "$T/entries" || fail "bootloader entry: $(cat "$T/entries")"
"$REAL_SGDISK" -v "$CARD" >"$T/verify" 2>&1 || true
grep -q 'No problems found' "$T/verify" && fail "a flashed, unexpanded card should report the misplaced backup"
ok

# --- root cause, reproduced on the v0.2.0 layout ---------------------------------

CASE="root cause: v0.2.0 layout + Windows rescan -> Linux finds no rootfs (boot hangs at 'Waiting for root device')"
new_card old old $((32 * GIB))
py boot "$CARD" "$T/sys" "$T/dev" >/dev/null || fail "fresh v0.2.0 card should boot"
py windows-rescan "$CARD"
[ "$(py gpt "$CARD" entries_lba)" = 17819 ] || fail "model: Windows should point the array at FirstUsableLBA-32"
if py boot "$CARD" "$T/sys" "$T/dev" >"$T/boot.out"; then fail "expected the kernel to lose rootfs"; fi
grep -q 'table=gpt-invalid' "$T/boot.out" || fail "$(cat "$T/boot.out")"
py uboot "$CARD" >/dev/null || fail "U-Boot falls back to the backup GPT and still loads the kernel"
ok

CASE="root cause: v0.2.0 layout + Disk Management new volume -> GPT array written over u-boot.itb"
new_card old2 old $((32 * GIB))
py windows-new-volume "$CARD" exfat "New Volume" >/dev/null
[ "$(py fingerprint "$CARD")" != "$FP" ] || fail "expected the bootloader area to be overwritten"
ok

# --- release-image card states (Rock 2F, GPT) -------------------------------------

CASE="fresh flash, straight into the device: factory volume grown to the card, exFAT EQUIP1"
new_card fresh new $((32 * GIB))
boot
expect_mounted exfat EQUIP1
expect_grown
gpt_backup_at_end
expect_log "growing /dev/mmcblk0p2 to the end of the card"
add_recording clip1.mov
boot   # second boot: idempotent, recording kept
expect_mounted exfat EQUIP1
expect_file captures/clip1.mov
[ "$(grep -c '^mkfs' "$CARD.calls")" = 1 ] || fail "formatted more than once"
ok

CASE="fresh flash + Windows rescan (backup moved, System Volume Information written): still boots, grows"
new_card rescan new $((32 * GIB))
py windows-rescan "$CARD"
[ "$(py gpt "$CARD" entries_lba)" = 2 ] || fail "Windows rewrite must keep entries at LBA 2 on the new layout"
boot
expect_mounted exfat EQUIP1
expect_grown
ok

CASE="Windows rescan after first boot, then Windows quick-formats EQUIP1 as exFAT 'Recordings': adopted and relabelled"
new_card reformat new $((32 * GIB))
boot
py windows-rescan "$CARD"
py windows-format "$CARD" 2 exfat "Recordings"
: >"$CARD.calls"
boot
expect_mounted exfat EQUIP1
expect_no_mkfs
expect_log "relabelling exFAT partition /dev/mmcblk0p2 from 'Recordings' to EQUIP1"
ok

CASE="Windows formats EQUIP1 without a label and copies files: files kept, relabelled"
new_card nolabel new $((32 * GIB))
boot
py windows-format "$CARD" 2 exfat ""
py windows-copy "$CARD" 2 "holiday.mov" "notes.txt"
: >"$CARD.calls"
boot
expect_mounted exfat EQUIP1
expect_file holiday.mov
expect_no_mkfs
ok

CASE="user copies files onto the 64 MB factory volume before first boot: nothing resized or formatted"
new_card early new $((32 * GIB))
py windows-copy "$CARD" 2 "readme-mine.txt"
boot
expect_mounted vfat EQUIP1
expect_file readme-mine.txt
expect_no_mkfs
expect_small
expect_log "holds user files"
ok

CASE="Disk Management: delete EQUIP1, New Simple Volume exFAT 'New Volume' over the whole free space, with files"
new_card dm new $((32 * GIB))
py windows-new-volume "$CARD" exfat "New Volume" --delete 2 --files "a.dv" >"$T/num"
[ "$(cat "$T/num")" = 2 ] || fail "Windows should reuse entry 2"
boot
expect_mounted exfat EQUIP1
expect_file a.dv
expect_no_mkfs
ok

CASE="Disk Management default NTFS volume: left untouched, boot continues on rootfs /data"
new_card ntfs new $((32 * GIB))
py windows-new-volume "$CARD" ntfs "New Volume" --delete 2 >/dev/null
boot
expect_unmounted
expect_no_mkfs
expect_log "is ntfs; Equip-1 records to exFAT, leaving it untouched"
ok

CASE="Explorer 'Format' default FAT32 (<=32 GB), empty: converted to exFAT"
new_card fat32 new $((32 * GIB))
boot
py windows-format "$CARD" 2 vfat "NO NAME"
: >"$CARD.calls"
boot
expect_mounted exfat EQUIP1
expect_mkfs
ok

CASE="FAT32 with files: used as is, never formatted"
new_card fat32f new $((32 * GIB))
boot
py windows-format "$CARD" 2 vfat "MYCARD"
py windows-copy "$CARD" 2 "keep.mov"
: >"$CARD.calls"
boot
expect_mounted vfat MYCARD
expect_file keep.mov
expect_no_mkfs
expect_log "files over 4 GiB cannot be recorded"
ok

CASE="Windows adds an MSR before the new data volume: MSR ignored, data volume used"
new_card msr new $((32 * GIB))
py windows-new-volume "$CARD" exfat "New Volume" --delete 2 --msr --files "x.dv" >/dev/null
boot
expect_mounted exfat EQUIP1
expect_file x.dv
ok

CASE="entries renumbered by disk order (bootloader p1, rootfs p2, data p3): still boots, data found"
new_card reorder new $((32 * GIB))
boot
add_recording clip.mov
py windows-reorder "$CARD"
: >"$CARD.calls"
boot
expect_mounted exfat EQUIP1
expect_file captures/clip.mov
expect_no_mkfs
ok

CASE="recordings partition deleted, space left unallocated: recreated 1 MiB aligned"
new_card deleted new $((32 * GIB))
boot
py windows-new-volume "$CARD" exfat "tmp" --delete 2 >/dev/null
"$REAL_SGDISK" -d 2 "$CARD" >/dev/null
boot
expect_mounted exfat EQUIP1
expect_grown
ok

CASE="card exactly the image size: factory FAT converted to exFAT in place"
new_card exact new $(( (1104 * 1024 * 1024) + 20480 ))
boot
expect_mounted exfat EQUIP1
expect_small
ok

CASE="mkfs hangs (dying card): boot continues within the deadline, finished on a later boot"
new_card hang new $((32 * GIB))
FAKE_MKFS_HANG=1 MKFS_TIMEOUT=3 DEADLINE=20 boot
[ "$S15_SECONDS" -le 25 ] || fail "S15data took ${S15_SECONDS}s"
expect_unmounted
expect_log "mkfs timed out"
[ -f "$STATE/data-format.pending" ] || fail "no pending-format marker"
# What a half-written mkfs leaves: no recognisable filesystem at all.
dd if=/dev/zero of="$CARD" bs=512 seek=2129920 count=8 conv=notrunc 2>/dev/null
boot
expect_mounted exfat EQUIP1
expect_log "an earlier format of /dev/mmcblk0p2 did not finish; formatting again"
[ ! -f "$STATE/data-format.pending" ] || fail "pending marker not cleared"
ok

CASE="storage setup slower than the boot deadline: S15data returns, the format finishes in the background"
new_card slow new $((32 * GIB))
FAKE_MKFS_HANG=1 MKFS_TIMEOUT=12 DEADLINE=4 boot
[ "$S15_SECONDS" -le 8 ] || fail "S15data took ${S15_SECONDS}s, deadline was 4s"
expect_unmounted
expect_log "storage setup still running after 4s; continuing boot"
sleep 10   # let the background step time out before the next case
ok

CASE="mount never returns (stuck in D state, ignores SIGTERM): boot continues"
new_card mhang new $((32 * GIB))
boot
FAKE_MOUNT_HANG=1 MOUNT_TIMEOUT=2 DEADLINE=15 boot
[ "$S15_SECONDS" -le 20 ] || fail "S15data took ${S15_SECONDS}s"
expect_unmounted
ok

CASE="Windows 'Initialize Disk' wipes the table: documented as unrecoverable without reflash"
new_card init new $((32 * GIB))
py windows-initialize "$CARD"
if py boot "$CARD" "$T/sys" "$T/dev" >/dev/null; then fail "an initialized card cannot boot"; fi
ok

# --- Raspberry Pi 5 image (MBR) ----------------------------------------------------

CASE="Pi 5: fresh flash grows p3 to the card (MBR), rootfs p2 untouched"
new_card pi5 new $((32 * GIB)) "$CFG_PI5"
boot
expect_mounted exfat EQUIP1
expect_grown
expect_log "growing /dev/mmcblk0p3"
ok

CASE="Pi 5: user deleted p3: recreated as exFAT, MBR id 0x07"
new_card pi5d new $((32 * GIB)) "$CFG_PI5"
python3 -I - "$CARD" <<'EOF'
import sys, importlib.util
spec = importlib.util.spec_from_file_location("fc", sys.argv[1].rsplit("/", 1)[0] + "/../../src/tests/lib/fakecard.py")
EOF
python3 -I -B -c "
import sys; sys.path.insert(0, '$root/src/tests/lib')
import fakecard as f
img = '$CARD'
f.write_mbr(img, [p for p in f.read_mbr(img) if p['num'] != 3])
"
boot
expect_mounted exfat EQUIP1
grep -q 'mkpart primary ntfs' "$CARD.calls" || fail "MBR partition should be created with id 0x07"
ok

echo "ok - all Windows card states"
