from __future__ import annotations

import asyncio
import fcntl
import os
import queue
import signal
import subprocess
import threading
import time

from .dvmetadata import DvRecordingDateScanner, DvTimecodeScanner
from .logging import debug_enabled, log, should_log
from .prerecord import PrerollBuffer, PrerollFlush, memory_budget


StreamFormat = str
STREAM_FORMAT_DV: StreamFormat = "dv"
STREAM_FORMAT_HDV: StreamFormat = "hdv"
STREAM_FORMAT_UNKNOWN: StreamFormat = "unknown"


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
        # Target kernel pipe size between dvgrab and our reader (bytes). Non-root
        # is capped at /proc/sys/fs/pipe-max-size, so we degrade gracefully.
        self._pipe_size = int(os.environ.get("EQUIP1_DV_PIPE_BYTES", str(1024 * 1024)))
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
        self._rec_bytes_on_disk = 0
        self._rec_last_chunk_at: float | None = None
        self._rec_last_write_at: float | None = None
        self._rec_last_disk_progress_at: float | None = None
        self.recording_error: str | None = None

        self._date_scanner = DvRecordingDateScanner()
        self._timecode_scanner = DvTimecodeScanner()
        self._latest_recording_datetime = None
        self._latest_timecode = None
        self._stream_format: StreamFormat = STREAM_FORMAT_UNKNOWN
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
        self._latest_recording_datetime = None
        self._latest_timecode = None
        self._stream_format = STREAM_FORMAT_UNKNOWN
        self._format_probe.clear()
        self._format_event = asyncio.Event()
        self.clear_prerecord()
        self._log("starting shared dvgrab DV/HDV source", always=True)
        # Give dvgrab a private pipe we own the read end of, so a blocking thread
        # can drain it independently of the event loop.
        read_fd, write_fd = os.pipe()
        self._set_pipe_size(read_fd)
        try:
            proc = await asyncio.create_subprocess_exec(
                self.dvgrab_bin,
                "-buffers",
                self._buffers,
                "-format",
                "raw",
                "-",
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

    def _set_pipe_size(self, fd: int) -> None:
        setter = getattr(fcntl, "F_SETPIPE_SZ", None)
        if setter is None:  # not Linux (e.g. dev on macOS)
            return
        try:
            fcntl.fcntl(fd, setter, self._pipe_size)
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
            try:
                os.close(read_fd)
            except OSError:
                pass
            loop.call_soon_threadsafe(self._on_reader_eof)

    def _prepare_chunk(self, chunk: bytes, loop: asyncio.AbstractEventLoop) -> bytes:
        if self._stream_format == STREAM_FORMAT_UNKNOWN:
            self._format_probe.extend(chunk)
            detected = self._detect_stream_format(
                bytes(self._format_probe),
                allow_dv_default=len(self._format_probe) >= self._format_probe_min_bytes,
            )
            self._set_stream_format(detected, loop)
            if self._stream_format == STREAM_FORMAT_UNKNOWN:
                # Do not feed unclassified bytes to ffmpeg or the DV DIF normalizer.
                # If this turns out to be HDV, treating an early partial TS packet
                # as DV corrupts the stream and blanks preview.
                return b""
            chunk = bytes(self._format_probe)
            self._format_probe.clear()
        if self._stream_format == STREAM_FORMAT_HDV:
            return chunk

        chunk = self._normalize_dif_chunk(chunk)
        recorded_at = self._date_scanner.feed(chunk)
        if recorded_at is not None:
            self._latest_recording_datetime = recorded_at
        timecode = self._timecode_scanner.feed(chunk)
        if timecode is not None:
            self._latest_timecode = str(timecode)
        return chunk

    def _set_stream_format(self, stream_format: StreamFormat, loop: asyncio.AbstractEventLoop) -> None:
        if stream_format == STREAM_FORMAT_UNKNOWN or self._stream_format != STREAM_FORMAT_UNKNOWN:
            return
        self._stream_format = stream_format
        loop.call_soon_threadsafe(self._notify_stream_format, stream_format)

    def _notify_stream_format(self, stream_format: StreamFormat) -> None:
        self._log(f"detected {stream_format.upper()} stream", always=True)
        if self._format_event is not None:
            self._format_event.set()

    @staticmethod
    def _detect_stream_format(
        chunk: bytes,
        allow_dv_default: bool = True,
    ) -> StreamFormat:
        # Native HDV is MPEG-2 transport stream: 188-byte packets with 0x47 sync.
        # Search the accumulated probe buffer for any packet run, not just the
        # alignment of the latest read. Some cameras/dvgrab builds can produce a
        # short first read, and permanently defaulting that read to DV corrupts HDV.
        required_packets = 3
        if len(chunk) >= 188 * required_packets:
            limit = len(chunk) - (188 * required_packets) + 1
            for start in range(limit):
                if chunk[start] != 0x47:
                    continue
                if all(
                    chunk[start + 188 * packet] == 0x47
                    for packet in range(required_packets)
                ):
                    return STREAM_FORMAT_HDV
        if not allow_dv_default:
            return STREAM_FORMAT_UNKNOWN
        # dvgrab stdout otherwise contains raw DV DIF frames. Defaulting to DV
        # after a short probe preserves existing behaviour and lets the DV header
        # normalizer run for DV sources without misclassifying short HDV reads.
        return STREAM_FORMAT_DV

    def _normalize_dif_chunk(self, chunk: bytes) -> bytes:
        if not self._normalize_dif_headers or not chunk:
            return chunk

        data = bytearray(chunk)
        first_block = (80 - self._dif_stream_offset) % 80
        changed = 0
        for offset in range(first_block, len(data), 80):
            block_id = data[offset]
            section = block_id & 0xF0
            if section in (0x10, 0x30):
                normalized = section | 0x0F
            elif section in (0x50, 0x70, 0x90):
                normalized = section | 0x07
            else:
                continue
            if normalized != block_id:
                data[offset] = normalized
                changed += 1

        self._dif_stream_offset = (self._dif_stream_offset + len(chunk)) % 80
        if changed:
            self._dif_normalized_blocks += changed
            if not self._dif_normalizer_logged:
                self._dif_normalizer_logged = True
                self._log("normalizing non-standard DV DIF headers", always=True)
            return bytes(data)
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
        if self._stream_format == STREAM_FORMAT_HDV:
            raise RuntimeError(f"{suffix} recording is only available for DV streams")
        proc = subprocess.Popen(
            [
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
                str(path),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if proc.stdin is None:
            proc.kill()
            raise RuntimeError("Could not open ffmpeg stdin for recording")
        self._rec_proc = proc
        return proc.stdin

    def recording_stats(self) -> dict[str, float | int | None]:
        with self._rec_stats_lock:
            return {
                "started_at_monotonic": self._rec_started_at,
                "bytes_queued": self._rec_bytes_queued,
                "bytes_written": self._rec_bytes_written,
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
            self._log(f"dvgrab: {line.decode(errors='replace').rstrip()}", always=True)
