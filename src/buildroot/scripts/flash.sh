#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
IMAGE="$ROOT_DIR/buildroot/output/sdcard.img"

if [ ! -f "$IMAGE" ]; then
    echo "ERROR: No image found at $IMAGE"
    echo "Run ./src/buildroot/scripts/build.sh first."
    exit 1
fi

# List removable disks: external drives AND internal removable media
# (built-in SD card readers report as "internal" but "Removable").
DISKS=()
for d in $(diskutil list physical 2>/dev/null | grep "^/dev/" | awk '{print $1}'); do
    INFO=$(diskutil info "$d")
    LOCATION=$(echo "$INFO" | awk -F: '/Device Location/{print $2}' | xargs)
    REMOVABLE=$(echo "$INFO" | awk -F: '/Removable Media/{print $2}' | xargs)
    if [ "$LOCATION" = "External" ] || echo "$REMOVABLE" | grep -qi "Removable"; then
        DISKS+=("$d")
    fi
done

if [ ${#DISKS[@]} -eq 0 ]; then
    echo "ERROR: No removable disks found. Insert SD card and try again."
    exit 1
fi

echo "Removable disks:"
echo ""
for i in "${!DISKS[@]}"; do
    INFO=$(diskutil info "${DISKS[$i]}")
    SIZE=$(echo "$INFO" | grep "Disk Size" | awk -F: '{print $2}' | xargs)
    NAME=$(echo "$INFO" | grep "Media Name" | awk -F: '{print $2}' | xargs)
    PROTO=$(echo "$INFO" | grep "Protocol" | awk -F: '{print $2}' | xargs)
    echo "  [$i] ${DISKS[$i]}  $NAME  $SIZE  ($PROTO)"
done
echo ""
read -p "Select disk to flash: " SEL
DISK="${DISKS[$SEL]}"

SIZE=$(diskutil info "$DISK" | grep "Disk Size" | awk -F: '{print $2}' | xargs)
echo ""
echo "WARNING: This will ERASE all data on $DISK ($SIZE)"
echo "Image: $IMAGE ($(du -h "$IMAGE" | cut -f1))"
echo ""
read -p "Type 'yes' to continue: " CONFIRM
if [ "$CONFIRM" != "yes" ]; then
    echo "Aborted."
    exit 1
fi

echo "==> Unmounting $DISK..."
diskutil unmountDisk "$DISK" || true

if ! command -v sgdisk >/dev/null 2>&1; then
    echo "ERROR: sgdisk is required to wipe old partition metadata and fix up the GPT."
    echo "       Install with: brew install gptfdisk"
    exit 1
fi

# Remove stale partition metadata first. The image writes its own GPT, but old
# backup GPT/exFAT metadata near the end of a larger SD card can otherwise make
# failures look like a successful flash while preserving old captures.
echo "==> Zapping old partition metadata on $DISK..."
sudo sgdisk -Z "$DISK" >/dev/null 2>&1 || true
sync
diskutil unmountDisk "$DISK" >/dev/null 2>&1 || true

RAW_DISK="${DISK/disk/rdisk}"
echo "==> Flashing to $RAW_DISK..."
sudo dd if="$IMAGE" of="$RAW_DISK" bs=1M status=progress
sync

# --- Move the backup GPT to the end of the card ------------------------------
# The image carries a small factory EQUIP1 volume as its last partition; on the
# first boot Equip-1 grows it to the whole card and formats it exFAT (S15data).
# Moving the backup GPT here keeps Windows from rewriting the table when the
# card is plugged in (src/docs/sd-card-layout.md).
echo "==> Moving the backup GPT to the end of the card..."
diskutil unmountDisk "$DISK" >/dev/null 2>&1 || true
sudo sgdisk -e "$DISK" >/dev/null
sync

echo "==> Ejecting..."
diskutil eject "$DISK"

echo "==> Done. Insert SD card into ROCK 2F and power on."
echo "    The first boot expands the EQUIP1 recordings drive to the whole card."
