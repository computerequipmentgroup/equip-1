"""Synthetic DIF frames and IEC 61883 packets for the DV/DVCPRO HD tests.

Builds byte-correct block IDs (SMPTE 314M/370M), header DSF/APT, subcode
timecode, VAUX VS/date packs and pseudo-random video payload. The essence is
not decodable video; tests that need ffmpeg to decode use ffmpeg-made clips.
"""

from __future__ import annotations

import random

from equip1d import dif

# VS pack PC3 (50/60 bit 5, STYPE bits 0-4) per profile, as cameras write it.
VS_PC3 = {
    dif.DV25_525.name: 0xC0,
    dif.DV25_625.name: 0xE0,
    dif.DVCPRO50_525.name: 0xC4,
    dif.DVCPRO50_625.name: 0xE4,
    dif.DVCPROHD_1080I60.name: 0xD4,
    dif.DVCPROHD_1080I50.name: 0xF4,
    dif.DVCPROHD_1035I60.name: 0xD5,
    dif.DVCPROHD_720P60.name: 0xD8,
    dif.DVCPROHD_720P50.name: 0xF8,
}


def id1(sequence: int, channel: int) -> int:
    fsc = channel & 1
    fsp = 1 - (channel >> 1)
    return (sequence << 4) | (fsc << 3) | (fsp << 2) | 0x03


def _bcd(value: int) -> int:
    return ((value // 10) << 4) | (value % 10)


def build_frame(
    profile: dif.DifProfile,
    *,
    seed: int = 0,
    apt: int | None = None,
    timecode: tuple[int, int, int, int] | None = (0, 0, 0, 0),
    recorded: tuple[int, int, int, int, int, int] | None = (2026, 12, 19, 10, 20, 30),
    channels: int | None = None,
    vs_pc3: int | None = None,
    arb: int = 0x0F,
    packs_channels: tuple[int, ...] = (0,),
) -> bytes:
    """One DIF frame of ``profile`` (all channels, as dvgrab writes it:
    channels in order, header ID1 per channel, see equip1d.dif).

    ``channels`` overrides the channel count (to build broken frames),
    ``vs_pc3`` the VS STYPE byte, ``arb`` the low nibble of every ID0 (0 mimics
    cameras that need the normalizer). Timecode/date packs go only into the
    channels in ``packs_channels``.
    """

    rng = random.Random(seed)
    nchan = profile.channels if channels is None else channels
    nseq = profile.sequences
    dsf = 0x80 if profile.fifty_hz else 0x00
    if apt is None:
        # What dvgrab writes: it forces APT 4 into DVCPRO HD header blocks
        # (byte 4 only; the camera and ffmpeg's encoder use 1) and leaves
        # DVCPRO50 at 1.
        apt = 4 if profile.hd else 1 if profile.channels > 1 else 0
    # AP1-AP3 (bytes 5-7) as the camera sends them; dvgrab leaves them alone.
    ap = 1 if profile.channels > 1 or profile.hd else apt
    pc3 = VS_PC3.get(profile.name, 0xC0) if vs_pc3 is None else vs_pc3
    out = bytearray()
    for channel in range(nchan):
        for sequence in range(nseq):
            ident = id1(sequence, channel)
            audio = 0
            video = 0
            for position in range(150):
                block = bytearray(rng.randbytes(80))
                if position == 0:
                    block[0:3] = bytes([0x10 | arb, ident, 0])
                    block[3] = dsf | 0x3F
                    block[4:8] = bytes([0xF8 | apt, 0x78 | ap, 0x78 | ap, 0x78 | ap])
                    block[8:] = b"\xff" * 72
                elif position in (1, 2):
                    block[0:3] = bytes([0x30 | arb, ident, position - 1])
                    block[3:] = b"\xff" * 77
                    if timecode is not None and channel in packs_channels and position == 1:
                        hour, minute, second, frame = timecode
                        # SSYB 0: ID (3 bytes), then pack 0x13 at byte 6.
                        block[6:11] = bytes([0x13, _bcd(frame), _bcd(second), _bcd(minute), _bcd(hour)])
                elif position in (3, 4, 5):
                    block[0:3] = bytes([0x50 | (arb & 0x07), ident, position - 3])
                    block[3:] = b"\xff" * 77
                    if position == 5:
                        # VS pack in pack 9, where ffmpeg reads it.
                        block[48:53] = bytes([dif.VS_PACK, 0xFF, 0xFF, pc3, 0xFF])
                    if recorded is not None and channel in packs_channels and position == 3:
                        year, month, day, hour, minute, second = recorded
                        block[3:8] = bytes([0x62, 0xFF, _bcd(day), _bcd(month), _bcd(year % 100)])
                        block[8:13] = bytes([0x63, 0xFF, _bcd(second), _bcd(minute), _bcd(hour)])
                elif (position - 6) % 16 == 0:
                    block[0:3] = bytes([0x70 | (arb & 0x07), ident, audio])
                    audio += 1
                else:
                    block[0:3] = bytes([0x90 | (arb & 0x07), ident, video])
                    video += 1
                out += block
    return bytes(out)


def build_stream(profile: dif.DifProfile, frames: int, seed: int = 0, **kwargs) -> bytes:
    return b"".join(build_frame(profile, seed=seed + index, **kwargs) for index in range(frames))


CIP_DATA_BLOCK_BYTES = 480
# CIP FN per data blocks per packet as real cameras send it: DVCPRO50 968-byte
# packets carry FN 1 and DVCPRO HD 1928-byte packets FN 2, both with DBS 0x78
# (rpster/dvgrab 1f89481 and 40a0cbd, Panasonic AG-HVX200). DV25 has FN 0.
CAMERA_FN = {1: 0, 2: 1, 4: 2}


def build_cip(dbc: int, fdf: int, fn: int = 0, sid: int = 0, syt: int = 0xFFFF) -> bytes:
    """Two-quadlet DV CIP header: DBS 120 quadlets, FMT 0 (IEC 61883-1/-2)."""

    return bytes(
        [sid & 0x3F, 0x78, (fn & 0x03) << 6, dbc & 0xFF, 0x80, fdf & 0xFF, (syt >> 8) & 0xFF, syt & 0xFF]
    )


def packetize(
    stream: bytes,
    blocks_per_packet: int,
    fdf: int,
    *,
    fn: int | None = None,
    empty_every: int = 15,
    drop: set[int] | None = None,
) -> list[bytes]:
    """Split a DIF stream into CIP packets of ``blocks_per_packet`` x 480 bytes.

    An 8-byte empty packet is inserted every ``empty_every`` data packets, as
    cameras do to match the 8000 Hz cycle rate. ``drop`` lists data packet
    indexes to leave out (to provoke incomplete frames). DBC advances by the
    number of data blocks, as IEC 61883-1 requires. ``fn`` defaults to what
    real cameras send (``CAMERA_FN``).
    """

    if fn is None:
        fn = CAMERA_FN[blocks_per_packet]
    size = blocks_per_packet * CIP_DATA_BLOCK_BYTES
    packets: list[bytes] = []
    dbc = 0
    for index, start in enumerate(range(0, len(stream), size)):
        if empty_every and index % empty_every == 0:
            packets.append(build_cip(dbc, fdf, fn))
        if not drop or index not in drop:
            packets.append(build_cip(dbc, fdf, fn) + stream[start : start + size])
        dbc = (dbc + blocks_per_packet) & 0xFF
    return packets
