# SD card layout and what Windows does to it

Developer notes for Castles task T-b7458f: why Equip-1 cards stopped booting after
they had been in a Windows PC, how the image layout prevents it, and what
`S15data` does with every card state a computer can leave behind. User-facing
instructions are in [flashing.md](flashing.md).

## Field reports

From the community reports of 2026-08-17 to 2026-08-28 (wiki:
`operations/community-feedback.md`, "Windows SD-card/exFAT and host-flashing
friction"):

- after Windows Disk Management access, or after formatting the remaining SD
  space as exFAT on Windows, the ROCK 2F showed a green LED and a black screen
  and did not boot; the same steps on Linux worked; reflashing fixed it;
- compressed-image flashes (balenaEtcher, Rufus, `dd`) left only the ~1 GB
  rootfs and no EQUIP1 volume, so users went into Disk Management to "fix" the
  card. That first-boot provisioning bug was fixed in `S15data` on 2026-08-29.

These reports were on v0.1.0/v0.2.0 images, before and after the provisioning
fix. On v0.1.0, `S15data` only mounted partition 2 if it existed, so the user's
Windows exFAT volume would simply have been mounted. The failure therefore had
to be below `S15data`: in the partition table.

## Root cause

### 1. Windows rewrites the GPT so that Linux cannot read it (high confidence in the mechanism, not yet reproduced on our hardware)

The v0.2.0 image (`equip-1-v0.2.0-rock2f.img`, inspected byte by byte) had:

| Field | Value |
| --- | --- |
| Protective MBR | one 0xEE entry, sectors 1..2115039 (the image, not the card) |
| Primary GPT | entries at LBA 2, **FirstUsableLBA 17851**, LastUsableLBA 2115006 |
| Backup GPT | LBA 2115039, the end of the *image* |
| p1 rootfs | sectors 17851..2115002, Linux filesystem type, legacy-BIOS-bootable |
| bootloader | `u-boot-rockchip.bin` raw at 32 KiB, outside the table: idbloader at sector 64, `u-boot.itb` at 16384..17850 |

genimage 18 sets FirstUsableLBA to the smallest partition offset
(`image-hd.c`, `header.first_usable_lba = smallest_offset / 512`), so the
bootloader outside the table pushed it to 17851.

Written to any card bigger than the image, the backup GPT is not at the end of
the disk. Rufus' maintainer: "any flat image (compressed or not) that uses GPT
as its partition scheme will result in an invalid GPT" on a bigger disk
([rufus#2573](https://github.com/pbatard/rufus/issues/2573)). In that issue a
Windows 10 user saw the primary header's partition-entry LBA (offset 0x48)
change after the card had been in Windows, with the GPT array landing in the
gap before the first partition where U-Boot lives. A detailed reproduction in
a win32diskimager fork
([README and TESTING-GPT-BUG.md](https://github.com/peacepenguin/win32diskimager))
pins down the rule: on a rescan (card inserted, Disk Management opened,
`diskpart rescan`) Windows moves the backup GPT to the end of the device and
recomputes the primary header's `PartitionEntryLBA` as **`FirstUsableLBA -
32`**, without moving the array. With the usual FirstUsableLBA 34 that is
LBA 2 and harmless; on images that reserve bootloader space before the first
partition the pointer "lands on empty space", the entry CRC no longer matches,
and rk3588 boards stop booting. Windows itself keeps working because it
validates the backup it just wrote. Using FirstUsableLBA 34 is the control
case that survives the rewrite; `sgdisk -e` (backup moved to the end) removes
the trigger.

Applied to the v0.2.0 image: Windows sets `PartitionEntryLBA = 17851 - 32 =
17819`, which is inside `u-boot.itb`. Then:

- **Linux** (`block/partitions/efi.c`, `find_valid_gpt()`, v6.1): the primary
  header fails the entry-array CRC check. Without the `gpt` kernel parameter
  the kernel only looks at the backup if the *primary* was valid, and the msdos
  parser ignores a disk with an 0xEE entry. Result: no partitions, so
  `root=PARTLABEL=rootfs rootwait` waits forever. Green power LED, no userspace,
  so no OLED, no Wi-Fi AP. HDMI may show "Waiting for root device".
- **U-Boot** 2025.07 (`disk/part_efi.c`, `find_valid_gpt()`): falls back to the
  backup GPT at the last LBA, which Windows wrote correctly, so it still loads
  the kernel. That is why it looks like a "dead" device rather than a
  bootloader failure.
- When Windows writes a whole new table (Disk Management creating or deleting
  a volume) and puts the array at the recomputed LBA, it overwrites sectors
  17819..17850, the end of `u-boot.itb`. Then even SPL cannot load U-Boot.

The fact that Linux formatting worked fits: GParted/parted/sgdisk move the
backup to the real end and keep the array at LBA 2. The only Windows step
needed to break a card is letting Windows see it while the backup is not at the
end. Every card that was flashed from the image and never booted, or booted on
v0.1.0 (no GPT repair), qualifies. After a v0.2.0 first boot (`sgdisk -e` in
S15data) the trigger was gone, but any later Disk Management edit applied the
same `FirstUsableLBA - 32` rule.

`src/tests/test_windows_card_states.sh` reproduces both effects on the v0.2.0
layout ("root cause" cases) with an exact copy of its header values.

Confidence: the mechanism is reported by two independent sources
(rufus#2573, the win32diskimager reproduction) and fits every field report
detail, including "Linux formatting worked" and "reflashing helps". It has not
been reproduced on a Windows PC with an Equip-1 card yet; see "Still to
confirm".

### 2. Users had reasons to open Disk Management (high confidence)

Until 2026-08-29 a fresh card showed no EQUIP1 drive at all (first-boot
provisioning failed on compressed images), and the README told users to create
an exFAT partition in the free space themselves. Every user following that
advice on Windows hit cause 1.

### 3. Other Windows behaviour checked and ruled out as boot breakers

| Windows behaviour | Source | Effect on the old image | Effect now |
| --- | --- | --- | --- |
| Only Basic Data partitions get drive letters; other types are "not exposed" | [Windows and GPT FAQ](https://learn.microsoft.com/en-us/windows-hardware/manufacture/desktop/windows-and-gpt-faq), [PARTITION_INFORMATION_GPT](https://learn.microsoft.com/en-us/windows/win32/api/winioctl/ns-winioctl-partition_information_gpt) | rootfs (Linux type) gets no letter, so no "You need to format the disk" prompt on ROCK 2F | same; the bootloader partition (Linux reserved type) is not exposed either |
| "You need to format the disk in drive X:" for partitions Windows cannot read | community reports for MBR Raspberry Pi cards ([RetroPie forum](https://retropie.org.uk/forum/post/89668)) | not on the GPT ROCK 2F image | **Pi 5 image (MBR)**: may appear for the ext4 rootfs; clicking Format destroys rootfs. Documented: click Cancel |
| "Initialize disk" (writes an empty MBR/GPT) | Disk Management, only for disks it sees as uninitialized | destroys the table: no boot | same; only reflashing helps. Documented: click Cancel |
| New Simple Volume: largest free extent, 1 MiB aligned, Basic Data type, name "Basic data partition", NTFS by default | [diskpart create partition primary](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/create-partition-primary), GPT FAQ ("Disk Management snap-in offer only NTFS") | entry 2 after rootfs; boot broke only through cause 1 | adopted (exFAT/FAT) or left alone (NTFS); see below |
| MSR partition | GPT FAQ: required on Windows-partitioned disks, created when Windows first partitions a disk | not created on an already-partitioned disk as far as we know | if it appears, it is ignored (type check), even if it still holds the old FAT boot sector |
| Quick format exFAT: 4 KiB/32 KiB/128 KiB clusters by size, FAT32 offered only up to 32 GB | [KB 140365](https://mskb.pkisolutions.com/kb/140365), [mt32-pi wiki](https://github.com/dwhinham/mt32-pi/wiki/SD-card-preparation) | volume relabelled or label removed | any label/cluster size accepted, relabelled EQUIP1 |
| Writes `System Volume Information` (IndexerVolumeGuid, WPSettings.dat) to mounted volumes | rufus#2573 (maintainer) | none | ignored when deciding if a volume is empty |
| GPT attributes 62/63 (hidden, no drive letter) | PARTITION_INFORMATION_GPT | n/a | defined for Basic Data; set on rootfs/bootloader as a harmless extra (U-Boot reads only bit 2) |

## The layout now (`src/buildroot/configs/genimage.cfg`)

| Sectors | Entry | Content |
| --- | --- | --- |
| 0 | | protective MBR |
| 1, 2..33 | | primary GPT header, entries |
| 34..32767 | p3 `bootloader` | Linux reserved type, hidden + no-automount: 15 KiB padding + `u-boot-rockchip.bin` (idbloader at 64, `u-boot.itb` at 16384) |
| 32768.. | p1 `rootfs` | ext4 1 GiB, legacy-BIOS-bootable, hidden + no-automount, `PARTLABEL=rootfs` |
| 2129920.. (1040 MiB) | p2 `recordings` | Basic Data, 64 MiB FAT, label `EQUIP1`, `EQUIP1-README.TXT` |
| last 33 | | backup GPT |

Why:

- **FirstUsableLBA = 34.** The bootloader partition starts at sector 34, so
  genimage writes 34, which equals entries LBA 2 + 32. Windows' rewrite then
  computes the correct pointer. The test "image layout" fails if this changes.
- **No free space before rootfs.** Nothing outside the partition table, so no
  tool shows "unallocated" space on top of the bootloader. Rockchip's own
  partition layout puts the loader in GPT partitions too (`loader1` at sector
  64, per opensource.rock-chips.com/wiki_Partitions from memory; the site was
  unreachable when this was written).
- **rootfs stays entry 1 and bootable.** U-Boot's bootstd scans only bootable
  partitions if there are any, otherwise only partition 1
  (`boot/bootdev-uclass.c`), so either property alone keeps it found.
- **A factory EQUIP1 volume in the image.** A freshly flashed card shows an
  EQUIP1 drive on Windows and macOS, with a README saying "put it into
  Equip-1, don't format". Users have no reason to open Disk Management.

The factory volume is FAT, not exFAT: genimage 18 has no exFAT image type, and
exfatprogs cannot add a file to an image without mounting it. FAT is shown the
same way by Windows/macOS and is reformatted on first boot anyway. Downside: if
the user copies files onto it before the first boot, it stays a 64 MiB FAT
volume (recordings are then limited to 4 GiB files and 64 MiB). That is
logged; reflashing fixes it.

The Pi 5 image (`genimage-pi5.cfg`) stays MBR (its firmware loads the FAT boot
partition and the kernel uses `root=/dev/mmcblk0p2`) and gets the same factory
volume as p3 with MBR id 0x07. The GPT rewrite does not apply to MBR; the Pi
risk is the "format the disk" prompt for its ext4 rootfs.

Not done, on purpose: the `gpt` kernel parameter would let Linux boot from the
backup GPT on a card Windows already damaged, but it also makes the kernel
trust a stale backup GPT on MBR-formatted USB drives. With the new layout the
primary table stays valid, so it is not needed.

## What `S15data` does with each card state

`src/buildroot/overlay/etc/init.d/S15data`, covered state by state by
`src/tests/test_windows_card_states.sh`:

| Card state | Result |
| --- | --- |
| Fresh flash, any flasher, backup GPT at the image end | backup moved to the card end (`sgdisk -e`), empty factory volume grown to the card (same start and GUID), formatted exFAT EQUIP1, mounted |
| Fresh flash, then Windows rescan (backup moved, System Volume Information written) | same |
| Files copied onto the factory volume before first boot | nothing resized or formatted; mounted as FAT, warning logged |
| EQUIP1 reformatted by Windows (exFAT, any label or none, any cluster size) | relabelled EQUIP1, files kept, mounted |
| EQUIP1 deleted and a New Simple Volume created (exFAT) | adopted, relabelled, files kept |
| NTFS volume (Disk Management default) | left alone; boot continues with rootfs-backed `/data`; logged |
| FAT32 (Explorer default up to 32 GB), empty | converted to exFAT |
| FAT32 with files | mounted as FAT, never formatted; warning about 4 GiB files |
| MSR partition (even with a stale FAT boot sector) | never used or formatted |
| Entries renumbered | data found by type/size/label, not by number; rootfs still found by label |
| Recordings partition deleted, space unallocated | recreated 1 MiB aligned, Basic Data, exFAT EQUIP1 |
| Card exactly the image size | factory FAT converted to exFAT in place |
| mkfs or mount hangs (failing card) | step times out (polling, a D-state process is left behind); storage setup gives up after 90 s; boot continues |
| Format interrupted (power loss) | marker in `/var/lib/equip1/data-format.pending`; next boot formats again instead of mounting a half-written volume |
| Table wiped ("Initialize disk") | does not boot; reflash |

Invariants (asserted after every simulated boot): rootfs and the bootloader
area are byte-identical, the kernel and bootloader still find rootfs, and no
volume with files is resized or formatted. `S15data` refuses to create, resize
or format anything that does not lie entirely after rootfs on the boot card.

`S15data` logs the partition table, the GPT header fields, and each decision to
`/var/log/equip1/boot-crumb.log`, which is copied to `/data/logs/` when a data
volume is mounted. A header whose FirstUsableLBA is not entries LBA + 32 is
logged as a warning.

## Still to confirm on real hardware

Needs a Windows 10 and a Windows 11 PC, a USB card reader and a built-in SD
slot, two 32 GB and one 64/128 GB microSD cards, a ROCK 2F with HDMI, and a
Linux or macOS machine with `sgdisk` to read the cards.

1. **The rewrite rule.** Flash v0.2.0 with balenaEtcher, do not boot it.
   `sudo sgdisk -p` / dump LBA 1 (`dd bs=512 skip=1 count=1 | xxd`). Insert
   into Windows, open Disk Management, eject. Dump LBA 1 again: expect
   `PartitionEntryLBA` 17819 (offset 0x48) and the backup at the last LBA.
   Boot it on the ROCK 2F with HDMI: expect "Waiting for root device
   PARTLABEL=rootfs". Repeat with Disk Management "New Simple Volume" exFAT in
   the free space; compare sectors 16384..17850 with the image (`cmp`).
2. **The new image survives the same steps.** Flash the new image, insert into
   Windows (both PCs, both readers), open Disk Management, eject: LBA 1 must
   show FirstUsableLBA 34 and entries LBA 2; the card must boot and come up
   with EQUIP1 grown to the card (`df -h /data`, `boot-crumb.log`).
3. **Each Windows action** on a booted new-image card, then boot and check
   `/data/logs/boot-crumb.log`: Explorer quick format exFAT (default and
   custom label), Explorer format FAT32 on the 32 GB card, Disk Management
   delete + New Simple Volume (NTFS default, then exFAT), copy files to
   EQUIP1 before the first boot, "Initialize disk" (expect: reflash needed).
   After each: the card boots, recordings survive where expected.
4. **macOS and Linux**: insert a fresh card, let Spotlight index it, eject,
   boot: the factory volume must still be grown (Spotlight litter ignored).
5. **Device behaviour** not covered by the fakes: BusyBox `blkid` output for
   the factory FAT volume and a Windows exFAT volume (Buildroot's BusyBox is
   built without `FEATURE_BLKID_TYPE`, so it prints no `TYPE`; S15data reads
   the boot-sector signatures instead, and the fake blkid omits TYPE too),
   `od -t u8` on BusyBox,
   `partprobe` resizing p2 while rootfs is mounted, `exfatlabel` on the
   device, time for the first-boot format on a slow 128 GB card.
6. **Pi 5**: fresh flash grows p3; on Windows, check whether the rootfs
   format prompt appears and that Cancel leaves the card bootable.
