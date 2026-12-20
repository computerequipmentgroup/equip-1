#!/usr/bin/env bash
# Compiles libiec61883's DV receive path (src/dv.c) against a stub libraw1394
# and feeds it synthetic IEC 61883 CIP packets, once unpatched and once with
# the Buildroot patches from src/buildroot/external/package/libiec61883/.
# dvgrab uses this receiver for DV25 always, and for DVCPRO50/HD only when its
# start-up probe saw no packets or CIP FN 0 (see the patch description).
# Needs the libiec61883-1.2.0 tarball (the Buildroot download): set
# EQUIP1_LIBIEC61883_TARBALL, or BR2_DL_DIR; skipped when neither is found.
set -euo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }
skip() { echo "skip - libiec61883 DV receive harness: $*"; exit 0; }

root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root"

tarball="${EQUIP1_LIBIEC61883_TARBALL:-}"
if [ -z "$tarball" ]; then
    for candidate in \
        "${BR2_DL_DIR:-/nonexistent}/libiec61883/libiec61883-1.2.0.tar.gz" \
        "src/buildroot/dl/libiec61883/libiec61883-1.2.0.tar.gz" \
        "$HOME/buildroot/dl/libiec61883/libiec61883-1.2.0.tar.gz"; do
        if [ -f "$candidate" ]; then
            tarball="$candidate"
            break
        fi
    done
fi
[ -n "$tarball" ] && [ -f "$tarball" ] || skip "no libiec61883-1.2.0 tarball (set EQUIP1_LIBIEC61883_TARBALL)"
command -v cc >/dev/null 2>&1 || skip "no C compiler"
command -v patch >/dev/null 2>&1 || skip "no patch tool"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

mkdir -p "$tmp/orig" "$tmp/patched" "$tmp/stub/libraw1394" "$tmp/endian"
tar -xzf "$tarball" -C "$tmp/orig"
tar -xzf "$tarball" -C "$tmp/patched"
for patch_file in src/buildroot/external/package/libiec61883/0*.patch; do
    patch -d "$tmp/patched/libiec61883-1.2.0" -p1 -s <"$patch_file" || fail "patch does not apply: $patch_file"
done

# Just enough of libraw1394 for dv.c; the harness captures the receive handler.
cat >"$tmp/stub/libraw1394/raw1394.h" <<'H'
#ifndef EQUIP1_STUB_RAW1394_H
#define EQUIP1_STUB_RAW1394_H
#include <stdint.h>
#include <sys/types.h>
typedef unsigned int quadlet_t;
typedef unsigned long long octlet_t;
typedef unsigned short nodeid_t;
typedef unsigned long long nodeaddr_t;
typedef unsigned char byte_t;
typedef struct raw1394_handle *raw1394handle_t;
enum raw1394_iso_speed { RAW1394_ISO_SPEED_100 = 0, RAW1394_ISO_SPEED_200 = 1, RAW1394_ISO_SPEED_400 = 2 };
enum raw1394_iso_dma_recv_mode { RAW1394_DMA_DEFAULT = -1, RAW1394_DMA_BUFFERFILL = 1, RAW1394_DMA_PACKET_PER_BUFFER = 2 };
enum raw1394_iso_disposition { RAW1394_ISO_OK = 0, RAW1394_ISO_DEFER = 1, RAW1394_ISO_ERROR = 2, RAW1394_ISO_STOP = 3,
	RAW1394_ISO_STOP_NOSYNC = 4, RAW1394_ISO_AGAIN = 5 };
typedef enum raw1394_iso_disposition (*raw1394_iso_xmit_handler_t)(raw1394handle_t, unsigned char *, unsigned int *,
	unsigned char *, unsigned char *, int, unsigned int);
typedef enum raw1394_iso_disposition (*raw1394_iso_recv_handler_t)(raw1394handle_t, unsigned char *, unsigned int,
	unsigned char, unsigned char, unsigned char, unsigned int, unsigned int);
int raw1394_iso_xmit_init(raw1394handle_t, raw1394_iso_xmit_handler_t, unsigned int, unsigned int, unsigned char,
	enum raw1394_iso_speed, int);
int raw1394_iso_recv_init(raw1394handle_t, raw1394_iso_recv_handler_t, unsigned int, unsigned int, unsigned char,
	enum raw1394_iso_dma_recv_mode, int);
int raw1394_iso_xmit_start(raw1394handle_t, int, int);
int raw1394_iso_recv_start(raw1394handle_t, int, int, int);
int raw1394_iso_xmit_sync(raw1394handle_t);
int raw1394_iso_recv_flush(raw1394handle_t);
void raw1394_iso_shutdown(raw1394handle_t);
void raw1394_set_userdata(raw1394handle_t, void *);
void *raw1394_get_userdata(raw1394handle_t);
#endif
H

extra_includes=()
if ! printf '#include <endian.h>\n' | cc -E -x c - >/dev/null 2>&1; then
    # macOS has no <endian.h>; libiec61883 only needs the byte-order macros.
    cat >"$tmp/endian/endian.h" <<'H'
#define __LITTLE_ENDIAN 1234
#define __BIG_ENDIAN 4321
#define __BYTE_ORDER __LITTLE_ENDIAN
H
    extra_includes=(-I"$tmp/endian")
fi

# Reads <u32 length><packet> records from stdin into the DV frame receiver
# (channel 63) and writes <u32 length><u8 complete><frame> records to stdout.
# Packets longer than the receive buffer are cut like the kernel does, with
# the on-wire length still reported.
cat >"$tmp/harness.c" <<'C'
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "iec61883-private.h"

struct raw1394_handle { int unused; };
static raw1394_iso_recv_handler_t recv_handler;
static unsigned int recv_max_packet;
static void *user_data;

int raw1394_iso_xmit_init(raw1394handle_t h, raw1394_iso_xmit_handler_t f, unsigned int b, unsigned int m,
	unsigned char c, enum raw1394_iso_speed s, int i) { return -1; }
int raw1394_iso_recv_init(raw1394handle_t h, raw1394_iso_recv_handler_t f, unsigned int b, unsigned int m,
	unsigned char c, enum raw1394_iso_dma_recv_mode mode, int i) { recv_handler = f; recv_max_packet = m; return 0; }
int raw1394_iso_xmit_start(raw1394handle_t h, int a, int b) { return 0; }
int raw1394_iso_recv_start(raw1394handle_t h, int a, int b, int c) { return 0; }
int raw1394_iso_xmit_sync(raw1394handle_t h) { return 0; }
int raw1394_iso_recv_flush(raw1394handle_t h) { return 0; }
void raw1394_iso_shutdown(raw1394handle_t h) { }
void raw1394_set_userdata(raw1394handle_t h, void *d) { user_data = d; }
void *raw1394_get_userdata(raw1394handle_t h) { return user_data; }
void iec61883_cip_init(struct iec61883_cip *cip, int format, int fdf, int rate, int dbs, int syt) { }
void iec61883_cip_set_transmission_mode(struct iec61883_cip *cip, int mode) { }
int iec61883_cip_get_max_packet_size(struct iec61883_cip *cip) { return 0; }
int iec61883_cip_fill_header(raw1394handle_t h, struct iec61883_cip *cip, struct iec61883_packet *p) { return 0; }

static void put_u32(unsigned int v) {
	unsigned char b[4] = { v & 0xff, (v >> 8) & 0xff, (v >> 16) & 0xff, (v >> 24) & 0xff };
	fwrite(b, 1, 4, stdout);
}

static int frame(unsigned char *data, int len, int complete, void *cb) {
	put_u32((unsigned int) len);
	fputc(complete ? 1 : 0, stdout);
	fwrite(data, 1, (size_t) len, stdout);
	return 0;
}

int main(void) {
	static unsigned char packet[1 << 16];
	unsigned char lb[4];
	struct raw1394_handle handle;
	iec61883_dv_fb_t fb = iec61883_dv_fb_init(&handle, frame, NULL);
	if (!fb || iec61883_dv_fb_start(fb, 63) != 0)
		return 2;
	while (fread(lb, 1, 4, stdin) == 4) {
		unsigned int len = lb[0] | lb[1] << 8 | lb[2] << 16 | (unsigned int) lb[3] << 24;
		if (len > sizeof(packet) || fread(packet, 1, len, stdin) != len)
			return 3;
		if (len > recv_max_packet + 8)
			memset(packet + recv_max_packet + 8, 0xEE, len - recv_max_packet - 8);
		recv_handler(&handle, packet, len, 63, 1, 0, 0, 0);
	}
	fprintf(stderr, "max_packet=%u incomplete=%u\n", recv_max_packet, iec61883_dv_fb_get_incomplete(fb));
	iec61883_dv_fb_close(fb);
	return 0;
}
C

# EQUIP1_HARNESS_ASAN=1 builds the patched receiver with AddressSanitizer
# (opt-in: ASan binaries hang at startup on some macOS setups).
sanitize=()
if [ "${EQUIP1_HARNESS_ASAN:-0}" = "1" ]; then
    sanitize=(-fsanitize=address -fno-omit-frame-pointer)
fi
for variant in orig patched; do
    src_dir="$tmp/$variant/libiec61883-1.2.0/src"
    flags=(-std=gnu99 -w -I"$tmp/stub" ${extra_includes[@]+"${extra_includes[@]}"} -I"$src_dir")
    if [ "$variant" = patched ]; then
        flags+=(${sanitize[@]+"${sanitize[@]}"})
    fi
    cc "${flags[@]}" "$tmp/harness.c" "$src_dir/dv.c" -o "$tmp/harness-$variant" || fail "harness does not build ($variant)"
done

PYTHONPATH=src:src/tests HARNESS_DIR="$tmp" python3 - <<'PY' || fail "patched libiec61883 must reassemble DV25/DVCPRO50/DVCPRO HD frames"
import os
import struct
import subprocess
from dif_synth import CAMERA_FN, build_cip, build_stream, packetize
from equip1d import dif

tmp = os.environ["HARNESS_DIR"]

def run(variant, packets):
    stdin = b"".join(struct.pack("<I", len(packet)) + packet for packet in packets)
    proc = subprocess.run([f"{tmp}/harness-{variant}"], input=stdin, capture_output=True, check=True)
    frames, out = [], proc.stdout
    while out:
        length, complete = struct.unpack("<IB", out[:5])
        frames.append((out[5:5 + length], complete))
        out = out[5 + length:]
    stats = dict(item.split("=") for item in proc.stderr.decode().split())
    return frames, stats

cases = [
    (dif.DV25_525, 1, 0x00),
    (dif.DV25_625, 1, 0x80),
    (dif.DVCPRO50_525, 2, 0x74),
    (dif.DVCPRO50_625, 2, 0xF4),
    (dif.DVCPROHD_1080I60, 4, 0x70),
    (dif.DVCPROHD_1080I50, 4, 0xF0),
    (dif.DVCPROHD_720P60, 4, 0x70),
    (dif.DVCPROHD_720P50, 4, 0xF0),
]
for profile, blocks, fdf in cases:
    frames_in = 3
    # One extra frame: the framer emits a frame when the next one starts.
    stream = build_stream(profile, frames_in + 1, seed=blocks)
    # dvgrab sends FN 1/2 streams (what cameras send) to its own raw iso
    # receiver and only falls back to this one when its start-up probe saw
    # no packets, or for FN 0: the block count must come from the packet
    # size alone, whatever FN says.
    for fn in sorted({CAMERA_FN[blocks], 0}):
        packets = packetize(stream, blocks, fdf, fn=fn)
        patched, stats = run("patched", packets)
        assert stats["max_packet"] == "1928", stats
        assert len(patched) == frames_in, (profile.name, fn, len(patched))
        for index, (frame, complete) in enumerate(patched):
            expected = stream[index * profile.frame_bytes:(index + 1) * profile.frame_bytes]
            assert len(frame) == profile.frame_bytes, (profile.name, fn, index, len(frame))
            assert complete == 1 and frame == expected, (profile.name, fn, index)
        original, _ = run("orig", packets)
        if blocks == 1:
            # 25 Mb/s DV is framed exactly as before.
            assert original == patched, profile.name
        else:
            # Unpatched: every 968/1928-byte packet is dropped, nothing arrives.
            assert original == [], (profile.name, fn, len(original))

# Lost packets mark the frame incomplete (dvgrab reports "damaged frame").
profile = dif.DVCPROHD_1080I50
stream = build_stream(profile, 3, seed=11)
packets = packetize(stream, 4, 0xF0, drop={100, 101})
frames, stats = run("patched", packets)
assert [complete for _, complete in frames] == [0, 1], [complete for _, complete in frames]
assert stats["incomplete"] == "1", stats
assert frames[1][0] == stream[profile.frame_bytes:2 * profile.frame_bytes]

# A damaged block number never writes past the frame buffer: video block 134
# of sequence 11, channel 3 would end 400 bytes beyond it (caught by ASan with
# EQUIP1_HARNESS_ASAN=1, otherwise by the frames that follow staying intact).
block = bytes([0x97, 0xBB, 134]) + bytes(477)  # one 480-byte data block
bad = build_cip(0, 0xF0, 2) + block * 4
packets = packetize(stream, 4, 0xF0, empty_every=0)
frames, stats = run("patched", packets[:2] + [bad] + packets[2:])
assert [complete for _, complete in frames] == [0, 1], [complete for _, complete in frames]
assert frames[1][0] == stream[profile.frame_bytes:2 * profile.frame_bytes]
PY

echo "ok - patched libiec61883 reassembles DV25, DVCPRO50 and DVCPRO HD frames"
