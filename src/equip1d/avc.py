"""Pure AV/C (IEC 61883-1 FCP) frame handling for the camera REC trigger.

With "DV Control" (Canon) or a similar REC-control mode, the camera is the
AV/C controller and Equip-1 is the target: the camera writes command frames to
our FCP_COMMAND register and expects responses in its FCP_RESPONSE register.
This module only turns command bytes into response bytes plus an optional
recording action. It does no I/O, so every byte can be tested with synthetic
frames; ``camera_trigger.py`` owns the FireWire side.

Byte values come from the AV/C General Specification 4.0, libavc1394 0.5.4
(avc1394.h, avc1394_vcr.c), Apple's IOFireWireAVC target code and dvgrab 3.5.
The Tape Recorder/Player Subunit spec itself was not available, so anything a
real camera sends that is not in this table is answered NOT IMPLEMENTED and
logged for bring-up (see src/docs/camera-rec-trigger.md).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from .dif import STYPE_DVCPRO50, DifProfile

# ---- frame layout ----------------------------------------------------------

# Byte 0: CTS (upper nibble, 0 = AV/C) | ctype or response code.
CTYPE_CONTROL = 0x0
CTYPE_STATUS = 0x1
CTYPE_SPECIFIC_INQUIRY = 0x2
CTYPE_NOTIFY = 0x3
CTYPE_GENERAL_INQUIRY = 0x4

RESPONSE_NOT_IMPLEMENTED = 0x8
RESPONSE_ACCEPTED = 0x9
RESPONSE_REJECTED = 0xA
RESPONSE_IN_TRANSITION = 0xB
RESPONSE_STABLE = 0xC  # also IMPLEMENTED for inquiries
RESPONSE_IMPLEMENTED = RESPONSE_STABLE
RESPONSE_CHANGED = 0xD
RESPONSE_INTERIM = 0xF

# Byte 1: subunit_type << 3 | subunit_id. 0xFF addresses the unit itself.
SUBUNIT_UNIT = 0xFF
SUBUNIT_TYPE_TAPE_RECORDER = 0x04
TAPE_RECORDER_0 = (SUBUNIT_TYPE_TAPE_RECORDER << 3) | 0  # 0x20

# Unit opcodes.
OP_PLUG_INFO = 0x02
OP_OUTPUT_PLUG_SIGNAL_FORMAT = 0x18
OP_INPUT_PLUG_SIGNAL_FORMAT = 0x19
OP_UNIT_INFO = 0x30
OP_SUBUNIT_INFO = 0x31
OP_POWER = 0xB2
OP_VENDOR_DEPENDENT = 0x00

# Tape recorder subunit opcodes.
OP_OUTPUT_SIGNAL_MODE = 0x78
OP_INPUT_SIGNAL_MODE = 0x79
OP_LOAD_MEDIUM = 0xC1
OP_RECORD = 0xC2
OP_PLAY = 0xC3
OP_WIND = 0xC4
OP_TRANSPORT_STATE = 0xD0

# Operands.
OPERAND_STATUS_QUERY = 0x7F  # TRANSPORT STATE / POWER status
RECORD_RECORD = 0x75
RECORD_PAUSE = 0x7D
WIND_STOP = 0x60
WIND_OTHER_MODES = (0x45, 0x65, 0x75)  # high-speed rewind, rewind, fast forward
POWER_ON = 0x70
POWER_OFF = 0x60
SUBUNIT_INFO_EXTENSION_CODE = 0x07

# SD signal modes (Apple IOFireWireAVCConsts.h). The 50 Hz variants set bit 7.
SIGNAL_MODE_SD525_60 = 0x00
SIGNAL_MODE_SD625_50 = 0x80
SIGNAL_MODE_50_HZ_BIT = 0x80
# Apple's header has no HDV codes. dvgrab 3.5 (ieee1394io.cc) and FFmpeg treat
# 0x10/0x90/0x1A/0x9A from OUTPUT SIGNAL MODE as HDV without naming them, and
# no source we have says which one a recorder should report for 1080i HDV.
# 0x10/0x90 is a guess until a real camera answers it; cameras normally set
# INPUT SIGNAL MODE themselves, and that value is echoed instead.
SIGNAL_MODE_HDV_60 = 0x10
SIGNAL_MODE_HDV_50 = 0x90
HDV_SIGNAL_MODES = (0x10, 0x90, 0x1A, 0x9A)
# DVCPRO modes. Apple's DVLib.c (IOFWDVComponents) defines the 50 and HD
# ("DVCPro100") codes, IOFireWireAVCConsts.h the 25 one as kAVCSignalModeDVCPro*.
# DVLib also sends each code as the CIP FDF (header1 0x80<mode>0000), which
# matches FDF = 50/60 << 7 | STYPE << 2 with the SMPTE 396M CIP STYPEs
# 0x1E/0x1D/0x1C, and reads the type from bits 2-6 (kAVCSignalModeMask_STYPE).
# The plug signal format is 0x80 followed by the same byte.
SIGNAL_MODE_DVCPRO25_60 = 0x78
SIGNAL_MODE_DVCPRO25_50 = 0xF8
SIGNAL_MODE_DVCPRO50_60 = 0x74
SIGNAL_MODE_DVCPRO50_50 = 0xF4
SIGNAL_MODE_DVCPROHD_60 = 0x70
SIGNAL_MODE_DVCPROHD_50 = 0xF0
SIGNAL_MODE_STYPE_MASK = 0x7C
DVCPRO_SIGNAL_STYPES = (SIGNAL_MODE_DVCPRO25_60, SIGNAL_MODE_DVCPRO50_60, SIGNAL_MODE_DVCPROHD_60)

# Input plug signal formats (Apple kAVCPlugSignalFormat*).
PLUG_SIGNAL_FORMAT_DV_60 = bytes((0x80, 0x00, 0x00, 0x00))
PLUG_SIGNAL_FORMAT_DV_50 = bytes((0x80, 0x80, 0x00, 0x00))
PLUG_SIGNAL_FORMAT_MPEG_TS = bytes((0xA0, 0x00, 0x00, 0x00))

# PLUG INFO counts. juju exposes no PCR registers and today's capture uses
# the camera's broadcast channel, so we report no serial-bus plugs rather than
# invite a CMP connection we cannot honour.
SERIAL_BUS_INPUT_PLUGS = 0
SERIAL_BUS_OUTPUT_PLUGS = 0

# Recording actions handed to the daemon.
ACTION_RECORD = "record"
ACTION_STOP = "stop"

# Transport states as (response opcode, operand).
STATE_RECORDING = (OP_RECORD, RECORD_RECORD)
STATE_RECORD_PAUSE = (OP_RECORD, RECORD_PAUSE)
STATE_STOPPED = (OP_WIND, WIND_STOP)

# How long a commanded REC/STOP is reported before the daemon's real state
# has caught up. start_recording can take ~2 s while the stream is classified.
INTENT_GRACE_SECONDS = 3.0

BROADCAST_NODE = 0x3F


@dataclass(frozen=True)
class AvcFrame:
    ctype: int
    subunit: int
    opcode: int
    operands: bytes
    raw: bytes

    @property
    def subunit_type(self) -> int:
        return self.subunit >> 3

    @property
    def subunit_id(self) -> int:
        return self.subunit & 0x07

    def operand(self, index: int, default: int = 0xFF) -> int:
        return self.operands[index] if index < len(self.operands) else default


@dataclass(frozen=True)
class TargetStatus:
    """Daemon state the responder answers from (swapped in atomically)."""

    recording: bool = False
    can_record: bool = True
    signal_mode: int = SIGNAL_MODE_SD525_60
    stream_format: str = "unknown"
    company_id: int = 0x000000


@dataclass(frozen=True)
class Reply:
    response: bytes | None = None
    action: str | None = None
    note: str | None = None


def parse_frame(data: bytes | bytearray | memoryview) -> AvcFrame | None:
    """Return the AV/C command in ``data``, or None for non-AV/C frames."""

    raw = bytes(data)
    if len(raw) < 3:
        return None
    if raw[0] >> 4 != 0:  # CTS != 0: not an AV/C frame
        return None
    return AvcFrame(ctype=raw[0] & 0x0F, subunit=raw[1], opcode=raw[2], operands=raw[3:], raw=raw)


def build_response(frame: AvcFrame, response: int, *, opcode: int | None = None, operands: bytes | None = None) -> bytes:
    """Echo ``frame`` with a response code and optionally new opcode/operands.

    The response keeps the command's length, as AV/C targets conventionally
    do, so quadlet padding from the controller survives.
    """

    out = bytearray(frame.raw)
    out[0] = response & 0x0F
    if opcode is not None:
        out[2] = opcode
    if operands is not None:
        end = 3 + len(operands)
        if end > len(out):
            out.extend(b"\x00" * (end - len(out)))
        out[3:end] = operands
    return bytes(out)


def signal_mode_for_stream(stream_format: str, fifty_hz: bool | None, dif_profile: DifProfile | None = None) -> int:
    """Best signal-mode answer for the live stream when the camera set none.

    ``fifty_hz`` comes from the DIF profile / DSF bit or the HDV MPEG-2
    frame rate; None (not detected yet) answers the 60 Hz code.
    ``dif_profile`` tells DVCPRO50 apart from DV25 inside the "dv" stream
    format; until it is known, a "dv" stream is answered as SD. DVCPRO25 has
    the DV25 STYPE, so no profile names it and it is answered as SD too.
    """

    if stream_format == "hdv":
        return SIGNAL_MODE_HDV_50 if fifty_hz else SIGNAL_MODE_HDV_60
    if stream_format == "dvcprohd":
        return SIGNAL_MODE_DVCPROHD_50 if fifty_hz else SIGNAL_MODE_DVCPROHD_60
    if stream_format == "dv" and dif_profile is not None and dif_profile.stype == STYPE_DVCPRO50:
        return SIGNAL_MODE_DVCPRO50_50 if fifty_hz else SIGNAL_MODE_DVCPRO50_60
    return SIGNAL_MODE_SD625_50 if fifty_hz else SIGNAL_MODE_SD525_60


def describe_state(state: tuple[int, int]) -> str:
    if state == STATE_RECORDING:
        return "recording"
    if state == STATE_RECORD_PAUSE:
        return "record_pause"
    return "stopped"


def format_frame(data: bytes) -> str:
    return " ".join(f"{byte:02X}" for byte in data)


def node_is_broadcast(node_id: int) -> bool:
    return (node_id & 0x3F) == BROADCAST_NODE


class TapeRecorderTarget:
    """A minimal AV/C unit with one tape recorder subunit.

    ``handle`` is pure apart from the small amount of state a real recorder
    keeps between frames: the idle mode the camera last commanded (record
    pause or stop), the input signal mode it set, a REC/STOP intent reported
    while the daemon catches up, and pending NOTIFY TRANSPORT STATE requests.
    Time is passed in so the grace window is testable.

    Frames arrive on the listener thread, but the daemon reads the transport
    state from its event loop too, and either side may retire the intent, so
    the intent is one ``(value, at)`` tuple behind a small lock.
    """

    def __init__(self, *, allow_local: bool = False, intent_grace: float = INTENT_GRACE_SECONDS):
        self.allow_local = allow_local
        self.intent_grace = intent_grace
        self.idle_state = STATE_STOPPED
        self.input_signal_mode: int | None = None
        self._intent: tuple[bool, float] | None = None
        self._intent_lock = threading.Lock()
        # source node -> (original NOTIFY frame, state reported in INTERIM)
        self._notifies: dict[int, tuple[AvcFrame, tuple[int, int]]] = {}

    # ---- state --------------------------------------------------------

    def effective_recording(self, status: TargetStatus, now: float) -> bool:
        with self._intent_lock:
            intent = self._intent
            if intent is None:
                return status.recording
            value, at = intent
            if value == status.recording or now - at >= self.intent_grace:
                # The daemon caught up (or never will): its state is the truth.
                self._intent = None
                return status.recording
            return value

    def transport_state(self, status: TargetStatus, now: float) -> tuple[int, int]:
        return STATE_RECORDING if self.effective_recording(status, now) else self.idle_state

    def signal_mode(self, status: TargetStatus) -> int:
        return self.input_signal_mode if self.input_signal_mode is not None else status.signal_mode

    def intent_failed(self) -> None:
        with self._intent_lock:
            self._intent = None

    def _set_intent(self, value: bool, now: float) -> None:
        with self._intent_lock:
            self._intent = (value, now)

    def bus_reset(self) -> None:
        # Outstanding notifications do not survive a bus reset (AV/C 4.0 8.3);
        # the controller re-registers if it still cares.
        self._notifies.clear()

    @property
    def pending_notifies(self) -> int:
        return len(self._notifies)

    # ---- frames -------------------------------------------------------

    def handle(
        self,
        data: bytes,
        *,
        status: TargetStatus,
        now: float,
        source_node: int = 0,
        local_node: int | None = None,
        broadcast: bool = False,
    ) -> Reply:
        frame = parse_frame(data)
        if frame is None:
            return Reply(note="not an AV/C command")
        if frame.ctype > CTYPE_GENERAL_INQUIRY:
            # Reserved ctypes 5-7 and response codes written to our command
            # register get no response.
            return Reply(note="reserved ctype")

        if local_node is not None and source_node == local_node and not self.allow_local:
            # dvgrab and dvcont pick the first AV/C tape recorder on the bus.
            # Refuse our own process's queries so they skip Equip-1 and keep
            # selecting the camera (SUBUNIT INFO page data stays 0xFF).
            return self._finish(frame, Reply(build_response(frame, RESPONSE_NOT_IMPLEMENTED), note="local query"), broadcast)

        if frame.subunit == SUBUNIT_UNIT:
            reply = self._handle_unit(frame, status)
        elif frame.subunit == TAPE_RECORDER_0:
            reply = self._handle_tape_recorder(frame, status, now, source_node)
        else:
            reply = Reply(build_response(frame, RESPONSE_NOT_IMPLEMENTED), note="unknown subunit")
        return self._finish(frame, reply, broadcast)

    def poll_notifications(self, status: TargetStatus, now: float) -> list[tuple[int, bytes]]:
        """CHANGED responses for NOTIFY registrations whose state moved."""

        if not self._notifies:
            return []
        current = self.transport_state(status, now)
        changed: list[tuple[int, bytes]] = []
        for node, (frame, reported) in list(self._notifies.items()):
            if current != reported:
                del self._notifies[node]
                changed.append((node, build_response(frame, RESPONSE_CHANGED, opcode=current[0], operands=bytes((current[1],)))))
        return changed

    @staticmethod
    def _finish(frame: AvcFrame, reply: Reply, broadcast: bool) -> Reply:
        if broadcast and reply.response is not None and reply.response[0] & 0x0F == RESPONSE_NOT_IMPLEMENTED:
            # A broadcast command that would be NOT IMPLEMENTED gets no response.
            return Reply(action=reply.action, note=reply.note)
        return reply

    # ---- unit ---------------------------------------------------------

    def _handle_unit(self, frame: AvcFrame, status: TargetStatus) -> Reply:
        opcode = frame.opcode
        inquiry = frame.ctype in (CTYPE_GENERAL_INQUIRY, CTYPE_SPECIFIC_INQUIRY)
        if opcode == OP_UNIT_INFO and frame.ctype in (CTYPE_STATUS, CTYPE_GENERAL_INQUIRY, CTYPE_SPECIFIC_INQUIRY):
            if inquiry:
                return Reply(build_response(frame, RESPONSE_IMPLEMENTED))
            company = status.company_id & 0xFFFFFF
            operands = bytes((0x07, TAPE_RECORDER_0, company >> 16, (company >> 8) & 0xFF, company & 0xFF))
            return Reply(build_response(frame, RESPONSE_STABLE, operands=operands))
        if opcode == OP_SUBUNIT_INFO and frame.ctype in (CTYPE_STATUS, CTYPE_GENERAL_INQUIRY, CTYPE_SPECIFIC_INQUIRY):
            if inquiry:
                return Reply(build_response(frame, RESPONSE_IMPLEMENTED))
            page = (frame.operand(0) >> 4) & 0x07
            if page != 0:
                # Empty pages are NOT IMPLEMENTED (Apple target, AV/C 4.0).
                return Reply(build_response(frame, RESPONSE_NOT_IMPLEMENTED))
            operands = bytes((frame.operand(0), TAPE_RECORDER_0, 0xFF, 0xFF, 0xFF))
            return Reply(build_response(frame, RESPONSE_STABLE, operands=operands))
        if opcode == OP_POWER:
            if frame.ctype == CTYPE_STATUS:
                return Reply(build_response(frame, RESPONSE_STABLE, operands=bytes((POWER_ON,))))
            if frame.ctype == CTYPE_CONTROL:
                if frame.operand(0) == POWER_ON:
                    return Reply(build_response(frame, RESPONSE_ACCEPTED))
                if frame.operand(0) == POWER_OFF:
                    return Reply(build_response(frame, RESPONSE_REJECTED))
                return Reply(build_response(frame, RESPONSE_NOT_IMPLEMENTED))
            if inquiry:
                return Reply(build_response(frame, RESPONSE_IMPLEMENTED))
        if opcode == OP_PLUG_INFO:
            if frame.ctype == CTYPE_STATUS and frame.operand(0) == 0x00:
                operands = bytes((0x00, SERIAL_BUS_INPUT_PLUGS, SERIAL_BUS_OUTPUT_PLUGS, 0x00, 0x00))
                return Reply(build_response(frame, RESPONSE_STABLE, operands=operands))
            if inquiry:
                return Reply(build_response(frame, RESPONSE_IMPLEMENTED))
        if opcode == OP_INPUT_PLUG_SIGNAL_FORMAT:
            if frame.ctype == CTYPE_STATUS and frame.operand(0) == 0x00:
                fmt = _plug_signal_format(self.signal_mode(status))
                return Reply(build_response(frame, RESPONSE_STABLE, operands=bytes((0x00,)) + fmt))
            if inquiry:
                return Reply(build_response(frame, RESPONSE_IMPLEMENTED))
        return Reply(build_response(frame, RESPONSE_NOT_IMPLEMENTED))

    # ---- tape recorder ------------------------------------------------

    def _handle_tape_recorder(self, frame: AvcFrame, status: TargetStatus, now: float, source_node: int) -> Reply:
        opcode = frame.opcode
        ctype = frame.ctype

        if opcode == OP_TRANSPORT_STATE and frame.operand(0) == OPERAND_STATUS_QUERY:
            state = self.transport_state(status, now)
            operands = bytes((state[1],))
            if ctype == CTYPE_STATUS:
                return Reply(build_response(frame, RESPONSE_STABLE, opcode=state[0], operands=operands))
            if ctype == CTYPE_NOTIFY:
                self._notifies[source_node] = (frame, state)
                return Reply(build_response(frame, RESPONSE_INTERIM, opcode=state[0], operands=operands))
            if ctype in (CTYPE_GENERAL_INQUIRY, CTYPE_SPECIFIC_INQUIRY):
                return Reply(build_response(frame, RESPONSE_IMPLEMENTED))
            return Reply(build_response(frame, RESPONSE_NOT_IMPLEMENTED))

        if opcode in (OP_INPUT_SIGNAL_MODE, OP_OUTPUT_SIGNAL_MODE):
            if ctype == CTYPE_STATUS:
                return Reply(build_response(frame, RESPONSE_STABLE, operands=bytes((self.signal_mode(status),))))
            if ctype == CTYPE_CONTROL and opcode == OP_INPUT_SIGNAL_MODE and frame.operand(0) != 0xFF:
                # The camera tells the recorder what it will receive; keep it
                # so later status answers echo the camera's own value.
                self.input_signal_mode = frame.operand(0)
                return Reply(build_response(frame, RESPONSE_ACCEPTED), note=f"input signal mode 0x{frame.operand(0):02X}")
            if ctype in (CTYPE_GENERAL_INQUIRY, CTYPE_SPECIFIC_INQUIRY):
                return Reply(build_response(frame, RESPONSE_IMPLEMENTED))
            return Reply(build_response(frame, RESPONSE_NOT_IMPLEMENTED))

        if opcode in (OP_RECORD, OP_WIND):
            if ctype == CTYPE_CONTROL:
                return self._transport_control(frame, status, now, apply=True)
            if ctype == CTYPE_GENERAL_INQUIRY:
                return Reply(build_response(frame, RESPONSE_IMPLEMENTED))
            if ctype == CTYPE_SPECIFIC_INQUIRY:
                result = self._transport_control(frame, status, now, apply=False)
                code = result.response[0] & 0x0F if result.response else RESPONSE_NOT_IMPLEMENTED
                implemented = code != RESPONSE_NOT_IMPLEMENTED
                return Reply(build_response(frame, RESPONSE_IMPLEMENTED if implemented else RESPONSE_NOT_IMPLEMENTED))
            return Reply(build_response(frame, RESPONSE_NOT_IMPLEMENTED))

        # PLAY, LOAD MEDIUM, insert-record modes, vendor-dependent and every
        # other tape opcode: Equip-1 is a recorder without a tape.
        return Reply(build_response(frame, RESPONSE_NOT_IMPLEMENTED))

    def _transport_control(self, frame: AvcFrame, status: TargetStatus, now: float, *, apply: bool) -> Reply:
        mode = frame.operand(0)
        recording = self.effective_recording(status, now)
        if frame.opcode == OP_RECORD and mode == RECORD_RECORD:
            if recording:
                # "Already in that state" is ACCEPTED (AV/C 4.0).
                return Reply(build_response(frame, RESPONSE_ACCEPTED), note="already recording")
            if not status.can_record:
                return Reply(build_response(frame, RESPONSE_REJECTED), note="recorder not ready")
            if apply:
                self._set_intent(True, now)
            return Reply(build_response(frame, RESPONSE_ACCEPTED), action=ACTION_RECORD if apply else None)
        if (frame.opcode == OP_RECORD and mode == RECORD_PAUSE) or (frame.opcode == OP_WIND and mode == WIND_STOP):
            # Canon: pressing REC again stops the recorder "and returns to
            # record pause". Both end the capture; remember which idle state
            # the camera asked for so status polls echo it back.
            action = None
            if apply:
                self.idle_state = STATE_RECORD_PAUSE if frame.opcode == OP_RECORD else STATE_STOPPED
                if recording:
                    self._set_intent(False, now)
                    action = ACTION_STOP
            return Reply(build_response(frame, RESPONSE_ACCEPTED), action=action)
        if frame.opcode == OP_WIND and mode in WIND_OTHER_MODES:
            return Reply(build_response(frame, RESPONSE_REJECTED), note="no tape to wind")
        return Reply(build_response(frame, RESPONSE_NOT_IMPLEMENTED))


def _plug_signal_format(signal_mode: int) -> bytes:
    if signal_mode in HDV_SIGNAL_MODES:
        return PLUG_SIGNAL_FORMAT_MPEG_TS
    if (signal_mode & SIGNAL_MODE_STYPE_MASK) in DVCPRO_SIGNAL_STYPES:
        return bytes((0x80, signal_mode, 0x00, 0x00))
    return PLUG_SIGNAL_FORMAT_DV_50 if signal_mode & SIGNAL_MODE_50_HZ_BIT else PLUG_SIGNAL_FORMAT_DV_60
