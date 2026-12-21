from __future__ import annotations

import asyncio
import fcntl
import os
import queue
import signal
import subprocess
import threading
import time

from . import dif
from .dvmetadata import DvRecordingDateScanner, DvTimecodeScanner
from .logging import debug_enabled, log, should_log
from .prerecord import PrerollBuffer, PrerollFlush, memory_budget


StreamFormat = str
STREAM_FORMAT_DV: StreamFormat = "dv"
STREAM_FORMAT_HDV: StreamFormat = "hdv"
# DVCPRO HD (SMPTE 370M, 100 Mb/s DIF). DV25 and DVCPRO50 stay "dv": they
# share the DV container/tag handling, only the frame size differs.
STREAM_FORMAT_DVCPROHD: StreamFormat = "dvcprohd"
STREAM_FORMAT_UNKNOWN: StreamFormat = "unknown"
DIF_STREAM_FORMATS = frozenset({STREAM_FORMAT_DV, STREAM_FORMAT_DVCPROHD})

# Without a DIF frame start or a TS packet run in this many bytes, fall back
# to DV as before. Two of the largest DIF frames plus a sequence: a DVCPRO HD
# stream that starts mid-frame always shows a frame start well before this.
FORMAT_PROBE_FALLBACK_BYTES = 2 * dif.MAX_FRAME_BYTES + dif.DIF_SEQUENCE_BYTES
# MPEG-TS sync bytes checked per candidate run (fewer if the probe is short).
TS_SYNC_PACKETS_MIN = 3
TS_SYNC_PACKETS_MAX = 16
# DVCPRO HD moves ~14.4 MB/s; give dvgrab about 0.3 s of pipe slack.
HD_PIPE_BYTES = 4 * 1024 * 1024

# MPEG-2 sequence header (ISO/IEC 13818-2 6.2.2.1), used once per HDV stream
# to tell 50 Hz from 60 Hz. HDV1 is 1280x720, HDV2 1440x1080 (some encoders
# code 1088 lines); frame_rate_code 3 = 25 and 6 = 50 frames/s.
MPEG2_SEQUENCE_HEADER = b"\x00\x00\x01\xb3"
HDV_FRAME_SIZES = frozenset({(1280, 720), (1440, 1080), (1440, 1088)})
MPEG2_FRAME_RATE_CODES_50HZ = (3, 6)
# A sequence header starts every GOP (about 0.5 s); ~2.5 s of 25 Mbit/s HDV.
HDV_RATE_PROBE_BYTES = 8 * 1024 * 1024


def mpeg2_frame_rate_code(data: bytes) -> int | None:
    """frame_rate_code of the first HDV-sized MPEG-2 sequence header in ``data``.

    Works on raw transport stream bytes: the header normally sits whole in the
    first TS packet of a GOP. A header split across packets is skipped and the
    next GOP's is used.
    """

    start = data.find(MPEG2_SEQUENCE_HEADER)
    while 0 <= start <= len(data) - 8:
        width = (data[start + 4] << 4) | (data[start + 5] >> 4)
        height = ((data[start + 5] & 0x0F) << 8) | data[start + 6]
        code = data[start + 7] & 0x0F
        if (width, height) in HDV_FRAME_SIZES and 1 <= code <= 8:
            return code
        start = data.find(MPEG2_SEQUENCE_HEADER, start + 4)
    return None


TS_PACKET_BYTES = 188
MPEG2_EXTENSION_START = b"\x00\x00\x01\xb5"
# Timecode frame base per MPEG-2 frame_rate_code (non-drop frame counting).
MPEG2_TIMECODE_FPS = {1: 24, 2: 24, 3: 25, 4: 30, 5: 30, 6: 50, 7: 60, 8: 60}


class HdvFrameCounter:
    """Counts the video frames written in an HDV transport stream.

    Every MPEG-2 picture carries a picture coding extension; its
    picture_structure says frame (3) or field (1/2), so field-coded streams
    count two pictures per frame. Only the video PID's payload is scanned, and
    the last bytes are kept so a start code split across packets still counts.
    """

    def __init__(self) -> None:
        self.frame_pictures = 0
        self.field_pictures = 0
        self._pending = b""
        self._video_pid: int | None = None
        self._tail = b""

    @property
    def frames(self) -> int:
        return self.frame_pictures + self.field_pictures // 2

    def feed(self, data) -> None:
        data = self._pending + bytes(data)
        size = TS_PACKET_BYTES
        payloads = []
        i = 0
        while i + size <= len(data):
            next_sync = i + size
            if data[i] != 0x47 or (next_sync < len(data) and data[next_sync] != 0x47):
                # Not on a packet start (a recording can begin mid-packet).
                i = data.find(b"\x47", i + 1)
                if i < 0:
                    i = len(data)
                continue
            pid = ((data[i + 1] & 0x1F) << 8) | data[i + 2]
            adaptation = (data[i + 3] >> 4) & 3
            start = i + 4 + (1 + data[i + 4] if adaptation == 3 else 0)
            if adaptation & 1 and start < next_sync:
                if self._video_pid is None and data[i + 1] & 0x40:
                    pes = data[start : start + 4]
                    if pes[:3] == b"\x00\x00\x01" and len(pes) == 4 and 0xE0 <= pes[3] <= 0xEF:
                        self._video_pid = pid
                if pid == self._video_pid:
                    payloads.append(data[start:next_sync])
            i = next_sync
        self._pending = data[i:]
        if not payloads:
            return
        buf = self._tail + b"".join(payloads)
        pos = buf.find(MPEG2_EXTENSION_START)
        while 0 <= pos <= len(buf) - 7:
            if buf[pos + 4] >> 4 == 8:  # picture coding extension
                if buf[pos + 6] & 3 == 3:
                    self.frame_pictures += 1
                else:
                    self.field_pictures += 1
            pos = buf.find(MPEG2_EXTENSION_START, pos + 4)
        # Shorter than one complete extension, so nothing in it was counted.
        self._tail = buf[-6:]


def format_timecode(frames: int, fps: int) -> str:
    """HH:MM:SS:FF from a frame count (non-drop frame)."""

    fps = max(1, int(fps))
    seconds, ff = divmod(max(0, int(frames)), fps)
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}:{ff:02d}"


def _write_all(handle, data) -> None:
    # Unbuffered files may accept only part of a large write.
    view = memoryview(data)
    while view:
        written = handle.write(view)
        if written is None or written >= len(view):
            return
        view = view[written:]


class DvSubscription:
    """A single preview consumer of the shared DV/HDV stream.

    Chunks are delivered through a bounded queue with drop-oldest semantics, so
    a slow or stalled preview can never apply backpressure to the source read
    loop (and therefore can never threaten the recording write path).
    """

    def __init__(self, source: "DvSource", maxsize: int):
        self._source = source
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=maxsize)
        self._closed = False

    def offer(self, chunk: bytes | None) -> None:
        try:
            self.queue.put_nowait(chunk)
        except asyncio.QueueFull:
            # Drop the oldest chunk to make room; preview may glitch, recording
            # never does.
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self.queue.put_nowait(chunk)
            except asyncio.QueueFull:
                pass

    async def __aiter__(self):
        while True:
            chunk = await self.queue.get()
            if chunk is None:
                return
            yield chunk

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._source._remove_subscriber(self)


class DvSource:
    """The single long-lived FireWire DV/HDV reader.

    One ``dvgrab -format raw -`` process owns the FireWire claim for as long as
    a camera is connected. dvgrab auto-switches to MPEG-2 TS output when AV/C
    identifies an HDV source, so the first bytes from stdout are classified as
    raw DV or native HDV/MPEG-TS. A cheap read loop moves those bytes to two
    kinds of consumers:

    * the recording sink -- an open file written on a dedicated thread, toggled
      on/off instantly (this is the priority path);
    * any number of preview subscribers -- bounded, drop-oldest queues.

    Because the stream is always flowing, starting a recording is just "open a
    file on the bytes already arriving", so there is no device hand-off and no
    startup latency.
    """

    def __init__(self, dvgrab_bin: str = "dvgrab", read_size: int = 128 * 1024):
        self.dvgrab_bin = dvgrab_bin
        self._read_size = read_size
        # dvgrab's internal frame ring; the shared source drains it on a dedicated
        # OS thread, but generous buffering still absorbs any drain hiccup so the
        # FireWire capture never underruns.
        self._buffers = os.environ.get("EQUIP1_DV_BUFFERS", "50")
        # dvgrab -debug all: one-time probe results (CIP DBS/FN/FDF, channel,
        # raw iso receive mode, DIF alignment) land in dvsource-debug.log.
        self._dvgrab_debug = os.environ.get("EQUIP1_DVGRAB_DEBUG", "0").strip().lower() in {"1", "true", "yes", "on"}
        # Target kernel pipe size between dvgrab and our reader (bytes). Non-root
        # is capped at /proc/sys/fs/pipe-max-size, so we degrade gracefully.
        self._pipe_size = int(os.environ.get("EQUIP1_DV_PIPE_BYTES", str(1024 * 1024)))
        self._read_fd: int | None = None
        self._proc: asyncio.subprocess.Process | None = None
        # The pipe is drained by a blocking thread (not the event loop) so preview
        # transcoding / websocket / HTTP load can never delay reads and starve the
        # recording. Preview fan-out is marshalled back onto the loop.
        self._reader_thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stderr_task: asyncio.Task | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._stopping = False
        self._subscribers: list[DvSubscription] = []
        self._preview_maxsize = int(os.environ.get("EQUIP1_DV_PREVIEW_QUEUE", "32"))

        # Some camcorders emit otherwise-valid DV DIF blocks with a sequence
        # nibble that libavformat rejects as "Cannot find DV header". Normalise
        # only the DIF block ID byte at each 80-byte block boundary. Known-good
        # streams are unchanged; set EQUIP1_DV_NORMALIZE_DIF=0 to disable.
        # ID1 and APT, which dvgrab rewrites for DVCPRO HD, are never touched.
        normalize_setting = os.environ.get("EQUIP1_DV_NORMALIZE_DIF", "1").strip().lower()
        self._normalize_dif_headers = normalize_setting not in {"0", "false", "no", "off"}
        self._dif_stream_offset = 0
        self._dif_normalized_blocks = 0
        self._dif_normalizer_logged = False

        # Recording sink. The reference is swapped atomically so the read loop
        # only ever sees a fully-initialised writer.
        self._rec_queue: queue.Queue[bytes | None] | None = None
        self._rec_thread: threading.Thread | None = None
        self._rec_handle = None
        self._rec_proc: subprocess.Popen | None = None
        self._rec_path: Path | None = None
        self._rec_maxsize = int(os.environ.get("EQUIP1_DV_RECORD_QUEUE", "2048"))
        self._rec_dropped = 0
        # A recording is not healthy just because the UI intent is active. These
        # watchdogs verify that live stream bytes actually reach the writer soon
        # after start and continue flowing while the timer is running.
        self._recording_first_bytes_timeout = float(
            os.environ.get("EQUIP1_RECORDING_FIRST_BYTES_TIMEOUT", "5.0")
        )
        self._recording_stall_timeout = float(
            os.environ.get("EQUIP1_RECORDING_STALL_TIMEOUT", "8.0")
        )
        self._rec_stats_lock = threading.Lock()
        self._rec_started_at: float | None = None
        self._rec_bytes_queued = 0
        self._rec_bytes_written = 0
        self._rec_hdv_frames: HdvFrameCounter | None = None
        self._rec_bytes_on_disk = 0
        self._rec_last_chunk_at: float | None = None
        self._rec_last_write_at: float | None = None
        self._rec_last_disk_progress_at: float | None = None
        self.recording_error: str | None = None

        self._date_scanner = DvRecordingDateScanner()
        self._timecode_scanner = DvTimecodeScanner()
        # Cleared if a scanner ever raises: metadata is best effort and must
        # never stop the reader thread (and with it the recording).
        self._scan_dif_metadata = True
        self._misaligned_logged = False
        self._latest_recording_datetime = None
        self._latest_timecode = None
        self._stream_format: StreamFormat = STREAM_FORMAT_UNKNOWN
        # 50 Hz or not, for status answers such as the camera REC trigger's
        # signal mode. DV and DVCPRO HD: the DIF profile, else the DSF bit of
        # the first frame, read once at classification. HDV: the MPEG-2 frame
        # rate, looked for in at most HDV_RATE_PROBE_BYTES after
        # classification with bytes.find only.
        self._dv_dsf_50: bool | None = None
        self._hdv_fifty_hz: bool | None = None
        self._hdv_rate_code: int | None = None
        self._hdv_rate_probe_left = 0
        self._dif_profile: dif.DifProfile | None = None
        self._format_probe = bytearray()
        # Sniff a small accumulated window before falling back to DV. This keeps
        # short first reads from permanently misclassifying native HDV/MPEG-TS as
        # DV while adding only a tiny startup delay for real DV sources.
        self._format_probe_min_bytes = int(
            os.environ.get("EQUIP1_DV_FORMAT_PROBE_BYTES", "4096")
        )
        self._format_event: asyncio.Event | None = None

        # Pre-record ring buffer (see prerecord.py). None means off, so the
        # reader path is unchanged. The lock only serialises the reader's
        # append against start_recording's O(1) hand-over.
        self._preroll: PrerollBuffer | None = None
        self._preroll_lock = threading.Lock()
        self._prerecord_seconds = 0
        self._prerecord_ram = None
        self._prerecord_clamp_logged = False
        self._prerecord_last: dict[str, float | int] | None = None

    # ---- lifecycle -----------------------------------------------------

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def recording(self) -> bool:
        return self._rec_queue is not None

    @property
    def latest_recording_datetime(self):
        return self._latest_recording_datetime

    @property
    def latest_timecode(self):
        return self._latest_timecode

    @property
    def stream_format(self) -> StreamFormat:
        return self._stream_format

    @property
    def stream_is_50hz(self) -> bool | None:
        """True for 625/50 DV, 50 Hz DVCPRO HD or 25/50 fps HDV; None while not known."""

        if self._stream_format in DIF_STREAM_FORMATS:
            profile = self._dif_profile
            return profile.fifty_hz if profile is not None else self._dv_dsf_50
        if self._stream_format == STREAM_FORMAT_HDV:
            return self._hdv_fifty_hz
        return None

    @property
    def dif_profile(self) -> dif.DifProfile | None:
        """DV25 / DVCPRO50 / DVCPRO HD profile of a DIF stream, else None."""
        return self._dif_profile

    @property
    def capture_extension(self) -> str:
        return ".m2t" if self._stream_format == STREAM_FORMAT_HDV else ".dv"

    async def wait_for_stream_format(self, timeout: float = 2.0) -> StreamFormat:
        if self._stream_format != STREAM_FORMAT_UNKNOWN:
            return self._stream_format
        event = self._format_event
        if event is None:
            return STREAM_FORMAT_UNKNOWN
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return self._stream_format
        return self._stream_format

    async def ensure_running(self, want: bool) -> None:
        # Serialised so concurrent callers (monitor loop, record start, stream
        # start) can never spawn two dvgrab processes for the one device.
        async with self._lifecycle_lock:
            if want:
                if not self.running:
                    await self._spawn()
            else:
                if self._proc is not None:
                    await self._stop_locked()

    async def _spawn(self) -> None:
        self._stopping = False
        self._loop = asyncio.get_running_loop()
        self._dif_stream_offset = 0
        self._dif_normalizer_logged = False
        self._date_scanner = DvRecordingDateScanner()
        self._timecode_scanner = DvTimecodeScanner()
        self._scan_dif_metadata = True
        self._misaligned_logged = False
        self._latest_recording_datetime = None
        self._latest_timecode = None
        self._stream_format = STREAM_FORMAT_UNKNOWN
        self._dif_profile = None
        self._format_probe.clear()
        self._format_event = asyncio.Event()
        self.clear_prerecord()
        self._log("starting shared dvgrab DV/HDV source", always=True)
        # Give dvgrab a private pipe we own the read end of, so a blocking thread
        # can drain it independently of the event loop.
        read_fd, write_fd = os.pipe()
        self._set_pipe_size(read_fd)
        self._read_fd = read_fd
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._dvgrab_command(),
                stdout=write_fd,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except BaseException:
            os.close(read_fd)  # don't leak the read end if the spawn failed
            raise
        finally:
            os.close(write_fd)  # parent keeps only the read end
        self._proc = proc
        thread = threading.Thread(
            target=self._reader_run, args=(read_fd, self._loop), name="dv-reader", daemon=True
        )
        self._reader_thread = thread
        thread.start()
        if proc.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(proc.stderr))

    def _dvgrab_command(self) -> list[str]:
        command = [self.dvgrab_bin, "-buffers", self._buffers]
        if self._dvgrab_debug:
            command += ["-debug", "all"]
        return command + ["-format", "raw", "-"]

    def _set_pipe_size(self, fd: int, size: int | None = None) -> None:
        setter = getattr(fcntl, "F_SETPIPE_SZ", None)
        if setter is None:  # not Linux (e.g. dev on macOS)
            return
        try:
            fcntl.fcntl(fd, setter, size or self._pipe_size)
        except OSError:
            # Non-root can't exceed pipe-max-size; the default 64 KiB still works,
            # it just gives dvgrab a bit less slack.
            pass

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        # Signals the reader thread's EOF handler that this is a clean teardown,
        # not an unexpected source loss, so it doesn't flag the recording failed.
        self._stopping = True
        stderr_task = self._stderr_task
        self._stderr_task = None
        if stderr_task is not None:
            stderr_task.cancel()
            await asyncio.gather(stderr_task, return_exceptions=True)
        # Kill dvgrab first: closing the write end makes the reader thread's
        # blocking os.read() return EOF so it can exit.
        await self._terminate_proc()
        thread = self._reader_thread
        self._reader_thread = None
        if thread is not None:
            # Off the event loop so a wedged dvgrab (rare uninterruptible-sleep
            # case) can't block the daemon; the daemon thread is then abandoned
            # and exits once dvgrab finally dies.
            await asyncio.to_thread(thread.join, 2.0)
        # A caller-initiated stop closes the recording sink cleanly without
        # flagging it as a failure. Clear live metadata so snapshots do not show
        # stale tape position while the DV/HDV source is stopped.
        self.stop_recording()
        self.clear_prerecord()
        self._latest_recording_datetime = None
        self._latest_timecode = None
        self._stream_format = STREAM_FORMAT_UNKNOWN
        self._dif_profile = None
        self._format_probe.clear()
        if self._format_event is not None:
            self._format_event.set()
        self._close_all_subscribers()

    async def _terminate_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None or proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGINT)
        except ProcessLookupError:
            return
        except OSError:
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.5)
            return
        except asyncio.TimeoutError:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except OSError:
            proc.kill()
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            self._log(f"dvgrab source {proc.pid} did not exit after SIGKILL", always=True)

    # ---- reader thread -------------------------------------------------

    def _reader_run(self, read_fd: int, loop: asyncio.AbstractEventLoop) -> None:
        # Runs on a dedicated OS thread: a blocking read that keeps dvgrab's pipe
        # drained no matter how busy the event loop is. Recording goes to a
        # thread-safe queue here; preview fan-out is marshalled onto the loop.
        first = True
        try:
            while True:
                try:
                    chunk = os.read(read_fd, self._read_size)
                except OSError:
                    break
                if not chunk:
                    break
                chunk = self._prepare_chunk(chunk, loop)
                if not chunk:
                    continue
                if first:
                    loop.call_soon_threadsafe(
                        self._log,
                        f"{self._stream_format.upper()} source emitted first bytes",
                        True,
                    )
                    first = False
                rec = self._rec_queue
                preroll = self._preroll
                if rec is None and preroll is not None:
                    with self._preroll_lock:
                        rec = self._rec_queue
                        if rec is None:
                            preroll.append(chunk, self._stream_format)
                if rec is not None and self.recording_error is None:
                    # Recording is the priority path: never intentionally drop DV/HDV
                    # bytes. If storage stalls, let the larger recording queue and
                    # dvgrab's buffers absorb it instead of creating silent gaps in
                    # the capture file.
                    rec.put(chunk)
                    with self._rec_stats_lock:
                        self._rec_bytes_queued += len(chunk)
                        self._rec_last_chunk_at = time.monotonic()
                if self._subscribers:
                    loop.call_soon_threadsafe(self._fanout, chunk)
        finally:
            if self._read_fd == read_fd:
                self._read_fd = None
            try:
                os.close(read_fd)
            except OSError:
                pass
            loop.call_soon_threadsafe(self._on_reader_eof)

    def _prepare_chunk(self, chunk: bytes, loop: asyncio.AbstractEventLoop) -> bytes:
        if self._stream_format == STREAM_FORMAT_UNKNOWN:
            self._format_probe.extend(chunk)
            detected, profile, frame_start = self._classify_stream_at(
                bytes(self._format_probe),
                allow_dv_default=len(self._format_probe)
                >= max(self._format_probe_min_bytes, FORMAT_PROBE_FALLBACK_BYTES),
            )
            self._set_stream_format(detected, loop, profile)
            if self._stream_format == STREAM_FORMAT_UNKNOWN:
                # Do not feed unclassified bytes to ffmpeg or the DV DIF normalizer.
                # If this turns out to be HDV, treating an early partial TS packet
                # as DV corrupts the stream and blanks preview.
                return b""
            # dvgrab writes whole frames, so the first frame normally starts at
            # 0. If not, drop the partial frame in front: the normalizer and
            # the frame scanners count 80-byte blocks from the first byte.
            chunk = bytes(self._format_probe[max(0, frame_start) :])
            if frame_start > 0:
                loop.call_soon_threadsafe(
                    self._log, f"dropped {frame_start} bytes before the first DIF frame", True
                )
            self._format_probe.clear()
            self._dv_dsf_50 = None
            self._hdv_fifty_hz = None
            self._hdv_rate_code = None
            self._hdv_rate_probe_left = 0
            if self._stream_format in DIF_STREAM_FORMATS and len(chunk) > 3:
                self._dv_dsf_50 = bool(chunk[3] & 0x80)
            elif self._stream_format == STREAM_FORMAT_HDV:
                self._hdv_rate_probe_left = HDV_RATE_PROBE_BYTES
        if self._stream_format == STREAM_FORMAT_HDV:
            if self._hdv_rate_probe_left > 0:
                self._probe_hdv_frame_rate(chunk)
            return chunk

        chunk = self._normalize_dif_chunk(chunk, loop)
        if self._scan_dif_metadata:
            try:
                self._scan_dif_chunk(chunk, loop)
            except Exception as exc:
                self._scan_dif_metadata = False
                loop.call_soon_threadsafe(
                    log, f"dvsource: DV metadata scanning disabled after a parser error: {exc!r}", "warning"
                )
        return chunk

    def _scan_dif_chunk(self, chunk: bytes, loop: asyncio.AbstractEventLoop) -> None:
        recorded_at = self._date_scanner.feed(chunk)
        if recorded_at is not None:
            self._latest_recording_datetime = recorded_at
        timecode = self._timecode_scanner.feed(chunk)
        if timecode is not None:
            self._latest_timecode = str(timecode)
        scanned = self._timecode_scanner.profile
        if scanned is not None and scanned != self._dif_profile:
            self._on_dif_profile_change(scanned, loop)
        if self._timecode_scanner.misaligned_units and not self._misaligned_logged:
            # Diagnostics only: the bytes still go to the recording unchanged.
            self._misaligned_logged = True
            message = "DIF frames from dvgrab are no longer frame-aligned (lost isochronous packets?)"
            loop.call_soon_threadsafe(log, f"dvsource: {message}", "warning")
            loop.call_soon_threadsafe(self._log, message, True)

    def _probe_hdv_frame_rate(self, chunk: bytes) -> None:
        # Reader thread: bounded, C-speed, and it never alters the chunk. Any
        # surprise just ends the probe; the rate then stays unknown.
        try:
            code = mpeg2_frame_rate_code(chunk)
        except Exception:
            self._hdv_rate_probe_left = 0
            return
        if code is None:
            self._hdv_rate_probe_left -= len(chunk)
            return
        self._hdv_rate_code = code
        self._hdv_fifty_hz = code in MPEG2_FRAME_RATE_CODES_50HZ
        self._hdv_rate_probe_left = 0

    def _set_stream_format(
        self,
        stream_format: StreamFormat,
        loop: asyncio.AbstractEventLoop,
        profile: dif.DifProfile | None = None,
    ) -> None:
        if stream_format == STREAM_FORMAT_UNKNOWN or self._stream_format != STREAM_FORMAT_UNKNOWN:
            return
        # None for the DV fallback without a recognised frame start; the frame
        # walker then fills it in from the first frames it parses.
        self._dif_profile = profile
        self._stream_format = stream_format
        if profile is not None:
            self._grow_pipe_for(profile)
        loop.call_soon_threadsafe(self._notify_stream_format, stream_format)

    def _grow_pipe_for(self, profile: dif.DifProfile) -> None:
        # The pipe never shrinks again: dropping buffered bytes is not an option.
        if profile.hd and self._read_fd is not None:
            self._set_pipe_size(self._read_fd, max(self._pipe_size, HD_PIPE_BYTES))

    def _notify_stream_format(self, stream_format: StreamFormat) -> None:
        profile = self._dif_profile
        detail = f" ({profile.label})" if profile is not None and stream_format in DIF_STREAM_FORMATS else ""
        self._log(f"detected {stream_format.upper()} stream{detail}", always=True)
        if self._format_event is not None:
            self._format_event.set()

    def _on_dif_profile_change(self, profile: dif.DifProfile, loop: asyncio.AbstractEventLoop) -> None:
        # Runs on the reader thread. A raw .dv capture can simply keep the new
        # frames; an ffmpeg MOV/AVI mux was set up for the old profile (frame
        # size, codec tag), so fail it cleanly instead of writing a broken file.
        previous = self._dif_profile
        self._dif_profile = profile
        self._stream_format = STREAM_FORMAT_DVCPROHD if profile.hd else STREAM_FORMAT_DV
        # A stream first taken as DV by the fallback still needs the HD pipe.
        self._grow_pipe_for(profile)
        if previous is None:
            message = f"DIF stream identified as {profile.label}"
        else:
            message = f"DIF stream changed from {previous.label} to {profile.label}"
        loop.call_soon_threadsafe(self._log, message, True)
        muxing = self._rec_queue is not None and self._rec_proc is not None
        if muxing and self.recording_error is None and (previous is not None or profile.hd):
            self.recording_error = f"{message} while recording"

    @staticmethod
    def _detect_stream_format(
        chunk: bytes,
        allow_dv_default: bool = True,
    ) -> StreamFormat:
        return DvSource._classify_stream_at(chunk, allow_dv_default)[0]

    @staticmethod
    def _classify_stream_at(
        chunk: bytes,
        allow_dv_default: bool = True,
    ) -> tuple[StreamFormat, dif.DifProfile | None, int]:
        """Return (format, DIF profile or None, offset of the first DIF frame or -1)."""
        # A DIF frame start (header + subcode + VAUX + audio block order) is
        # checked first: it is a much stronger signature than three TS sync
        # bytes, which turn up by chance in about 0.5% of 128 KiB DIF reads.
        profile, frame_start = dif.classify_dif(chunk)
        if profile is not None:
            return (STREAM_FORMAT_DVCPROHD if profile.hd else STREAM_FORMAT_DV), profile, frame_start
        # Native HDV is MPEG-2 transport stream: 188-byte packets with 0x47 sync.
        # Search the accumulated probe buffer for any packet run, not just the
        # alignment of the latest read. Some cameras/dvgrab builds can produce a
        # short first read, and permanently defaulting that read to DV corrupts HDV.
        if DvSource._find_ts_packet_run(chunk) >= 0:
            return STREAM_FORMAT_HDV, None, -1
        if not allow_dv_default:
            return STREAM_FORMAT_UNKNOWN, None, -1
        # dvgrab stdout otherwise contains raw DV DIF frames. Defaulting to DV
        # after the probe window preserves existing behaviour and lets the DV
        # header normalizer run for DV sources whose headers did not match.
        return STREAM_FORMAT_DV, None, -1

    @staticmethod
    def _find_ts_packet_run(chunk: bytes) -> int:
        # Every packet of a real TS has the sync byte, so checking up to 16 in a
        # row costs nothing for HDV and makes a chance match on DIF video data
        # negligible. Short probes still need only three.
        size = 188
        start = chunk.find(b"\x47")
        while start >= 0:
            available = (len(chunk) - start - 1) // size + 1
            if available < TS_SYNC_PACKETS_MIN:
                return -1
            packets = min(available, TS_SYNC_PACKETS_MAX)
            if all(chunk[start + size * packet] == 0x47 for packet in range(1, packets)):
                return start
            start = chunk.find(b"\x47", start + 1)
        return -1

    def _normalize_dif_chunk(self, chunk: bytes, loop: asyncio.AbstractEventLoop | None = None) -> bytes:
        if not self._normalize_dif_headers or not chunk:
            return chunk

        first_block = (80 - self._dif_stream_offset) % 80
        self._dif_stream_offset = (self._dif_stream_offset + len(chunk)) % 80
        try:
            chunk, changed = dif.normalize_dif_ids(chunk, first_block)
        except Exception as exc:
            # Pass the bytes through unchanged rather than lose the recording.
            self._normalize_dif_headers = False
            message = f"dvsource: DIF header normalizer disabled after an error: {exc!r}"
            if loop is not None:
                loop.call_soon_threadsafe(log, message, "warning")
            else:
                log(message, level="warning")
            return chunk
        if changed:
            self._dif_normalized_blocks += changed
            if not self._dif_normalizer_logged:
                self._dif_normalizer_logged = True
                self._log("normalizing non-standard DV DIF headers", always=True)
        return chunk

    def _fanout(self, chunk: bytes) -> None:
        # Runs on the event loop, where the asyncio subscriber queues live.
        for sub in list(self._subscribers):
            sub.offer(chunk)

    def _on_reader_eof(self) -> None:
        if self._stopping:
            return
        # Source ended on its own (unplug / dvgrab crash) rather than via stop();
        # tear down consumers so they can reconnect and flag any live recording.
        if self.recording:
            self.recording_error = "DV/HDV source stopped while recording"
            self.stop_recording()
        self.clear_prerecord()
        self._latest_recording_datetime = None
        self._latest_timecode = None
        self._stream_format = STREAM_FORMAT_UNKNOWN
        self._dif_profile = None
        self._format_probe.clear()
        if self._format_event is not None:
            self._format_event.set()
        self._close_all_subscribers()

    # ---- preview subscribers ------------------------------------------

    def subscribe(self) -> DvSubscription:
        sub = DvSubscription(self, self._preview_maxsize)
        self._subscribers.append(sub)
        return sub

    def _remove_subscriber(self, sub: DvSubscription) -> None:
        try:
            self._subscribers.remove(sub)
        except ValueError:
            pass

    def _close_all_subscribers(self) -> None:
        for sub in list(self._subscribers):
            sub.offer(None)
        self._subscribers.clear()

    # ---- recording sink ------------------------------------------------

    def start_recording(
        self, path: Path, ffmpeg_bin: str = "ffmpeg", requested_at: float | None = None
    ) -> None:
        """Open ``path`` and route the live DV/HDV stream into it. Fast + sync.

        Raw `.dv`/`.m2t` captures are written directly. `.mov` and `.avi` DV
        captures are stream-copied through ffmpeg into a container, preserving
        the original DV video/audio essence without transcoding.

        With pre-record on, the buffered pre-roll is queued ahead of the live
        chunks; ``requested_at`` (monotonic, default now) is the REC moment the
        pre-roll is measured back from.
        """
        if self.recording:
            raise RuntimeError("Already recording")
        self.recording_error = None
        self._rec_dropped = 0
        now = time.monotonic()
        with self._rec_stats_lock:
            self._rec_started_at = now
            self._rec_bytes_queued = 0
            self._rec_bytes_written = 0
            self._rec_hdv_frames = HdvFrameCounter() if self._stream_format == STREAM_FORMAT_HDV else None
            self._rec_bytes_on_disk = 0
            self._rec_last_chunk_at = None
            self._rec_last_write_at = None
            self._rec_last_disk_progress_at = None
        self._rec_path = path
        self._rec_proc = None
        self._rec_handle = self._open_recording_sink(path, ffmpeg_bin)
        rec_queue: queue.Queue[bytes | PrerollFlush | None] = queue.Queue(maxsize=self._rec_maxsize)
        self._rec_thread = threading.Thread(
            target=self._recording_writer, args=(rec_queue, self._rec_handle), daemon=True
        )
        self._rec_thread.start()
        self._prerecord_last = None
        # Publish last so the read loop never sees a half-initialised sink. The
        # pre-roll swap and the publish happen under the reader's lock: every
        # chunk lands either in the pre-roll (before) or the live queue (after),
        # never both and never neither.
        with self._preroll_lock:
            preroll = self._preroll
            flush = preroll.take(requested_at if requested_at is not None else now) if preroll else None
            if flush is not None:
                rec_queue.put_nowait(flush)
            self._rec_queue = rec_queue

    def _open_recording_sink(self, path: Path, ffmpeg_bin: str):
        suffix = path.suffix.lower()
        if suffix not in {".mov", ".avi"}:
            return open(path, "wb", buffering=0)
        proc = subprocess.Popen(
            self._recording_mux_command(path, ffmpeg_bin),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if proc.stdin is None:
            proc.kill()
            raise RuntimeError("Could not open ffmpeg stdin for recording")
        self._rec_proc = proc
        return proc.stdin

    def _recording_mux_command(self, path: Path, ffmpeg_bin: str) -> list[str]:
        suffix = path.suffix.lower()
        if self._stream_format == STREAM_FORMAT_HDV:
            raise RuntimeError(f"{suffix} recording is only available for DV streams")
        command = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "dv",
            "-i",
            "pipe:0",
            "-map",
            "0",
            "-c",
            "copy",
        ]
        profile = self._dif_profile
        if profile is not None and profile.channels > 1 and suffix != ".mov":
            # ffmpeg writes the DV25 'dvsd' tag for DVCPRO50 and DVCPRO HD in
            # AVI, which editors then misread; MOV is the only container offered.
            raise RuntimeError(f"{suffix} recording is not available for {profile.label}; use MOV or DV")
        if profile is not None and profile.hd:
            if not profile.ffmpeg_supported or profile.mov_tag is None:
                raise RuntimeError(f"{profile.label} can only be recorded as raw .dv")
            # movenc derives DVCPRO HD tags from the time base and picks the
            # 60 Hz tags (dvh6/dvhp) for 50 Hz material; a forced -tag:v is
            # only honoured below normal strictness.
            command.extend(["-strict", "unofficial", "-tag:v", profile.mov_tag])
        command.append(str(path))
        return command

    @property
    def timecode_fps(self) -> int:
        """Frame base of the recording timecode: the DIF or MPEG-2 frame rate."""

        if self._stream_format == STREAM_FORMAT_HDV:
            return MPEG2_TIMECODE_FPS.get(self._hdv_rate_code or 0, 25 if self._hdv_fifty_hz is not False else 30)
        return 30 if self.stream_is_50hz is False else 25

    def _frames_written_unlocked(self) -> int:
        # Frames that reached the file (pre-roll included), not wall-clock time:
        # a camera that sends nothing leaves the count at zero.
        counter = self._rec_hdv_frames
        if counter is not None:
            return counter.frames
        if self._stream_format not in DIF_STREAM_FORMATS:
            return 0
        profile = self._dif_profile
        if profile is not None:
            frame_bytes = profile.frame_bytes
        else:
            frame_bytes = dif.DV25_625.frame_bytes if self._dv_dsf_50 is not False else dif.DV25_525.frame_bytes
        return self._rec_bytes_written // frame_bytes

    def recording_stats(self) -> dict[str, float | int | None]:
        with self._rec_stats_lock:
            return {
                "started_at_monotonic": self._rec_started_at,
                "bytes_queued": self._rec_bytes_queued,
                "bytes_written": self._rec_bytes_written,
                "frames_written": self._frames_written_unlocked(),
                "timecode_fps": self.timecode_fps,
                "bytes_on_disk": self._rec_bytes_on_disk,
                "last_chunk_at_monotonic": self._rec_last_chunk_at,
                "last_write_at_monotonic": self._rec_last_write_at,
                "last_disk_progress_at_monotonic": self._rec_last_disk_progress_at,
            }

    def _refresh_recording_disk_progress(self, now: float) -> None:
        path = self._rec_path
        if path is None:
            return
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        with self._rec_stats_lock:
            if size > self._rec_bytes_on_disk:
                self._rec_bytes_on_disk = size
                self._rec_last_disk_progress_at = now

    def recording_health_error(self) -> str | None:
        if not self.recording:
            return self.recording_error
        if self.recording_error:
            return self.recording_error
        proc = self._rec_proc
        if proc is not None:
            return_code = proc.poll()
            if return_code is not None:
                return f"ffmpeg recording muxer exited with status {return_code}"
        now = time.monotonic()
        self._refresh_recording_disk_progress(now)
        stats = self.recording_stats()
        started_at = stats["started_at_monotonic"]
        bytes_written = int(stats["bytes_written"] or 0)
        bytes_on_disk = int(stats["bytes_on_disk"] or 0)
        last_write_at = stats["last_write_at_monotonic"]
        last_disk_progress_at = stats["last_disk_progress_at_monotonic"]
        if started_at is not None:
            age = now - float(started_at)
            if bytes_written <= 0 and age >= self._recording_first_bytes_timeout:
                return f"No DV/HDV bytes reached the recording writer for {age:.1f}s"
            if bytes_on_disk <= 0 and age >= self._recording_first_bytes_timeout:
                return f"Recording file did not grow for {age:.1f}s"
        if bytes_written > 0 and last_write_at is not None:
            idle = now - float(last_write_at)
            if idle >= self._recording_stall_timeout:
                return f"Recording writer stalled for {idle:.1f}s"
        if bytes_on_disk > 0 and last_disk_progress_at is not None:
            idle = now - float(last_disk_progress_at)
            if idle >= self._recording_stall_timeout:
                return f"Recording file stopped growing for {idle:.1f}s"
        return None

    def stop_recording(self) -> None:
        rec_queue = self._rec_queue
        self._rec_queue = None
        if rec_queue is not None:
            rec_queue.put(None)  # sentinel: flush + exit writer thread
        thread = self._rec_thread
        self._rec_thread = None
        if thread is not None:
            thread.join(timeout=5.0)
        handle = self._rec_handle
        self._rec_handle = None
        proc = self._rec_proc
        self._rec_proc = None
        if handle is not None:
            try:
                handle.flush()
                if proc is None:
                    os.fsync(handle.fileno())
            except OSError:
                pass
            finally:
                handle.close()
        if proc is not None:
            try:
                return_code = proc.wait(timeout=30.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                return_code = proc.wait(timeout=5.0)
            if return_code != 0 and not self.recording_error:
                self.recording_error = f"ffmpeg recording muxer exited with status {return_code}"
        if self._rec_dropped:
            self._log(f"recording dropped {self._rec_dropped} chunk(s) under disk stall", always=True)
        self._rec_path = None

    def _recording_writer(self, rec_queue: queue.Queue, handle) -> None:
        while True:
            item = rec_queue.get()
            if item is None:
                return
            if isinstance(item, PrerollFlush):
                # Alignment/trim runs here, off the reader and the event loop.
                # A pre-roll problem must never cost the live recording.
                try:
                    pieces = item.aligned()
                except Exception as exc:  # pragma: no cover - defensive
                    log(f"pre-record flush skipped: {exc}", level="warning")
                    pieces = []
                    item.written_bytes = 0
                    item.written_seconds = 0.0
                with self._rec_stats_lock:
                    self._rec_bytes_queued += item.written_bytes
                self._prerecord_last = {
                    "bytes": item.written_bytes,
                    "seconds": round(item.written_seconds, 2),
                }
            else:
                pieces = (item,)
            try:
                for piece in pieces:
                    _write_all(handle, piece)
                    counter = self._rec_hdv_frames
                    if counter is not None:
                        counter.feed(piece)
                    with self._rec_stats_lock:
                        self._rec_bytes_written += len(piece)
                        self._rec_last_write_at = time.monotonic()
            except OSError as exc:
                self.recording_error = f"recording write failed: {exc}"
                return

    # ---- pre-record ----------------------------------------------------

    def configure_prerecord(self, seconds: int | float, meminfo_path: str | None = None) -> None:
        """Set the pre-record length; 0 turns the buffer off and frees it."""

        seconds = max(0.0, float(seconds or 0))
        budget = memory_budget(meminfo_path)
        with self._preroll_lock:
            self._prerecord_seconds = seconds
            self._prerecord_ram = budget
            self._prerecord_clamp_logged = False
            if seconds <= 0:
                self._preroll = None
            elif self._preroll is None:
                self._preroll = PrerollBuffer(
                    seconds, ram_cap_bytes=budget.cap_bytes, read_size=self._read_size
                )
            else:
                self._preroll.reconfigure(seconds, budget.cap_bytes)

    def clear_prerecord(self) -> None:
        """Drop buffered pre-roll (camera gone, format change, storage switch)."""

        with self._preroll_lock:
            if self._preroll is not None:
                self._preroll.clear()

    def prerecord_buffered_bytes(self) -> int:
        preroll = self._preroll
        return preroll.buffered_bytes if preroll is not None else 0

    def prerecord_status(self) -> dict:
        preroll = self._preroll
        budget = self._prerecord_ram
        status = {
            "requested_seconds": int(self._prerecord_seconds),
            "effective_seconds": 0.0,
            "clamped": False,
            "byte_rate": None,
            "limit_bytes": 0,
            "buffered_bytes": 0,
            "buffered_seconds": 0.0,
            "ram_cap_bytes": budget.cap_bytes if budget else 0,
            "mem_total_bytes": budget.total_bytes if budget else None,
            "last_seconds": (self._prerecord_last or {}).get("seconds"),
            "last_bytes": (self._prerecord_last or {}).get("bytes"),
        }
        if preroll is not None:
            status.update(preroll.status())
            status.pop("stream_format", None)
            if status["clamped"] and not self._prerecord_clamp_logged:
                self._prerecord_clamp_logged = True
                log(
                    f"pre-record clamped to {status['effective_seconds']}s of "
                    f"{status['requested_seconds']}s requested: "
                    f"{status['byte_rate']} B/s exceeds the {status['ram_cap_bytes']} byte RAM budget",
                    level="warning",
                )
            elif not status["clamped"]:
                self._prerecord_clamp_logged = False
        return status

    # ---- logging -------------------------------------------------------

    def _log(self, message: str, always: bool = False) -> None:
        preview_debug = os.environ.get("EQUIP1_PREVIEW_DEBUG") == "1"
        if preview_debug or debug_enabled() or (always and should_log("info")):
            try:
                log_path = os.environ.get("EQUIP1_DVSOURCE_DEBUG_LOG", "/var/log/equip1/dvsource-debug.log")
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                with open(log_path, "a", encoding="utf-8") as handle:
                    handle.write(f"{time.time():.3f} {message}\n")
            except OSError:
                pass
        if preview_debug or debug_enabled():
            log(f"dvsource: {message}", level="debug")

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        while True:
            try:
                line = await stream.readline()
            except Exception:
                return
            if not line:
                return
            text = line.decode(errors="replace").rstrip()
            self._log(f"dvgrab: {text}", always=True)
