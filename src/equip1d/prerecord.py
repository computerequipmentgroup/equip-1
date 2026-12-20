"""Pre-record ring buffer for the shared DV/HDV source.

While no recording is active the reader thread hands every chunk it already
holds to :class:`PrerollBuffer`. ``append`` is O(1): it keeps a reference to
the chunk (no copy, no per-byte work) and drops whole oldest chunks once the
byte limit is exceeded. The limit is ``measured byte rate x (seconds + margin)``,
clamped to a small fraction of RAM.

When recording starts, ``take`` swaps the buffered chunks out in O(1) and the
resulting :class:`PrerollFlush` is queued ahead of the live chunks. The
recording writer thread then trims it by age and moves its start to a clean
point (a DV/DIF frame header, or an HDV MPEG-TS packet that opens a GOP with
PAT/PMT re-emitted first) before writing. All scanning happens there, never on
the reader thread.

See ``src/docs/prerecord.md``.
"""

from __future__ import annotations

import os
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterable

PRERECORD_MARGIN_SECONDS = 1.0
# The HDV cut point moves forward to the next GOP start (GOPs are about 0.5 s
# in HDV: 15 frames at 1080i, 6 or 12 at 720p). Looking half a GOP earlier
# centres the pre-roll on N seconds (N +/- 0.25 s) instead of always short.
TS_CUTOFF_SLACK_SECONDS = 0.25
# Never more than this fraction of MemTotal, nor this fraction of MemAvailable.
PRERECORD_RAM_TOTAL_FRACTION = 0.06
PRERECORD_RAM_AVAILABLE_FRACTION = 0.25
# Used when /proc/meminfo cannot be read (e.g. development on macOS): the
# budget of the smallest ROCK 2F (1 GB) board.
PRERECORD_RAM_FALLBACK_BYTES = 56 * 1024 * 1024
# A rate window longer than this spans a stream stall and is not a rate sample.
RATE_WINDOW_SECONDS = 1.0
RATE_WINDOW_MAX_SECONDS = 3.0

TS_PACKET = 188
TS_SYNC = 0x47

FORMAT_DV = "dv"
FORMAT_HDV = "hdv"


# ---- memory ---------------------------------------------------------------


@dataclass(frozen=True)
class MemoryBudget:
    cap_bytes: int
    total_bytes: int | None
    available_bytes: int | None


def read_meminfo(path: str | os.PathLike[str] | None = None) -> tuple[int | None, int | None]:
    """Return (MemTotal, MemAvailable) in bytes, or None for unreadable values."""

    path = path or os.environ.get("EQUIP1_MEMINFO_PATH", "/proc/meminfo")
    total = available = None
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                fields = rest.split()
                if not fields:
                    continue
                try:
                    value = int(fields[0]) * (1024 if len(fields) > 1 and fields[1].lower() == "kb" else 1)
                except ValueError:
                    continue
                if key == "MemTotal":
                    total = value
                elif key == "MemAvailable":
                    available = value
    except OSError:
        return None, None
    return total, available


def memory_budget(path: str | os.PathLike[str] | None = None) -> MemoryBudget:
    total, available = read_meminfo(path)
    limits = []
    if total:
        limits.append(int(total * PRERECORD_RAM_TOTAL_FRACTION))
    if available:
        limits.append(int(available * PRERECORD_RAM_AVAILABLE_FRACTION))
    cap = min(limits) if limits else PRERECORD_RAM_FALLBACK_BYTES
    return MemoryBudget(cap_bytes=max(0, cap), total_bytes=total, available_bytes=available)


# ---- ring buffer (reader thread) --------------------------------------------


@dataclass
class PrerollFlush:
    """Pre-roll handed from the buffer to the recording writer thread."""

    chunks: deque
    stream_format: str
    seconds: float
    requested_at: float
    byte_rate: float | None
    written_bytes: int = 0
    written_seconds: float = 0.0

    def cutoff(self) -> float:
        slack = TS_CUTOFF_SLACK_SECONDS if self.stream_format == FORMAT_HDV else 0.0
        return self.requested_at - self.seconds - slack

    def aligned(self) -> list[bytes | bytearray | memoryview]:
        """Age-trim and align; returns the pieces to write, in order."""

        chunks = self.chunks
        cutoff = self.cutoff()
        # A chunk's timestamp is when its last byte arrived. Drop chunks that
        # ended before the cutoff; this also discards stale footage left over
        # from before a stream stall (tape stopped, cable glitch).
        while chunks and chunks[0][0] <= cutoff:
            chunks.popleft()
        pieces = [chunk for _, chunk in chunks]
        chunks.clear()
        if self.stream_format == FORMAT_HDV:
            out = align_ts(pieces)
        else:
            out = align_dv(pieces)
        self.written_bytes = sum(len(piece) for piece in out)
        if self.byte_rate:
            self.written_seconds = self.written_bytes / self.byte_rate
        return out


class PrerollBuffer:
    """Byte-bounded FIFO of recent stream chunks.

    ``append``/``take``/``clear`` must be serialised by the caller (DvSource
    holds one lock around them); ``status`` may be read from any thread.
    """

    def __init__(
        self,
        seconds: float,
        *,
        ram_cap_bytes: int,
        read_size: int = 128 * 1024,
        margin_seconds: float = PRERECORD_MARGIN_SECONDS,
    ):
        self.seconds = float(seconds)
        self.ram_cap_bytes = int(ram_cap_bytes)
        self.read_size = int(read_size)
        self.margin_seconds = float(margin_seconds)
        self._chunks: deque[tuple[float, bytes]] = deque()
        self._bytes = 0
        self._format: str | None = None
        self.byte_rate: float | None = None
        self._win_start: float | None = None
        self._win_bytes = 0
        self.limit_bytes = self.ram_cap_bytes
        self.clamped = False
        self.effective_seconds = self.seconds

    # Called on the reader thread for every chunk while not recording.
    def append(self, chunk: bytes, stream_format: str, now: float | None = None) -> None:
        if now is None:
            now = time.monotonic()
        if stream_format != self._format:
            # A new or changed stream format: never mix units of two formats.
            self.clear()
            self._format = stream_format
        size = len(chunk)
        self._chunks.append((now, chunk))
        self._bytes += size
        if self._win_start is None:
            self._win_start = now
        else:
            self._win_bytes += size
            elapsed = now - self._win_start
            if elapsed >= RATE_WINDOW_SECONDS:
                if elapsed <= RATE_WINDOW_MAX_SECONDS:
                    self.byte_rate = self._win_bytes / elapsed
                    self._update_limit()
                self._win_start = now
                self._win_bytes = 0
        limit = self.limit_bytes
        chunks = self._chunks
        while self._bytes > limit and len(chunks) > 1:
            self._bytes -= len(chunks.popleft()[1])

    def _update_limit(self) -> None:
        rate = self.byte_rate
        if not rate:
            return
        wanted = int(rate * (self.seconds + self.margin_seconds)) + self.read_size
        if wanted > self.ram_cap_bytes:
            self.limit_bytes = self.ram_cap_bytes
            self.clamped = True
            self.effective_seconds = max(
                0.0, (self.ram_cap_bytes - self.read_size) / rate - self.margin_seconds
            )
        else:
            self.limit_bytes = wanted
            self.clamped = False
            self.effective_seconds = self.seconds

    def reconfigure(self, seconds: float, ram_cap_bytes: int) -> None:
        self.seconds = float(seconds)
        self.ram_cap_bytes = int(ram_cap_bytes)
        if self.byte_rate:
            self._update_limit()
        else:
            self.limit_bytes = self.ram_cap_bytes
        while self._bytes > self.limit_bytes and len(self._chunks) > 1:
            self._bytes -= len(self._chunks.popleft()[1])

    def take(self, requested_at: float | None = None) -> PrerollFlush | None:
        """Swap out everything buffered so far (O(1)) for the writer thread."""

        if not self._chunks:
            return None
        chunks = self._chunks
        self._chunks = deque()
        self._bytes = 0
        return PrerollFlush(
            chunks=chunks,
            stream_format=self._format or FORMAT_DV,
            seconds=self.effective_seconds,
            requested_at=time.monotonic() if requested_at is None else requested_at,
            byte_rate=self.byte_rate,
        )

    def clear(self) -> None:
        self._chunks = deque()
        self._bytes = 0
        self._format = None
        # The byte rate of a new stream is measured again from scratch.
        self.byte_rate = None
        self._win_start = None
        self._win_bytes = 0
        self.limit_bytes = self.ram_cap_bytes

    @property
    def buffered_bytes(self) -> int:
        return self._bytes

    def status(self) -> dict[str, Any]:
        rate = self.byte_rate
        buffered = self._bytes
        return {
            "byte_rate": int(rate) if rate else None,
            "limit_bytes": int(self.limit_bytes),
            "buffered_bytes": int(buffered),
            "buffered_seconds": round(min(buffered / rate, self.seconds + self.margin_seconds), 1) if rate else 0.0,
            "effective_seconds": round(self.effective_seconds, 1),
            "clamped": bool(self.clamped),
            "stream_format": self._format,
        }


# ---- alignment (writer thread) ----------------------------------------------


def _windowed(pieces: list, finder, initial: int) -> list:
    """Join leading pieces into a growing window until ``finder`` succeeds.

    ``finder(window)`` returns ``(offset, prefix_bytes)`` or None. The window
    doubles each round so the total join/scan cost stays linear.
    """

    window = bytearray()
    used = 0
    target = initial
    while used < len(pieces):
        while used < len(pieces) and len(window) < target:
            window += pieces[used]
            used += 1
        found = finder(window)
        if found is not None:
            offset, prefix = found
            out: list = []
            if prefix:
                out.append(prefix)
            if offset < len(window):
                out.append(memoryview(window)[offset:])
            out.extend(pieces[used:])
            return out
        target *= 2
    return []


# DIF block ID of a frame's first block: SCT=0 (header), Dseq=0, FSC=0,
# FSP/reserved=1, DBN=0. The low nibble of byte 0 (Arb) and the low two bits of
# byte 1 vary between cameras, so only the structural bits are matched.
_DIF_FRAME_HEADER = re.compile(rb"[\x00-\x1f][\x04-\x07]\x00", re.S)
_DIF_VERIFY_BYTES = 243


def _is_dif_frame_start(data, pos: int) -> bool:
    # Header block is followed by two subcode blocks (SCT=1, DBN 0 and 1) and
    # then the first VAUX block (SCT=2, DBN 0), all in DIF sequence 0.
    return (
        data[pos + 80] >> 5 == 1 and data[pos + 81] >> 4 == 0 and data[pos + 82] == 0
        and data[pos + 160] >> 5 == 1 and data[pos + 161] >> 4 == 0 and data[pos + 162] == 1
        and data[pos + 240] >> 5 == 2 and data[pos + 241] >> 4 == 0 and data[pos + 242] == 0
    )


def find_dv_frame_start(data, start: int = 0) -> int | None:
    """Offset of the first DV/DIF frame start (header block, sequence 0).

    Keyed on the DIF block IDs rather than a fixed 120000/144000 frame size,
    so 525/60, 625/50 and the larger DVCPRO HD frames all align.
    """

    limit = len(data) - _DIF_VERIFY_BYTES
    for match in _DIF_FRAME_HEADER.finditer(data, start):
        pos = match.start()
        if pos > limit:
            return None
        if _is_dif_frame_start(data, pos):
            return pos
    return None


def align_dv(pieces: list) -> list:
    def finder(window):
        pos = find_dv_frame_start(window)
        return None if pos is None else (pos, b"")

    return _windowed(pieces, finder, initial=512 * 1024)


def _ts_sync(data, start: int = 0) -> int | None:
    limit = len(data) - 3 * TS_PACKET
    pos = start
    while pos <= limit:
        pos = data.find(b"\x47", pos)
        if pos < 0 or pos > limit:
            return None
        if data[pos + TS_PACKET] == TS_SYNC and data[pos + 2 * TS_PACKET] == TS_SYNC:
            return pos
        pos += 1
    return None


def _ts_payload_offset(packet) -> int | None:
    control = (packet[3] >> 4) & 0x3
    if control in (0, 2):  # reserved / adaptation field only
        return None
    if control == 3:
        offset = 5 + packet[4]
        return offset if offset < TS_PACKET else None
    return 4


def _ts_psi_section(packet, offset: int):
    # PUSI packets carry a pointer_field before the section.
    pointer = packet[offset]
    start = offset + 1 + pointer
    return start if start + 8 <= TS_PACKET else None


def _pat_pmt_pid(packet, offset: int) -> int | None:
    start = _ts_psi_section(packet, offset)
    if start is None or packet[start] != 0x00:
        return None
    section_length = ((packet[start + 1] & 0x0F) << 8) | packet[start + 2]
    end = min(start + 3 + section_length - 4, TS_PACKET)
    pos = start + 8
    while pos + 4 <= end:
        program = (packet[pos] << 8) | packet[pos + 1]
        pid = ((packet[pos + 2] & 0x1F) << 8) | packet[pos + 3]
        if program != 0:
            return pid
        pos += 4
    return None


def _pmt_video_pid(packet, offset: int) -> int | None:
    start = _ts_psi_section(packet, offset)
    if start is None or packet[start] != 0x02:
        return None
    section_length = ((packet[start + 1] & 0x0F) << 8) | packet[start + 2]
    end = min(start + 3 + section_length - 4, TS_PACKET)
    if start + 12 > TS_PACKET:
        return None
    program_info_length = ((packet[start + 10] & 0x0F) << 8) | packet[start + 11]
    pos = start + 12 + program_info_length
    while pos + 5 <= end:
        stream_type = packet[pos]
        pid = ((packet[pos + 1] & 0x1F) << 8) | packet[pos + 2]
        es_info_length = ((packet[pos + 3] & 0x0F) << 8) | packet[pos + 4]
        if stream_type in (0x01, 0x02):  # MPEG-1/MPEG-2 video
            return pid
        pos += 5 + es_info_length
    return None


def find_ts_decodable_start(data) -> tuple[int, bytes] | None:
    """Find a clean HDV start: (packet offset, PAT+PMT packets to emit first).

    The start packet is a payload-unit start on the video PID whose PES carries
    an MPEG-2 sequence header (a GOP start). The most recent PAT/PMT before it
    are re-emitted first so demuxers find the program map immediately. If the
    GOP is open, its broken_link flag is set so decoders and editors drop the
    leading B-frames that reference the (cut-off) previous GOP.
    """

    pos = _ts_sync(data)
    if pos is None:
        return None
    pat = pmt = None
    pmt_pid = video_pid = None
    limit = len(data) - TS_PACKET
    while pos <= limit:
        if data[pos] != TS_SYNC:
            pos = _ts_sync(data, pos + 1)
            if pos is None:
                return None
            continue
        packet = memoryview(data)[pos : pos + TS_PACKET]
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        pusi = bool(packet[1] & 0x40)
        offset = _ts_payload_offset(packet) if pusi else None
        if offset is not None:
            if pid == 0:
                found = _pat_pmt_pid(packet, offset)
                if found is not None:
                    pat = bytes(packet)
                    pmt_pid = found
            elif pmt_pid is not None and pid == pmt_pid:
                found = _pmt_video_pid(packet, offset)
                if found is not None:
                    pmt = bytes(packet)
                    video_pid = found
            elif (video_pid is None or pid == video_pid) and _starts_gop(packet, offset):
                if pat is None or pmt is None:
                    later = _first_psi_after(data, pos)
                    pat = pat or later[0]
                    pmt = pmt or later[1]
                _mark_broken_link(data, pos, offset)
                return pos, (pat or b"") + (pmt or b"")
        pos += TS_PACKET
    return None


def _starts_gop(packet, offset: int) -> bool:
    payload = bytes(packet[offset:])
    if not payload.startswith(b"\x00\x00\x01") or len(payload) < 9:
        return False
    if not 0xE0 <= payload[3] <= 0xEF:  # video PES stream_id
        return False
    return b"\x00\x00\x01\xb3" in payload


def _mark_broken_link(data, pos: int, offset: int) -> None:
    if not isinstance(data, bytearray):
        return
    packet_end = pos + TS_PACKET
    gop = data.find(b"\x00\x00\x01\xb8", pos + offset, packet_end)
    if gop < 0 or gop + 8 > packet_end:
        return
    flags = gop + 7
    if not data[flags] & 0x40:  # open GOP: set broken_link
        data[flags] |= 0x20


def _first_psi_after(data, pos: int) -> tuple[bytes | None, bytes | None]:
    pat = pmt = None
    pmt_pid = None
    limit = len(data) - TS_PACKET
    while pos <= limit and (pat is None or pmt is None):
        if data[pos] != TS_SYNC:
            pos += 1
            continue
        packet = memoryview(data)[pos : pos + TS_PACKET]
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        offset = _ts_payload_offset(packet) if packet[1] & 0x40 else None
        if offset is not None:
            if pid == 0 and pat is None:
                pmt_pid = _pat_pmt_pid(packet, offset)
                if pmt_pid is not None:
                    pat = bytes(packet)
            elif pmt_pid is not None and pid == pmt_pid and pmt is None:
                pmt = bytes(packet)
        pos += TS_PACKET
    return pat, pmt


def align_ts(pieces: list) -> list:
    return _windowed(pieces, find_ts_decodable_start, initial=2 * 1024 * 1024)


def total_bytes(pieces: Iterable) -> int:
    return sum(len(piece) for piece in pieces)
