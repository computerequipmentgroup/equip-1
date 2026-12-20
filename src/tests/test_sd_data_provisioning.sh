#!/usr/bin/env bash
# Static checks for SD recordings storage: image layout, build inputs and the
# tools S15data needs on the device. Behaviour on real card states is covered
# by test_windows_card_states.sh.
set -euo pipefail

root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root"

s15="src/buildroot/overlay/etc/init.d/S15data"
switcher="src/buildroot/overlay/usr/sbin/equip1-storage-switch"
gadget="src/buildroot/overlay/usr/sbin/equip1-usb-storage"
rock_cfg="src/buildroot/configs/genimage.cfg"
pi5_cfg="src/buildroot/configs/genimage-pi5.cfg"
readme="src/buildroot/overlay/usr/share/equip1/data-volume/EQUIP1-README.TXT"

fail() { echo "FAIL: $*" >&2; exit 1; }

for sh in dash sh; do
  command -v "$sh" >/dev/null 2>&1 || continue
  "$sh" -n "$s15" || fail "$s15 has a syntax error under $sh"
  "$sh" -n "$switcher" || fail "$switcher has a syntax error under $sh"
  "$sh" -n "$gadget" || fail "$gadget has a syntax error under $sh"
done

# S15data: provisioning, growth, adoption, never blocking boot.
grep -q 'provision_sd_data_part' "$s15" || fail "S15data must provision a missing SD data partition on first boot"
grep -q 'mkfs.exfat -n "$DATA_LABEL"' "$s15" || fail "provisioning must format the SD data partition as exFAT with the configured EQUIP1 label"
grep -q 'sgdisk -e "$disk"' "$s15" || fail "S15data must relocate a compressed-image GPT backup header to the end of the card"
grep -q 'repair_gpt_backup_header "$disk"' "$s15" || fail "S15data must repair GPT before looking for free space"
grep -q -- '-t "$data_num:$GPT_BASIC_DATA_CODE"' "$s15" || fail "a created GPT recordings partition must be Basic Data (Windows only mounts that type)"
grep -q 'GPT_BASIC_DATA_CODE="0700"' "$s15" || fail "Basic Data is sgdisk type code 0700"
grep -q 'start=$(( (pv_end + 2047) / 2048 \* 2048 ))' "$s15" || fail "a created recordings partition must start 1 MiB aligned"
grep -q 'mkpart primary ntfs' "$s15" || fail "MBR (Pi 5) provisioning needs a primary partition with id 0x07"
grep -q 'SD fallback partition is missing; attempting first-boot provisioning' "$s15" || fail "boot fallback path must invoke provisioning before using rootfs-backed /data"
grep -q 'safe_data_target' "$s15" || fail "S15data must refuse to modify anything that is not entirely after rootfs"
grep -q 'BOOT_DEADLINE' "$s15" || fail "S15data must stop waiting for storage after a deadline"
grep -q 'FACTORY_TAG="equip1-factory-volume: 1"' "$s15" || fail "S15data must recognise the factory README"
grep -q 'equip1-factory-volume: 1' "$readme" || fail "the factory README must carry the tag S15data looks for"
grep -q 'FACTORY_README="EQUIP1-README.TXT"' "$s15" || fail "S15data must know the factory README name"

# Image layout: Windows-safe GPT (see src/docs/sd-card-layout.md).
grep -q 'offset = 17K' "$rock_cfg" || fail "bootloader partition must start at sector 34 so FirstUsableLBA is 34"
grep -q 'offset = 16M' "$rock_cfg" || fail "rootfs must start at 16 MiB, after the bootloader partition"
grep -q 'size = 16367K' "$rock_cfg" || fail "bootloader partition must end exactly where rootfs starts"
grep -q 'in-partition-table = "false"' "$rock_cfg" && fail "no image area may sit outside the partition table (Windows would see it as free space or move the GPT array into it)"
grep -q 'image = "data.vfat"' "$rock_cfg" || fail "ROCK 2F image must ship the factory EQUIP1 volume"
grep -q 'image = "data.vfat"' "$pi5_cfg" || fail "Pi 5 image must ship the factory EQUIP1 volume"
grep -q 'label = "EQUIP1"' "$rock_cfg" || fail "factory volume must be labelled EQUIP1"
grep -q 'bootloader.img' src/buildroot/scripts/post-build.sh || fail "post-build.sh must build bootloader.img"
grep -q 'equip1-data-readme.txt' src/buildroot/scripts/post-build.sh || fail "post-build.sh must stage the factory README"
grep -q 'equip1-data-readme.txt' src/buildroot/scripts/post-build-pi5.sh || fail "post-build-pi5.sh must stage the factory README"
grep -q 'root=PARTLABEL=rootfs' src/buildroot/overlay/boot/extlinux/extlinux.conf || fail "ROCK 2F kernel must find rootfs by GPT name"
grep -q 'root=/dev/mmcblk0p2' src/buildroot/configs/cmdline_5.txt || fail "Pi 5 rootfs is partition 2; the data partition must stay p3"

# Build inputs and on-device tools.
for cfg in src/buildroot/configs/equip1_defconfig src/buildroot/configs/equip1_pi5_pisugar3plus_defconfig; do
  for opt in BR2_PACKAGE_GPTFDISK=y BR2_PACKAGE_GPTFDISK_SGDISK=y BR2_PACKAGE_EXFATPROGS=y BR2_PACKAGE_PARTED=y \
             BR2_PACKAGE_HOST_DOSFSTOOLS=y BR2_PACKAGE_HOST_MTOOLS=y BR2_PACKAGE_HOST_GENIMAGE=y \
             BR2_TARGET_ROOTFS_EXT2_LABEL='"rootfs"'; do
    grep -qx "$opt" "$cfg" || fail "$cfg needs $opt"
  done
done

for script in "$s15" "$switcher" "$gadget"; do
  grep -q 'root_part_from_rootfs' "$script" || fail "$script must identify the actual rootfs partition"
  grep -q 'data_num=$((num + 1))' "$script" || fail "$script must keep the partition-after-rootfs fallback"
  if grep -q 'echo "${disk}p2"' "$script" || grep -q 'echo "${disk}2"' "$script"; then
    fail "$script still hard-codes p2 for SD recordings storage"
  fi
done
grep -q 'equip1-sd-data-part' "$switcher" || fail "storage switch must use the SD partition S15data selected"
grep -q 'equip1-sd-data-part' "$gadget" || fail "USB gadget must use the SD partition S15data selected"

echo "ok - Buildroot SD data provisioning and lookup are present"
