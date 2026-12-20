#!/usr/bin/env python3
"""Fake SD card model for tests/test_windows_card_states.sh.

A card is a sparse disk-image file with real MBR/GPT structures (written and
read here, and by the real sgdisk the test runs on it). Filesystems are
modelled: each one is a JSON record (type, label, uuid) keyed by its start
sector in IMG.json plus a content directory IMG.d/<start>/, and a recognisable
signature is written to its first sector so overwriting rootfs or the
bootloader area shows up in the fingerprint.

Subcommands emulate:
  * genimage (layout from src/buildroot/configs/genimage*.cfg, flashed to a
    bigger card, i.e. backup GPT at the image end);
  * what Windows does to such a card (rescan rewrite, Disk Management volume
    create/delete, quick format, file copies);
  * how Linux (block/partitions/efi.c, no "gpt" parameter) and U-Boot
    (disk/part_efi.c, boot/bootdev-uclass.c) read the partition table;
  * the device tools S15data calls (blkid, mount, umount, mkfs.exfat,
    exfatlabel, parted for MBR, partprobe).
Only the standard library is used.
"""

import json
import os
import random
import re
import shutil
import struct
import sys
import uuid
import zlib
import hashlib

SECTOR = 512
GPT_ENTRIES = 128
ENTRY_SIZE = 128
ARRAY_SECTORS = GPT_ENTRIES * ENTRY_SIZE // SECTOR  # 32

LINUX_FS = "0fc63daf-8483-4772-8e79-3d69d8477de4"
BASIC_DATA = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
MSR = "e3c9e316-0b5c-4db8-817d-f92df00215ae"
LINUX_RESERVED = "8da63339-0007-60c0-c436-083ac8230908"
SHORTCUTS = {"L": LINUX_FS, "linux": LINUX_FS, "F": BASIC_DATA, "fat32": BASIC_DATA}

ATTR_BOOTABLE = 1 << 2
ATTR_HIDDEN = 1 << 62
ATTR_NO_AUTO = 1 << 63

MIB = 1024 * 1024


# --------------------------------------------------------------------------
# sidecar state

def side_path(img):
    return img + ".json"


def content_root(img):
    return img + ".d"


def load_side(img):
    with open(side_path(img)) as f:
        return json.load(f)


def save_side(img, side):
    with open(side_path(img), "w") as f:
        json.dump(side, f, indent=1, sort_keys=True)


def fs_dir(img, start):
    return os.path.join(content_root(img), str(start))


# --------------------------------------------------------------------------
# raw image access

def rd(img, off, n):
    with open(img, "rb") as f:
        f.seek(off)
        data = f.read(n)
    return data + b"\0" * (n - len(data))


def wr(img, off, data):
    with open(img, "r+b") as f:
        f.seek(off)
        f.write(data)


def img_sectors(img):
    return os.path.getsize(img) // SECTOR


# --------------------------------------------------------------------------
# GPT

def guid_bytes(s):
    return uuid.UUID(s).bytes_le


def guid_str(b):
    return str(uuid.UUID(bytes_le=bytes(b)))


def read_header(img, lba):
    h = rd(img, lba * SECTOR, 92)
    if h[:8] != b"EFI PART":
        return None
    f = struct.unpack("<8sIIIIQQQQ16sQIII", h)
    return {
        "sig": f[0], "rev": f[1], "hsize": f[2], "hcrc": f[3], "my": f[5],
        "alt": f[6], "first": f[7], "last": f[8], "disk_guid": f[9],
        "entries_lba": f[10], "n": f[11], "esize": f[12], "ecrc": f[13],
    }


def pack_header(h):
    raw = struct.pack("<8sIIIIQQQQ16sQIII", b"EFI PART", 0x10000, 92, 0, 0,
                      h["my"], h["alt"], h["first"], h["last"], h["disk_guid"],
                      h["entries_lba"], GPT_ENTRIES, ENTRY_SIZE, h["ecrc"])
    crc = zlib.crc32(raw) & 0xFFFFFFFF
    return raw[:16] + struct.pack("<I", crc) + raw[20:]


def header_valid(img, lba, total):
    """Signature, header CRC, my_lba, usable range, entry CRC (Linux/U-Boot rules)."""
    h = read_header(img, lba)
    if not h:
        return None
    raw = bytearray(rd(img, lba * SECTOR, 92))
    raw[16:20] = b"\0\0\0\0"
    if zlib.crc32(bytes(raw)) & 0xFFFFFFFF != h["hcrc"]:
        return None
    if h["my"] != lba or h["first"] > total - 1 or h["last"] > total - 1:
        return None
    ents = rd(img, h["entries_lba"] * SECTOR, h["n"] * h["esize"])
    if zlib.crc32(ents) & 0xFFFFFFFF != h["ecrc"]:
        return None
    h["entries"] = ents
    return h


def parse_entries(ents):
    out = []
    for i in range(GPT_ENTRIES):
        e = ents[i * ENTRY_SIZE:(i + 1) * ENTRY_SIZE]
        if e[:16] == b"\0" * 16:
            continue
        first, last, attr = struct.unpack("<QQQ", e[32:56])
        name = e[56:128].decode("utf-16le").split("\0")[0]
        out.append({"num": i + 1, "type": guid_str(e[:16]), "guid": guid_str(e[16:32]),
                    "start": first, "end": last, "attr": attr, "name": name})
    return out


def pack_entries(parts):
    ents = bytearray(GPT_ENTRIES * ENTRY_SIZE)
    for p in parts:
        i = p["num"] - 1
        e = guid_bytes(p["type"]) + guid_bytes(p["guid"]) + struct.pack(
            "<QQQ", p["start"], p["end"], p["attr"])
        e += p["name"].encode("utf-16le")[:72].ljust(72, b"\0")
        ents[i * ENTRY_SIZE:(i + 1) * ENTRY_SIZE] = e
    return bytes(ents)


def write_pmbr(img, total):
    mbr = bytearray(SECTOR)
    n = min(total - 1, 0xFFFFFFFF)
    mbr[446:462] = bytes([0, 0, 2, 0, 0xEE, 0xFF, 0xFF, 0xFF]) + struct.pack("<II", 1, n)
    mbr[510:512] = b"\x55\xaa"
    wr(img, 0, bytes(mbr))


def write_gpt(img, parts, first, last, total, disk_guid, entries_lba=2,
              backup_lba=None, entries_at=None):
    """Write primary + backup GPT.

    entries_lba is what the primary header claims; entries_at is where the
    primary array is actually written (default: entries_lba)."""
    if backup_lba is None:
        backup_lba = total - 1
    ents = pack_entries(parts)
    ecrc = zlib.crc32(ents) & 0xFFFFFFFF
    prim = {"my": 1, "alt": backup_lba, "first": first, "last": last,
            "disk_guid": disk_guid, "entries_lba": entries_lba, "ecrc": ecrc}
    wr(img, SECTOR, pack_header(prim).ljust(SECTOR, b"\0"))
    wr(img, (entries_lba if entries_at is None else entries_at) * SECTOR, ents)
    back = dict(prim, my=backup_lba, alt=1, entries_lba=backup_lba - ARRAY_SECTORS)
    wr(img, (backup_lba - ARRAY_SECTORS) * SECTOR, ents)
    wr(img, backup_lba * SECTOR, pack_header(back).ljust(SECTOR, b"\0"))


def gpt_state(img):
    """Primary header + entries as stored (no validation)."""
    h = read_header(img, 1)
    ents = rd(img, h["entries_lba"] * SECTOR, GPT_ENTRIES * ENTRY_SIZE)
    return h, ents


# --------------------------------------------------------------------------
# MBR

def read_mbr(img):
    m = rd(img, 0, SECTOR)
    if m[510:512] != b"\x55\xaa":
        return None
    parts = []
    for i in range(4):
        e = m[446 + 16 * i:462 + 16 * i]
        if e[4] == 0:
            continue
        start, n = struct.unpack("<II", e[8:16])
        parts.append({"num": i + 1, "id": e[4], "boot": e[0], "start": start, "end": start + n - 1})
    return parts


def write_mbr(img, parts):
    m = bytearray(rd(img, 0, SECTOR))
    for i in range(4):
        m[446 + 16 * i:462 + 16 * i] = b"\0" * 16
    for p in parts:
        i = p["num"] - 1
        m[446 + 16 * i:462 + 16 * i] = bytes([p.get("boot", 0), 0, 2, 0, p["id"], 0xFF, 0xFF, 0xFF]) + \
            struct.pack("<II", p["start"], p["end"] - p["start"] + 1)
    m[510:512] = b"\x55\xaa"
    wr(img, 0, bytes(m))


# --------------------------------------------------------------------------
# how Linux and U-Boot read the table

def linux_partitions(img):
    """block/partitions/efi.c find_valid_gpt() without force_gpt, then msdos."""
    total = img_sectors(img)
    mbr = read_mbr(img)
    if mbr is None:
        return None, []
    if any(p["id"] == 0xEE for p in mbr):
        prim = header_valid(img, 1, total)
        if not prim:
            # No backup fallback without the "gpt" kernel parameter, and the
            # msdos parser ignores a disk with a 0xEE entry.
            return "gpt-invalid", []
        return "gpt", parse_entries(prim["entries"])
    return "msdos", [dict(p, name="") for p in mbr]


def uboot_partitions(img):
    """disk/part_efi.c find_valid_gpt(): primary, else backup at the last LBA."""
    total = img_sectors(img)
    mbr = read_mbr(img)
    if mbr and any(p["id"] == 0xEE for p in mbr):
        h = header_valid(img, 1, total) or header_valid(img, total - 1, total)
        return parse_entries(h["entries"]) if h else []
    return [dict(p, name="", attr=ATTR_BOOTABLE if p["boot"] == 0x80 else 0) for p in (mbr or [])]


def uboot_boot_partition(img):
    """bootdev_find_in_blk(): only bootable partitions if any, else only #1."""
    parts = uboot_partitions(img)
    bootable = [p for p in parts if p["attr"] & ATTR_BOOTABLE]
    scan = bootable if bootable else [p for p in parts if p["num"] == 1]
    side = load_side(img)
    for p in sorted(scan, key=lambda p: p["num"]):
        fs = side["fs"].get(str(p["start"]))
        if fs and fs["type"] == "ext4" and os.path.exists(os.path.join(fs_dir(img, p["start"]), "boot/extlinux/extlinux.conf")):
            return p
    return None


# --------------------------------------------------------------------------
# filesystems

FS_SIG = {
    "ext4": (1024 + 56, b"\x53\xef"),
    "exfat": (3, b"EXFAT   "),
    "vfat": (82, b"FAT32   "),
    "fat16": (54, b"FAT16   "),
    "ntfs": (3, b"NTFS    "),
}


def make_fs(img, start, fstype, label="", files=(), uuid_=None, sig=None):
    side = load_side(img)
    side["fs"][str(start)] = {"type": fstype, "label": label, "sig": sig or fstype,
                              "uuid": uuid_ or "%04X-%04X" % (random.randrange(65536), random.randrange(65536))}
    save_side(img, side)
    d = fs_dir(img, start)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    for f in files:
        p = os.path.join(d, f)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write("user data %s\n" % f)
    blk = bytearray(4096)
    off, magic = FS_SIG[sig or fstype]
    blk[off:off + len(magic)] = magic
    wr(img, start * SECTOR, bytes(blk))


def fs_at(img, start):
    side = load_side(img)
    fs = side["fs"].get(str(start))
    if not fs:
        return None
    off, sig = FS_SIG[fs.get("sig", fs["type"])]
    if rd(img, start * SECTOR + off, len(sig)) != sig:
        return None  # overwritten
    return fs


# --------------------------------------------------------------------------
# genimage emulation

def parse_size(s):
    s = s.strip().strip('"')
    m = re.fullmatch(r"(\d+)([KMG]?)", s)
    mult = {"": 1, "K": 1024, "M": MIB, "G": 1024 * MIB}[m.group(2)]
    return int(m.group(1)) * mult


def parse_genimage(path):
    """Minimal parser for our genimage.cfg files: images and their partitions."""
    text = re.sub(r"#.*", "", open(path).read())
    tokens = re.findall(r'"[^"]*"|[{}=]|[^\s{}="]+', text)
    pos = 0

    def block():
        nonlocal pos
        items = []
        while pos < len(tokens):
            t = tokens[pos]
            if t == "}":
                pos += 1
                return items
            if pos + 1 < len(tokens) and tokens[pos + 1] == "=":
                if tokens[pos + 2] == "{":  # list value: files = { "a", "b" }
                    end = tokens.index("}", pos + 3)
                    items.append((t, [x.strip('"') for x in tokens[pos + 3:end] if x != ","]))
                    pos = end + 1
                    continue
                items.append((t, tokens[pos + 2].strip('"')))
                pos += 3
                continue
            # section: name [arg] {
            name = t
            pos += 1
            arg = None
            if tokens[pos] != "{":
                arg = tokens[pos].strip('"')
                pos += 1
            pos += 1  # {
            items.append((name, (arg, block())))
        return items

    top = block()
    images = {}
    for name, val in top:
        if name == "image":
            images[val[0]] = val[1]
    return images


def genimage_layout(cfg_path, image_sizes):
    """Partition offsets/sizes exactly as genimage 18 computes them (image-hd.c)."""
    images = parse_genimage(cfg_path)
    sd = images["sdcard.img"]
    hdopts = {}
    parts = []
    for k, v in sd:
        if k == "hdimage":
            hdopts = dict(v[1])
        elif k == "partition":
            parts.append((v[0], dict(v[1])))
    ptype = hdopts.get("partition-table-type", "mbr")
    img_align = parse_size(hdopts.get("align", "512"))
    now = 512 + (32 * SECTOR + 512 if ptype == "gpt" else 0)  # MBR, then GPT header+array
    out = []
    for name, o in parts:
        in_table = o.get("in-partition-table", "true") != "false"
        align = parse_size(o["align"]) if "align" in o else (img_align if in_table else 1)
        offset = parse_size(o["offset"]) if "offset" in o else 0
        if not offset and in_table:
            offset = -(-now // align) * align
        size = parse_size(o["size"]) if "size" in o else -(-image_sizes[o["image"]] // align) * align
        assert offset % align == 0, (name, offset, align)
        out.append({"name": name, "offset": offset, "size": size, "in_table": in_table, "opts": o})
        now = max(now, offset + size)
    end = now + (33 * SECTOR if ptype == "gpt" else 0)
    img_size = -(-end // 4096) * 4096 if ptype == "gpt" else now
    return ptype, out, img_size


def cmd_make(args):
    """make IMG CARD_BYTES LAYOUT [CFG] -- flash an image to a bigger card."""
    img, card_bytes, layout = args[0], int(args[1]), args[2]
    for p in (img, side_path(img)):
        if os.path.exists(p):
            os.remove(p)
    shutil.rmtree(content_root(img), ignore_errors=True)
    os.makedirs(content_root(img))
    with open(img, "wb") as f:
        f.truncate(card_bytes)
    save_side(img, {"fs": {}, "protected": [], "layout": layout})
    rnd = random.Random(1234)
    disk_guid = uuid.UUID(int=rnd.getrandbits(128)).bytes_le
    total = card_bytes // SECTOR

    uboot_bytes = 8_765_440  # sectors 64..17183 (idbloader) + u-boot.itb at 16384
    if layout == "old":
        # v0.2.0 release image, as inspected: rootfs 17851..2115002, backup at 2115039.
        rootfs = {"num": 1, "type": LINUX_FS, "guid": str(uuid.UUID(int=rnd.getrandbits(128))),
                  "start": 17851, "end": 2115002, "attr": ATTR_BOOTABLE, "name": "rootfs"}
        write_pmbr(img, 2115040)
        write_gpt(img, [rootfs], 17851, 2115006, 2115040, disk_guid, backup_lba=2115039)
        boot_region = (64, 17850)
        parts = [rootfs]
        write_boot_area(img, 64 * SECTOR, 17851 * SECTOR - 64 * SECTOR, rnd)
    else:
        cfg = args[3]
        sizes = {"rootfs.ext2": 1024 * MIB, "rootfs.ext4": 1024 * MIB, "data.vfat": 64 * MIB,
                 "bootloader.img": 15 * 1024 + uboot_bytes, "boot.vfat": 64 * MIB}
        ptype, lay, img_size = genimage_layout(cfg, sizes)
        img_total = img_size // SECTOR
        parts = []
        num = 0
        for p in lay:
            if not p["in_table"]:
                continue
            num += 1
            o = p["opts"]
            if ptype == "gpt":
                attr = 0
                attr |= ATTR_BOOTABLE if o.get("bootable") == "true" else 0
                attr |= ATTR_HIDDEN if o.get("hidden") == "true" else 0
                attr |= ATTR_NO_AUTO if o.get("no-automount") == "true" else 0
                t = o.get("partition-type-uuid", "L")
                parts.append({"num": num, "type": SHORTCUTS.get(t, t),
                              "guid": str(uuid.UUID(int=rnd.getrandbits(128))),
                              "start": p["offset"] // SECTOR,
                              "end": (p["offset"] + p["size"]) // SECTOR - 1,
                              "attr": attr, "name": p["name"], "image": o.get("image")})
            else:
                parts.append({"num": num, "id": int(o["partition-type"], 16),
                              "boot": 0x80 if o.get("bootable") == "true" else 0,
                              "start": p["offset"] // SECTOR,
                              "end": (p["offset"] + p["size"]) // SECTOR - 1,
                              "name": p["name"], "image": o.get("image")})
        if ptype == "gpt":
            first = min(p["start"] for p in parts)  # genimage: smallest partition offset
            write_pmbr(img, img_total)
            write_gpt(img, parts, first, img_total - 1 - 33, img_total, disk_guid, backup_lba=img_total - 1)
        else:
            write_mbr(img, parts)
        boot_region = None
        for p in parts:
            if p["image"] == "bootloader.img":
                boot_region = (p["start"], p["end"])
                write_boot_area(img, p["start"] * SECTOR + 15 * 1024, uboot_bytes, rnd)
            elif p["image"] == "boot.vfat":
                boot_region = (p["start"], p["end"])
        rootfs = next(p for p in parts if p["name"] == "rootfs")

    # rootfs content: superblock signature + extlinux.conf + fingerprint data
    make_fs(img, rootfs["start"], "ext4", "rootfs", files=["boot/extlinux/extlinux.conf"], uuid_="ROOTFS-UUID")
    wr(img, rootfs["start"] * SECTOR + 8192, rnd.randbytes(MIB))
    wr(img, (rootfs["end"] + 1) * SECTOR - MIB, rnd.randbytes(MIB))
    side = load_side(img)
    side["protected"] = [[rootfs["start"], rootfs["end"]]]
    if boot_region:
        side["protected"].append(list(boot_region))
    side["protected"].append([0, 0])  # MBR boot code area is checked loosely below
    save_side(img, side)

    if layout != "old":
        for p in parts:
            if p.get("image") == "data.vfat":
                # mkdosfs makes a 64 MiB volume FAT16.
                make_fs(img, p["start"], "vfat", "EQUIP1", uuid_="FACT-0001", sig="fat16")
                readme = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..",
                                      "buildroot", "overlay", "usr", "share", "equip1",
                                      "data-volume", "EQUIP1-README.TXT")
                shutil.copy(readme, os.path.join(fs_dir(img, p["start"]), "EQUIP1-README.TXT"))
            elif p.get("image") == "boot.vfat":
                make_fs(img, p["start"], "vfat", "bootfs", files=["config.txt"])


def write_boot_area(img, off, n, rnd):
    wr(img, off, rnd.randbytes(n))


def cmd_fingerprint(args):
    """fingerprint IMG -- hash of rootfs and bootloader regions."""
    img = args[0]
    side = load_side(img)
    h = hashlib.sha256()
    for a, b in side["protected"]:
        if a == b == 0:
            continue
        # Bootloader area fully; rootfs: first and last 2 MiB (all that was written).
        n = (b - a + 1) * SECTOR
        if n <= 32 * MIB:
            h.update(rd(img, a * SECTOR, n))
        else:
            h.update(rd(img, a * SECTOR, 2 * MIB))
            h.update(rd(img, (b + 1) * SECTOR - 2 * MIB, 2 * MIB))
    print(h.hexdigest())


# --------------------------------------------------------------------------
# Windows behaviour

def windows_rewrite(img, parts, mode):
    """Rewrite the GPT the way Windows does (see src/docs/sd-card-layout.md).

    Windows moves the backup to the last LBA and recomputes the primary
    PartitionEntryLBA as FirstUsableLBA - 32. "pointer": only the header is
    rewritten (array stays at LBA 2, as reported for rescans); "full": the
    array is also written at the new location (partition create/delete)."""
    total = img_sectors(img)
    h, _ = gpt_state(img)
    first = h["first"]
    entries_lba = first - ARRAY_SECTORS
    entries_at = entries_lba if mode == "full" else 2
    write_pmbr(img, total)
    write_gpt(img, parts, first, total - 34, total, h["disk_guid"],
              entries_lba=entries_lba, backup_lba=total - 1, entries_at=entries_at)


def current_parts(img):
    """Partitions as Windows sees them: it validates the backup it can find."""
    total = img_sectors(img)
    h = header_valid(img, 1, total) or header_valid(img, total - 1, total)
    if not h:
        hp = read_header(img, 1)
        h = header_valid(img, hp["alt"], total) if hp else None
    return parse_entries(h["entries"]) if h else []


def cmd_windows_rescan(args):
    """windows-rescan IMG -- card inserted / Disk Management opened."""
    img = args[0]
    h = read_header(img, 1)
    if h["alt"] != img_sectors(img) - 1:
        windows_rewrite(img, current_parts(img), "pointer")
    add_svi(img)


def add_svi(img):
    """Windows mounts Basic Data volumes and creates System Volume Information."""
    side = load_side(img)
    for p in current_parts(img):
        fs = side["fs"].get(str(p["start"]))
        if p["type"] == BASIC_DATA and fs and fs["type"] in ("vfat", "exfat", "ntfs"):
            d = os.path.join(fs_dir(img, p["start"]), "System Volume Information")
            os.makedirs(d, exist_ok=True)
            open(os.path.join(d, "IndexerVolumeGuid"), "w").write("{guid}\n")
            open(os.path.join(d, "WPSettings.dat"), "w").write("x\n")


def cmd_windows_new_volume(args):
    """windows-new-volume IMG FS LABEL [--delete N] [--msr] [--files a,b]"""
    img, fstype, label = args[0], args[1], args[2]
    rest = args[3:]
    parts = current_parts(img)
    files = []
    msr = False
    while rest:
        a = rest.pop(0)
        if a == "--delete":
            n = int(rest.pop(0))
            parts = [p for p in parts if p["num"] != n]
        elif a == "--msr":
            msr = True
        elif a == "--files":
            files = rest.pop(0).split(",")
    total = img_sectors(img)
    last = total - 34
    used = sorted((p["start"], p["end"]) for p in parts)
    h = read_header(img, 1)
    # Largest free extent, 1 MiB aligned (Disk Management default).
    free, cur = [], h["first"]
    for s, e in used:
        if s > cur:
            free.append((cur, s - 1))
        cur = max(cur, e + 1)
    free.append((cur, last))
    free = [(-(-s // 2048) * 2048, e) for s, e in free]
    s, e = max(free, key=lambda x: x[1] - x[0])

    def next_num():
        n = 1
        while any(p["num"] == n for p in parts):
            n += 1
        return n

    if msr:
        parts.append({"num": next_num(), "type": MSR, "guid": str(uuid.uuid4()), "start": s,
                      "end": s + 16 * 2048 - 1, "attr": 0, "name": "Microsoft reserved partition"})
        s += 16 * 2048
    new = {"num": next_num(), "type": BASIC_DATA, "guid": str(uuid.uuid4()), "start": s,
           "end": e, "attr": 0, "name": "Basic data partition"}
    parts.append(new)
    windows_rewrite(img, parts, "full")
    make_fs(img, s, fstype, label, files=files)
    add_svi(img)
    print(new["num"])


def cmd_windows_format(args):
    """windows-format IMG NUM FS LABEL -- Explorer/Disk Management quick format."""
    img, num, fstype, label = args[0], int(args[1]), args[2], args[3]
    p = next(p for p in current_parts(img) if p["num"] == num)
    make_fs(img, p["start"], fstype, label)
    add_svi(img)


def cmd_windows_copy(args):
    """windows-copy IMG NUM NAME... -- user copies files onto volume NUM."""
    img, num = args[0], int(args[1])
    p = next(p for p in current_parts(img) if p["num"] == num)
    for name in args[2:]:
        path = os.path.join(fs_dir(img, p["start"]), name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").write("user data\n")
    add_svi(img)


def cmd_windows_reorder(args):
    """windows-reorder IMG -- hypothetical: entries renumbered by start sector."""
    img = args[0]
    parts = sorted(current_parts(img), key=lambda p: p["start"])
    for i, p in enumerate(parts):
        p["num"] = i + 1
    windows_rewrite(img, parts, "full")


def cmd_windows_initialize(args):
    """windows-initialize IMG -- 'Initialize Disk' (GPT): empty table."""
    img = args[0]
    total = img_sectors(img)
    write_pmbr(img, total)
    write_gpt(img, [], 34, total - 34, total, uuid.uuid4().bytes_le)


def cmd_mbr_windows_format_rootfs(args):
    img = args[0]
    p = next(p for p in read_mbr(img) if p["id"] == 0x83)
    make_fs(img, p["start"], "exfat", "")


# --------------------------------------------------------------------------
# kernel view (sysfs) and device tools

def cmd_boot(args):
    """boot IMG SYSFS DEVDIR -- what the kernel sees at boot; exit 1 if no rootfs."""
    img, sysfs, devdir = args
    table, parts = linux_partitions(img)
    write_sysfs(img, sysfs, devdir, parts)
    side = load_side(img)
    ok = any((side["fs"].get(str(p["start"])) or {}).get("label") == "rootfs" and p.get("name") in ("rootfs", "")
             for p in parts)
    print("table=%s partitions=%d rootfs=%s" % (table, len(parts), "found" if ok else "MISSING"))
    sys.exit(0 if ok else 1)


def write_sysfs(img, sysfs, devdir, parts):
    blk = os.path.join(sysfs, "block", "mmcblk0")
    shutil.rmtree(os.path.join(sysfs, "block"), ignore_errors=True)
    os.makedirs(blk)
    open(os.path.join(blk, "size"), "w").write("%d\n" % img_sectors(img))
    os.makedirs(devdir, exist_ok=True)
    for f in os.listdir(devdir):
        if f.startswith("mmcblk0p"):
            os.remove(os.path.join(devdir, f))
    open(os.path.join(devdir, "mmcblk0"), "w").close()
    for p in parts:
        d = os.path.join(blk, "mmcblk0p%d" % p["num"])
        os.makedirs(d)
        open(os.path.join(d, "partition"), "w").write("%d\n" % p["num"])
        open(os.path.join(d, "start"), "w").write("%d\n" % p["start"])
        open(os.path.join(d, "size"), "w").write("%d\n" % (p["end"] - p["start"] + 1))
        open(os.path.join(d, "uevent"), "w").write("PARTN=%d\nPARTNAME=%s\n" % (p["num"], p.get("name", "")))
        open(os.path.join(devdir, "mmcblk0p%d" % p["num"]), "w").close()


def cmd_partprobe(args):
    """partprobe IMG SYSFS DEVDIR -- BLKPG update of the kernel view."""
    img, sysfs, devdir = args
    _, parts = linux_partitions(img)
    write_sysfs(img, sysfs, devdir, parts)


def kernel_parts(sysfs):
    blk = os.path.join(sysfs, "block", "mmcblk0")
    out = {}
    for n in os.listdir(blk):
        if n.startswith("mmcblk0p"):
            d = os.path.join(blk, n)
            out["/dev/" + n] = (int(open(os.path.join(d, "start")).read()),
                                int(open(os.path.join(d, "size")).read()))
    return out


def cmd_blkid(args):
    """blkid IMG SYSFS [DEV...] -- BusyBox-style output."""
    img, sysfs = args[0], args[1]
    want = [a for a in args[2:] if a.startswith("/dev/")]
    for dev, (start, size) in sorted(kernel_parts(sysfs).items()):
        if want and dev not in want:
            continue
        fs = fs_at(img, start)
        if not fs:
            continue
        line = '%s:' % dev
        if fs["label"]:
            line += ' LABEL="%s"' % fs["label"]
        line += ' UUID="%s"' % fs["uuid"]
        # Buildroot's BusyBox is built without FEATURE_BLKID_TYPE: no TYPE.
        if os.environ.get("FAKE_BLKID_TYPE"):
            line += ' TYPE="%s"' % fs["type"]
        print(line)


def dev_start(sysfs, dev):
    kp = kernel_parts(sysfs)
    if dev not in kp:
        sys.stderr.write("%s: no such device\n" % dev)
        sys.exit(1)
    return kp[dev]


def cmd_mkfs(args):
    """mkfs IMG SYSFS DEV LABEL"""
    img, sysfs, dev, label = args
    start, size = dev_start(sysfs, dev)
    make_fs(img, start, "exfat", label)
    log_call(img, "mkfs %s start=%d size=%d" % (dev, start, size))


def cmd_label(args):
    img, sysfs, dev, label = args
    start, _ = dev_start(sysfs, dev)
    fs = fs_at(img, start)
    if not fs or fs["type"] != "exfat":
        sys.stderr.write("exfatlabel: %s: not exfat\n" % dev)
        sys.exit(1)
    side = load_side(img)
    side["fs"][str(start)]["label"] = label
    save_side(img, side)
    log_call(img, "label %s %s" % (dev, label))


def cmd_mount(args):
    """mount IMG SYSFS PROC_MOUNTS TYPE OPTS DEV DIR"""
    img, sysfs, mounts, fstype, opts, dev, d = args
    start, _ = dev_start(sysfs, dev)
    fs = fs_at(img, start)
    if not fs or fs["type"] != fstype:
        sys.stderr.write("mount: mounting %s on %s failed: Invalid argument\n" % (dev, d))
        sys.exit(1)
    if os.path.islink(d):
        sys.stderr.write("mount: %s busy\n" % d)
        sys.exit(1)
    if os.path.isdir(d):
        os.rmdir(d)  # fails loudly if the mountpoint has content
    os.symlink(fs_dir(img, start), d)
    with open(mounts, "a") as f:
        f.write("%s %s %s %s 0 0\n" % (dev, d, fstype, opts))
    log_call(img, "mount %s %s %s %s" % (fstype, opts, dev, os.path.basename(d)))


def cmd_umount(args):
    """umount PROC_MOUNTS DIR"""
    mounts, d = args
    lines = open(mounts).read().splitlines() if os.path.exists(mounts) else []
    keep = [l for l in lines if l.split()[1] != d]
    if len(keep) == len(lines):
        sys.stderr.write("umount: %s: not mounted\n" % d)
        sys.exit(1)
    open(mounts, "w").write("".join(l + "\n" for l in keep))
    os.remove(d)
    os.mkdir(d)


def log_call(img, msg):
    with open(img + ".calls", "a") as f:
        f.write(msg + "\n")


def cmd_parted(args):
    """parted IMG ARGS... -- the MBR subset S15data uses."""
    img = args[0]
    a = [x for x in args[1:] if x not in ("-s", "-m")]
    if a[:2] == ["unit", "s"]:
        a = a[2:]
    parts = read_mbr(img)
    total = img_sectors(img)

    def sec(x):
        return total - 1 if x == "100%" else int(x.rstrip("s"))

    if a[0] == "resizepart":
        n, end = int(a[1]), sec(a[2])
        for p in parts:
            if p["num"] == n:
                p["end"] = end
        write_mbr(img, parts)
    elif a[0] == "mkpart":
        assert a[1] == "primary", "msdos mkpart needs a partition type"
        rest = a[2:]
        pid = 0x83
        if len(rest) == 3:
            pid = {"ntfs": 0x07, "fat32": 0x0C}[rest[0]]
            rest = rest[1:]
        n = next(i for i in range(1, 5) if not any(p["num"] == i for p in parts))
        parts.append({"num": n, "id": pid, "boot": 0, "start": sec(rest[0]), "end": sec(rest[1])})
        write_mbr(img, parts)
    else:
        sys.stderr.write("fake parted: unsupported %r\n" % a)
        sys.exit(1)
    log_call(img, "parted " + " ".join(a))


def cmd_show(args):
    """show IMG SYSFS -- partitions and filesystems (for assertions/debugging)."""
    img, sysfs = args
    h = read_header(img, 1)
    if h:
        print("gpt first=%d entries=%d alt=%d last=%d" % (h["first"], h["entries_lba"], h["alt"], h["last"]))
    for dev, (start, size) in sorted(kernel_parts(sysfs).items()):
        fs = fs_at(img, start)
        files = sorted(os.listdir(fs_dir(img, start))) if fs else []
        print("%s start=%d size=%d %s label=%s files=%s" % (
            dev, start, size, fs["type"] if fs else "-", fs["label"] if fs else "-", ",".join(files)))


def cmd_uboot(args):
    """uboot IMG -- exit 0 if U-Boot would find extlinux on a bootable partition."""
    p = uboot_boot_partition(args[0])
    print("uboot boots partition %s" % (p["num"] if p else "NONE"))
    sys.exit(0 if p else 1)


def cmd_gpt(args):
    """gpt IMG FIELD -- print a primary header field."""
    h = read_header(args[0], 1)
    print(h[args[1]])


def cmd_entries(args):
    """entries IMG -- partitions from the (valid) table, for assertions."""
    for p in current_parts(args[0]):
        print("%d %s %d %d 0x%x %s" % (p["num"], p["type"], p["start"], p["end"], p["attr"], p["name"]))


COMMANDS = {
    "make": cmd_make, "fingerprint": cmd_fingerprint, "boot": cmd_boot,
    "partprobe": cmd_partprobe, "blkid": cmd_blkid, "mkfs": cmd_mkfs,
    "label": cmd_label, "mount": cmd_mount, "umount": cmd_umount,
    "parted": cmd_parted, "show": cmd_show, "uboot": cmd_uboot, "gpt": cmd_gpt,
    "entries": cmd_entries,
    "windows-rescan": cmd_windows_rescan, "windows-new-volume": cmd_windows_new_volume,
    "windows-format": cmd_windows_format, "windows-copy": cmd_windows_copy,
    "windows-reorder": cmd_windows_reorder, "windows-initialize": cmd_windows_initialize,
    "mbr-windows-format-rootfs": cmd_mbr_windows_format_rootfs,
}

if __name__ == "__main__":
    COMMANDS[sys.argv[1]](sys.argv[2:])
