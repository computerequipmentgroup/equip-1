"""DIF stream helpers for DV25, DVCPRO50 and DVCPRO HD.

Everything here is pure byte parsing (no I/O, no FireWire access) so the
classifier, normalizer and CIP parsing can be tested with synthetic frames.

Layout notes (SMPTE 314M / 370M, IEC 61834, IEC 61883-2, SMPTE 396M):

* A DIF block is 80 bytes; 150 blocks make one DIF sequence (12000 bytes).
* A DIF channel is 10 sequences at 60 Hz or 12 at 50 Hz. DV25 frames are one
  channel, DVCPRO50 frames two and DVCPRO HD frames four, sent one channel
  after another. One DVCPRO HD DIF frame holds one 1080i frame or two 720p
  frames (channels 0-1 are the first, 2-3 the second).
* Block ID byte 0 is ``SCT<<5 | Res<<4 | Arb``; byte 1 is
  ``Dseq<<4 | FSC<<3 | FSP<<2 | 0b11``; byte 2 is the block number.
  The channel number is ``FSC | (not FSP) << 1``.
* The VS pack (0x60) in the third VAUX block of the first sequence carries
  the video STYPE that ffmpeg also uses to pick the DV profile.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DIF_BLOCK_BYTES = 80
DIF_SEQUENCE_BYTES = 150 * DIF_BLOCK_BYTES
CIP_HEADER_BYTES = 8
CIP_DATA_BLOCK_BYTES = 480

# Section types in the top three bits of ID0.
SCT_HEADER = 0
SCT_SUBCODE = 1
SCT_VAUX = 2
SCT_AUDIO = 3
SCT_VIDEO = 4

VS_PACK = 0x60
# ffmpeg's av_dv_frame_profile() reads the VS pack at this fixed offset
# (VAUX block 2, pack 9) and takes STYPE from its PC3 byte.
VS_PACK_OFFSET = 80 * 5 + 48
# Header, two subcode and three VAUX blocks: everything read_vs_stype() may scan.
VAUX_END = 6 * DIF_BLOCK_BYTES

STYPE_DV25 = 0x00
STYPE_DVCPRO50 = 0x04
STYPE_HD_1080 = 0x14
STYPE_HD_1035 = 0x15
STYPE_HD_720 = 0x18
HD_STYPES = frozenset({STYPE_HD_1080, STYPE_HD_1035, STYPE_HD_720})

# CIP FDF STYPE values (IEC 61883-2, SMPTE 396M Annex D).
CIP_STYPE_NAMES = {
    0x00: "SD (DV25)",
    0x01: "SDL",
    0x02: "HD-DVCR",
    0x1C: "DVCPRO HD (100 Mb/s)",
    0x1D: "DVCPRO50 (50 Mb/s)",
    0x1E: "DVCPRO25",
}

# AV/C OUTPUT SIGNAL MODE values that dvgrab treats as HDV (MPEG-2 TS).
AVC_HDV_SIGNAL_MODES = frozenset({0x10, 0x90, 0x1A, 0x9A})


@dataclass(frozen=True)
class DifProfile:
    name: str
    label: str
    stype: int
    fifty_hz: bool
    channels: int
    width: int
    height: int
    # MOV sample description tag. ffmpeg picks dvh6/dvhp for 50 Hz HD as well
    # unless the tag is forced, so HD profiles carry it explicitly.
    mov_tag: str | None = None
    progressive: bool = False
    # Video frames carried by one DIF frame: 2 for 720p, else 1.
    frames_per_dif_frame: int = 1
    # False when ffmpeg has no matching profile (1035i), so it can neither
    # mux nor decode the stream; such captures stay raw.
    ffmpeg_supported: bool = True

    @property
    def hd(self) -> bool:
        return self.stype in HD_STYPES

    @property
    def sequences(self) -> int:
        return 12 if self.fifty_hz else 10

    @property
    def channel_bytes(self) -> int:
        return self.sequences * DIF_SEQUENCE_BYTES

    @property
    def frame_bytes(self) -> int:
        """One DIF frame as dvgrab writes it (all channels)."""
        return self.channels * self.channel_bytes

    @property
    def unit_bytes(self) -> int:
        """One frame as ffmpeg's dv demuxer reads it (half a DIF frame at 720p)."""
        return self.frame_bytes // self.frames_per_dif_frame

    @property
    def frame_rate(self) -> float:
        base = 25.0 if self.fifty_hz else 30000.0 / 1001.0
        return base * self.frames_per_dif_frame

    @property
    def bytes_per_second(self) -> float:
        base = 25.0 if self.fifty_hz else 30000.0 / 1001.0
        return self.frame_bytes * base


DV25_525 = DifProfile("dv25-525", "DV 525/60", STYPE_DV25, False, 1, 720, 480)
DV25_625 = DifProfile("dv25-625", "DV 625/50", STYPE_DV25, True, 1, 720, 576)
DVCPRO50_525 = DifProfile("dvcpro50-525", "DVCPRO50 525/60", STYPE_DVCPRO50, False, 2, 720, 480)
DVCPRO50_625 = DifProfile("dvcpro50-625", "DVCPRO50 625/50", STYPE_DVCPRO50, True, 2, 720, 576)
DVCPROHD_1080I60 = DifProfile(
    "dvcprohd-1080i60", "DVCPRO HD 1080i60", STYPE_HD_1080, False, 4, 1280, 1080, mov_tag="dvh6"
)
DVCPROHD_1080I50 = DifProfile(
    "dvcprohd-1080i50", "DVCPRO HD 1080i50", STYPE_HD_1080, True, 4, 1440, 1080, mov_tag="dvh5"
)
DVCPROHD_1035I60 = DifProfile(
    "dvcprohd-1035i60", "DVCPRO HD 1035i60", STYPE_HD_1035, False, 4, 1280, 1035, ffmpeg_supported=False
)
DVCPROHD_720P60 = DifProfile(
    "dvcprohd-720p60",
    "DVCPRO HD 720p60",
    STYPE_HD_720,
    False,
    4,
    960,
    720,
    mov_tag="dvhp",
    progressive=True,
    frames_per_dif_frame=2,
)
DVCPROHD_720P50 = DifProfile(
    "dvcprohd-720p50",
    "DVCPRO HD 720p50",
    STYPE_HD_720,
    True,
    4,
    960,
    720,
    mov_tag="dvhq",
    progressive=True,
    frames_per_dif_frame=2,
)

PROFILES = (
    DV25_525,
    DV25_625,
    DVCPRO50_525,
    DVCPRO50_625,
    DVCPROHD_1080I60,
    DVCPROHD_1080I50,
    DVCPROHD_1035I60,
    DVCPROHD_720P60,
    DVCPROHD_720P50,
)
_PROFILE_BY_KEY = {(profile.stype, profile.fifty_hz): profile for profile in PROFILES}
MAX_FRAME_BYTES = max(profile.frame_bytes for profile in PROFILES)
MAX_UNIT_BYTES = max(profile.unit_bytes for profile in PROFILES)


def profile_for(stype: int | None, fifty_hz: bool) -> DifProfile:
    """Map a VS STYPE + DSF to a profile.

    Unknown or missing STYPE values fall back to single-channel DV25, which is
    what the capture chain assumed for every DIF stream before DVCPRO support.
    """

    profile = _PROFILE_BY_KEY.get((stype if stype is not None else STYPE_DV25, bool(fifty_hz)))
    if profile is not None:
        return profile
    return DV25_625 if fifty_hz else DV25_525


def dif_channel(id1: int) -> int:
    fsc = (id1 >> 3) & 1
    fsp = (id1 >> 2) & 1
    return fsc | ((fsp ^ 1) << 1)


def read_vs_stype(buf, offset: int = 0) -> int | None:
    """Return the VS pack STYPE of the DIF frame (or 720p half) at ``offset``."""

    pack = offset + VS_PACK_OFFSET
    if pack + 4 > len(buf):
        return None
    if buf[pack] == VS_PACK:
        return buf[pack + 3] & 0x1F
    if offset + VAUX_END > len(buf):
        return None  # the scan below reads up to the end of VAUX block 2
    # Not where ffmpeg looks; scan the first sequence's three VAUX blocks.
    for block in range(3):
        base = offset + (3 + block) * DIF_BLOCK_BYTES + 3
        for packet in range(15):
            at = base + packet * 5
            if buf[at] == VS_PACK:
                return buf[at + 3] & 0x1F
    return None


def profile_at(buf, offset: int = 0) -> DifProfile | None:
    """Profile of the DIF frame starting at ``offset`` from its VS STYPE alone.

    None while the VAUX blocks are not all in ``buf``. A multi-channel result
    is only a claim; next_channel_present() confirms it.
    """

    if offset + VAUX_END > len(buf):
        return None
    return profile_for(read_vs_stype(buf, offset), bool(buf[offset + 3] & 0x80))


def next_channel_present(buf, offset: int, profile: DifProfile) -> bool | None:
    """True if the header of the next DIF channel sits where ``profile`` puts it.

    ``offset`` is the header block of a channel (0, or 2 for the second 720p
    half); the next one must be sequence 0 of channel + 1. None while ``buf``
    is too short to tell.
    """

    at = offset + profile.channel_bytes
    if at + 3 > len(buf):
        return None
    return is_next_channel_header(buf[offset + 1], buf[at : at + 3])


def is_next_channel_header(id1: int, header) -> bool:
    """True if the 3 ID bytes in ``header`` start sequence 0 of the channel
    after the one whose header block has ID1 ``id1``."""

    return (
        len(header) >= 3
        and header[0] >> 5 == SCT_HEADER
        and header[1] >> 4 == 0
        and dif_channel(header[1]) == dif_channel(id1) + 1
        and header[2] == 0
    )


def unit_bytes_at(buf, offset: int = 0) -> int:
    """Bytes of the ffmpeg-sized frame unit at ``offset``.

    Falls back to the DV25 size from the DSF bit while the head is too short
    to read the VS pack, and when a multi-channel STYPE is not backed by the
    next channel's header (a damaged STYPE byte in DV25). Never raises.
    """

    profile = profile_at(buf, offset)
    if profile is not None and (profile.channels == 1 or next_channel_present(buf, offset, profile) is not False):
        # Undecided (None) is fine: the next channel lies inside the unit, so
        # the claim is checked again before a whole unit is used.
        return profile.unit_bytes
    if len(buf) > offset + 3 and buf[offset + 3] & 0x80:
        return DV25_625.frame_bytes
    return DV25_525.frame_bytes


def _block_ok(buf, at: int, section: int, number: int, id1: int) -> bool:
    return (buf[at] >> 5) == section and buf[at + 1] == id1 and buf[at + 2] == number


def is_dif_frame_start(buf, offset: int) -> bool:
    """True if ``offset`` is the header block of sequence 0, channel 0.

    Like Apple's GetDVModeFromFrameData, the header must be followed by the
    fixed block order of a DIF sequence (2 subcode, 3 VAUX, 1 audio block), all
    carrying the same sequence/channel ID byte. Six independent 3-byte checks
    make a false match on compressed video or MPEG-TS bytes negligible.
    """

    if offset < 0 or offset + 7 * DIF_BLOCK_BYTES > len(buf):
        return False
    id1 = buf[offset + 1]
    if buf[offset] >> 5 != SCT_HEADER or (id1 & 0xFC) != 0x04 or buf[offset + 2] != 0:
        return False
    if (buf[offset + 3] & 0x7F) != 0x3F:
        return False
    return (
        _block_ok(buf, offset + 80, SCT_SUBCODE, 0, id1)
        and _block_ok(buf, offset + 160, SCT_SUBCODE, 1, id1)
        and _block_ok(buf, offset + 240, SCT_VAUX, 0, id1)
        and _block_ok(buf, offset + 320, SCT_VAUX, 1, id1)
        and _block_ok(buf, offset + 400, SCT_VAUX, 2, id1)
        and _block_ok(buf, offset + 480, SCT_AUDIO, 0, id1)
    )


# Header ID0 (SCT 0), ID1 of sequence 0 / channel 0, ID2 0. A lookahead so
# overlapping candidates are all tried.
_FRAME_START_CANDIDATE = re.compile(rb"(?=[\x00-\x1f][\x04-\x07]\x00)", re.DOTALL)


def find_dif_frame_start(buf, start: int = 0) -> int:
    """Offset of the first DIF frame start at or after ``start``, or -1."""

    for match in _FRAME_START_CANDIDATE.finditer(buf, start):
        offset = match.start()
        if is_dif_frame_start(buf, offset):
            return offset
    return -1


def classify_dif(buf) -> tuple[DifProfile | None, int]:
    """Classify a DIF stream from its first frame start(s).

    Returns ``(profile, offset of that frame)``, or ``(None, -1)`` while
    undecided (no frame start yet, or not enough bytes to confirm it).
    Multi-channel profiles are confirmed only when the header of the next
    channel sits where the profile says, so a corrupted STYPE byte in DV25 can
    never turn the stream into DVCPRO HD.
    """

    offset = find_dif_frame_start(buf)
    while offset >= 0:
        profile = profile_at(buf, offset)
        if profile is None:
            break
        if profile.channels == 1:
            return profile, offset
        present = next_channel_present(buf, offset, profile)
        if present is None:
            break
        if present:
            return profile, offset
        # STYPE says multi-channel but channel 1 is missing (a damaged first
        # frame, or a stray STYPE byte): try the next frame start.
        offset = find_dif_frame_start(buf, offset + 1)
    return None, -1


# ---- DIF ID0 normalizer --------------------------------------------------

def _build_id0_table() -> bytes:
    table = bytearray(range(256))
    for value in range(256):
        section = value & 0xF0
        if section in (0x10, 0x30):
            table[value] = section | 0x0F
        elif section in (0x50, 0x70, 0x90):
            table[value] = section | 0x07
    return bytes(table)


# Sets the arbitrary low nibble of ID0 to what libavformat expects for the
# header/subcode (0xF) and VAUX/audio/video (0x7) sections. ID1, which holds
# the sequence and channel numbers, is never touched.
ID0_NORMALIZE_TABLE = _build_id0_table()
_ID0_CHANGE_MASK = bytes(1 if ID0_NORMALIZE_TABLE[value] != value else 0 for value in range(256))


def normalize_dif_ids(chunk: bytes, first_block: int) -> tuple[bytes, int]:
    """Normalize ID0 at ``first_block``, ``first_block + 80``, ...

    Returns the (possibly new) chunk and the number of bytes changed; an
    unchanged chunk is returned as-is without a copy. Slice translation runs
    at C speed, about a millisecond per second of DVCPRO HD.
    """

    ids = chunk[first_block::DIF_BLOCK_BYTES]
    changed = ids.translate(_ID0_CHANGE_MASK).count(1)
    if not changed:
        return chunk, 0
    data = bytearray(chunk)
    data[first_block::DIF_BLOCK_BYTES] = ids.translate(ID0_NORMALIZE_TABLE)
    return bytes(data), changed


# ---- IEC 61883 CIP -------------------------------------------------------

@dataclass(frozen=True)
class CipHeader:
    sid: int
    dbs: int
    fn: int
    qpc: int
    sph: int
    dbc: int
    fmt: int
    fdf: int
    syt: int
    data_blocks: int

    @property
    def fifty_hz(self) -> bool:
        return bool(self.fdf & 0x80)

    @property
    def stype(self) -> int:
        return (self.fdf >> 2) & 0x1F

    @property
    def tr(self) -> int:
        return self.fdf & 0x03

    @property
    def empty(self) -> bool:
        return self.data_blocks == 0

    @property
    def dif_channels(self) -> int:
        """DIF channels implied by the packet size: 1, 2 or 4 blocks per cycle."""
        return max(1, self.data_blocks)


def parse_cip(packet) -> CipHeader | None:
    """Parse the two-quadlet CIP header of an isochronous DV packet payload."""

    if len(packet) < CIP_HEADER_BYTES:
        return None
    dbs = packet[1]
    block_bytes = dbs * 4
    payload = len(packet) - CIP_HEADER_BYTES
    data_blocks = payload // block_bytes if block_bytes else 0
    return CipHeader(
        sid=packet[0] & 0x3F,
        dbs=dbs,
        fn=packet[2] >> 6,
        qpc=(packet[2] >> 3) & 0x07,
        sph=(packet[2] >> 2) & 0x01,
        dbc=packet[3],
        fmt=packet[4] & 0x3F,
        fdf=packet[5],
        syt=(packet[6] << 8) | packet[7],
        data_blocks=data_blocks,
    )


def build_cip(dbc: int, fdf: int, fn: int = 0, sid: int = 0, syt: int = 0xFFFF) -> bytes:
    """Build a DV CIP header (DBS 120 quadlets, FMT 0) for tests/tools."""

    return bytes(
        [sid & 0x3F, 0x78, (fn & 0x03) << 6, dbc & 0xFF, 0x80, fdf & 0xFF, (syt >> 8) & 0xFF, syt & 0xFF]
    )


# ---- dvgrab diagnostics --------------------------------------------------

_SIGNAL_MODE_LINE = re.compile(r"AV/C output signal mode 0x([0-9a-fA-F]{2})")


def parse_dvgrab_signal_mode(line: str) -> int | None:
    """Parse the mode line the patched dvgrab prints at startup."""

    match = _SIGNAL_MODE_LINE.search(line)
    if match is None:
        return None
    return int(match.group(1), 16)


def describe_signal_mode(mode: int) -> str:
    if mode in AVC_HDV_SIGNAL_MODES:
        return "HDV (MPEG-2 TS)"
    if mode == 0xFF:
        return "no answer"
    rate = "50 Hz" if mode & 0x80 else "60 Hz"
    name = CIP_STYPE_NAMES.get((mode >> 2) & 0x1F, f"unknown STYPE 0x{(mode >> 2) & 0x1F:02x}")
    return f"{name} {rate}"
