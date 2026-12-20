#!/usr/bin/env bash
set -euo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }

root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root"

# 1. AV/C responder: every command the design table covers, bytes in -> bytes out.
PYTHONPATH=src python3 - <<'PY' || fail "AV/C tape recorder responder must answer the command table"
from equip1d import avc

CAMERA = 0xFFC1
LOCAL = 0xFFC0
IDLE = avc.TargetStatus(company_id=0x00D04B)
REC = avc.TargetStatus(recording=True, company_id=0x00D04B)


def run(target, frame, status=IDLE, now=0.0, source=CAMERA, broadcast=False):
    reply = target.handle(bytes.fromhex(frame), status=status, now=now, source_node=source, local_node=LOCAL, broadcast=broadcast)
    return (avc.format_frame(reply.response) if reply.response is not None else None), reply.action


t = avc.TapeRecorderTarget()
# Unit-level discovery.
assert run(t, "01 FF 30 FF FF FF FF FF") == ("0C FF 30 07 20 00 D0 4B", None)
assert run(t, "01 FF 31 07 FF FF FF FF") == ("0C FF 31 07 20 FF FF FF", None)
assert run(t, "01 FF 31 17 FF FF FF FF") == ("08 FF 31 17 FF FF FF FF", None)
assert run(t, "01 FF B2 7F") == ("0C FF B2 70", None)
assert run(t, "00 FF B2 70") == ("09 FF B2 70", None)
assert run(t, "00 FF B2 60") == ("0A FF B2 60", None)
assert run(t, "01 FF 02 00 FF FF FF FF") == ("0C FF 02 00 00 00 00 00", None)
assert run(t, "01 FF 19 00 FF FF FF FF") == ("0C FF 19 00 80 00 00 00", None)
assert run(t, "01 FF 19 00 FF FF FF FF", avc.TargetStatus(signal_mode=avc.SIGNAL_MODE_SD625_50)) == ("0C FF 19 00 80 80 00 00", None)
assert run(t, "01 FF 19 00 FF FF FF FF", avc.TargetStatus(signal_mode=avc.SIGNAL_MODE_HDV_60)) == ("0C FF 19 00 A0 00 00 00", None)
assert run(t, "00 FF 00 00 00 85 00 00")[0].startswith("08 "), "vendor-dependent must be NOT IMPLEMENTED"

# Transport state polls are truthful.
assert run(t, "01 20 D0 7F") == ("0C 20 C4 60", None)
assert run(t, "01 20 D0 7F", REC) == ("0C 20 C2 75", None)

# RECORD: answered ACCEPTED with a record action; the commanded state is
# reported while the daemon catches up, then the daemon's truth wins.
t = avc.TapeRecorderTarget()
assert run(t, "00 20 C2 75", now=10.0) == ("09 20 C2 75", "record")
assert run(t, "01 20 D0 7F", now=10.5) == ("0C 20 C2 75", None)
assert run(t, "00 20 C2 75", now=10.6) == ("09 20 C2 75", None), "already recording must be ACCEPTED without a second start"
assert run(t, "01 20 D0 7F", REC, now=11.0) == ("0C 20 C2 75", None)
# REC again on a Canon = record pause: stop, and report record pause.
assert run(t, "00 20 C2 7D", REC, now=20.0) == ("09 20 C2 7D", "stop")
assert run(t, "01 20 D0 7F", REC, now=20.2) == ("0C 20 C2 7D", None)
assert run(t, "01 20 D0 7F", IDLE, now=21.0) == ("0C 20 C2 7D", None)
assert run(t, "00 20 C2 7D", IDLE, now=22.0) == ("09 20 C2 7D", None), "pause while idle is ACCEPTED without action"
# WIND STOP also stops and the idle state becomes "stopped".
assert run(t, "00 20 C4 60", IDLE, now=23.0) == ("09 20 C4 60", None)
assert run(t, "01 20 D0 7F", IDLE, now=23.1) == ("0C 20 C4 60", None)
assert run(t, "00 20 C4 60", REC, now=24.0) == ("09 20 C4 60", "stop")
assert run(t, "00 20 C4 65", IDLE, now=30.0) == ("0A 20 C4 65", None)
assert run(t, "00 20 C4 45", IDLE, now=30.0) == ("0A 20 C4 45", None)

# A REC the daemon never honours is reported for the grace window only.
t = avc.TapeRecorderTarget()
assert run(t, "00 20 C2 75", now=0.0)[1] == "record"
assert run(t, "01 20 D0 7F", now=2.9)[0] == "0C 20 C2 75"
assert run(t, "01 20 D0 7F", now=3.1)[0] == "0C 20 C4 60"
assert run(t, "00 20 C2 75", now=4.0)[1] == "record"
t.intent_failed()
assert run(t, "01 20 D0 7F", now=4.1)[0] == "0C 20 C4 60", "a failed start must be reported as stopped at once"

# Not ready (storage full, USB mode...): REJECTED, no action.
assert run(avc.TapeRecorderTarget(), "00 20 C2 75", avc.TargetStatus(can_record=False)) == ("0A 20 C2 75", None)

# HDV streams use the same REC/STOP path.
hdv = avc.TargetStatus(stream_format="hdv", signal_mode=avc.signal_mode_for_stream("hdv", None))
t = avc.TapeRecorderTarget()
assert run(t, "00 20 C2 75", hdv) == ("09 20 C2 75", "record")
assert run(t, "01 20 79 FF", hdv) == ("0C 20 79 10", None)
assert avc.signal_mode_for_stream("hdv", True) == 0x90
assert avc.signal_mode_for_stream("dv", True) == 0x80
assert avc.signal_mode_for_stream("dv", False) == 0x00
assert avc.signal_mode_for_stream("unknown", None) == 0x00

# Input signal mode: status echoes the live stream until the camera sets one.
t = avc.TapeRecorderTarget()
assert run(t, "01 20 79 FF") == ("0C 20 79 00", None)
assert run(t, "00 20 79 9A") == ("09 20 79 9A", None)
assert run(t, "01 20 79 FF") == ("0C 20 79 9A", None)
assert run(t, "01 20 78 FF") == ("0C 20 78 9A", None)

# Things a tapeless recorder does not do.
for frame in ("00 20 C3 75", "00 20 C1 60", "00 20 C2 31", "00 20 C2 40", "00 20 00 00 00 85"):
    response, action = run(t, frame)
    assert response.startswith("08 "), (frame, response)
    assert action is None

# Inquiries never act.
t = avc.TapeRecorderTarget()
assert run(t, "04 20 C2 75") == ("0C 20 C2 75", None)
assert run(t, "02 20 C2 75") == ("0C 20 C2 75", None)
assert run(t, "02 20 C4 60") == ("0C 20 C4 60", None)
assert run(t, "04 20 C3 75") == ("08 20 C3 75", None)
assert run(t, "02 20 C2 31") == ("08 20 C2 31", None)
assert run(t, "04 FF 30 FF FF FF FF FF")[0].startswith("0C ")
assert run(t, "01 20 D0 7F") == ("0C 20 C4 60", None), "inquiry must not change transport state"

# Frames that get no response at all.
assert run(t, "05 20 D0 7F") == (None, None), "reserved ctype"
assert run(t, "09 20 D0 7F") == (None, None), "a response code in the command register"
assert run(t, "11 20 D0 7F") == (None, None), "CTS != 0 is not AV/C"
assert run(t, "01 20") == (None, None), "short frame"
assert run(t, "01 38 D0 7F") == ("08 38 D0 7F", None), "unknown subunit"
assert run(t, "01 38 D0 7F", broadcast=True) == (None, None), "broadcast NOT IMPLEMENTED is silent"
assert run(t, "01 FF 30 FF FF FF FF FF", broadcast=True)[0].startswith("0C "), "broadcast UNIT INFO still answered"

# Our own process (dvgrab/dvcont discovery) must not see a tape recorder.
assert run(t, "01 FF 31 07 FF FF FF FF", source=LOCAL) == ("08 FF 31 07 FF FF FF FF", None)
assert run(t, "00 20 C2 75", source=LOCAL) == ("08 20 C2 75", None)
allow = avc.TapeRecorderTarget(allow_local=True)
assert run(allow, "01 FF 31 07 FF FF FF FF", source=LOCAL) == ("0C FF 31 07 20 FF FF FF", None)

# NOTIFY TRANSPORT STATE: INTERIM now, one CHANGED on the next change.
t = avc.TapeRecorderTarget()
assert run(t, "03 20 D0 7F") == ("0F 20 C4 60", None)
assert t.poll_notifications(IDLE, 1.0) == []
changed = t.poll_notifications(REC, 2.0)
assert [(node, avc.format_frame(data)) for node, data in changed] == [(CAMERA, "0D 20 C2 75")], changed
assert t.poll_notifications(IDLE, 3.0) == [], "a notification fires once"
assert run(t, "03 20 D0 7F", REC)[0] == "0F 20 C2 75"
t.bus_reset()
assert t.poll_notifications(IDLE, 4.0) == [], "bus reset drops notifications"
assert run(t, "03 20 C2 75")[0].startswith("08 "), "NOTIFY of RECORD is not implemented"
PY

# 2. libavc1394 compatibility: decode our answers the way dvgrab/dvcont do.
PYTHONPATH=src python3 - <<'PY' || fail "AV/C answers must decode like libavc1394 expects"
from equip1d import avc

AVC1394_SUBUNIT_TYPE_VCR = 4


def subunit_info_table(target, source):
    table = []
    for page in range(8):
        request = bytes((0x01, 0xFF, 0x31, (page << 4) | 0x07, 0xFF, 0xFF, 0xFF, 0xFF))
        reply = target.handle(request, status=avc.TargetStatus(), now=0.0, source_node=source, local_node=0xFFC0)
        assert reply.response is not None and len(reply.response) == 8
        table.append(int.from_bytes(reply.response[4:8], "big"))  # avc1394_subunit_info: response[1]
    return table


def avc1394_check_subunit_type(table, subunit_type):
    for quadlet in table:
        for j in range(3, -1, -1):
            entry = (quadlet >> (j * 8)) & 0xFF
            if entry == 0xFF:
                continue
            if entry >> 3 == subunit_type:
                return 1
    return 0


def avc1394_vcr_decode_status(response):
    resp2 = response & 0x0000FF00
    resp3 = response & 0x000000FF
    if response == 0:
        return "OK"
    if resp2 == 0xC200:
        return "Recording Paused" if resp3 == 0x7D else "Recording"
    if resp2 == 0xC400:
        return "Winding stopped" if resp3 == 0x60 else "Winding"
    return "Unknown"


def status_word(target, status):
    reply = target.handle(bytes.fromhex("01 20 D0 7F"), status=status, now=100.0, source_node=0xFFC1, local_node=0xFFC0)
    return int.from_bytes(reply.response[:4], "big")


target = avc.TapeRecorderTarget()
assert avc1394_check_subunit_type(subunit_info_table(target, 0xFFC1), AVC1394_SUBUNIT_TYPE_VCR) == 1, "camera must see a VCR"
assert avc1394_check_subunit_type(subunit_info_table(target, 0xFFC0), AVC1394_SUBUNIT_TYPE_VCR) == 0, "dvgrab must skip the local node"
assert avc1394_vcr_decode_status(status_word(target, avc.TargetStatus(recording=True))) == "Recording"
assert avc1394_vcr_decode_status(status_word(target, avc.TargetStatus())) == "Winding stopped"
target.handle(bytes.fromhex("00 20 C2 7D"), status=avc.TargetStatus(), now=100.0, source_node=0xFFC1, local_node=0xFFC0)
assert avc1394_vcr_decode_status(status_word(target, avc.TargetStatus())) == "Recording Paused"
PY

# 3. firewire-cdev ABI: ioctl numbers, struct sizes, events, ioctl plumbing.
PYTHONPATH=src python3 - <<'PY' || fail "firewire-cdev ABI encoding must match include/uapi/linux/firewire-cdev.h"
import ctypes
import struct

from equip1d import fwcdev

assert fwcdev.FW_CDEV_IOC_GET_INFO == 0xC0282300
assert fwcdev.FW_CDEV_IOC_SEND_REQUEST == 0x40282301
assert fwcdev.FW_CDEV_IOC_ALLOCATE == 0xC0202302
assert fwcdev.FW_CDEV_IOC_DEALLOCATE == 0x40042303
assert fwcdev.FW_CDEV_IOC_SEND_RESPONSE == 0x40182304
assert fwcdev.FW_CDEV_IOC_ADD_DESCRIPTOR == 0xC0182306
assert fwcdev.FW_CDEV_IOC_REMOVE_DESCRIPTOR == 0x40042307
sizes = {
    "GET_INFO": 40, "SEND_REQUEST": 40, "ALLOCATE": 32, "SEND_RESPONSE": 24, "ADD_DESCRIPTOR": 24,
    "EVENT_REQUEST2_STRUCT": 48, "EVENT_BUS_RESET_STRUCT": 36, "EVENT_RESPONSE_STRUCT": 20,
}
for name, size in sizes.items():
    assert getattr(fwcdev, name).size == size, (name, getattr(fwcdev, name).size)
assert fwcdev.FCP_COMMAND_OFFSET == 0xFFFFF0000B00
assert fwcdev.FCP_RESPONSE_OFFSET == 0xFFFFF0000D00
assert fwcdev.write_tcode(4) == fwcdev.TCODE_WRITE_QUADLET_REQUEST
assert fwcdev.write_tcode(8) == fwcdev.TCODE_WRITE_BLOCK_REQUEST

payload = bytes.fromhex("0020D07F")
blob = struct.pack("=QIIQIIIIII", 0xABC, 6, 0, fwcdev.FCP_COMMAND_OFFSET, 0xFFC1, 0xFFC0, 0, 7, 42, len(payload)) + payload
event = fwcdev.parse_event(blob)
assert isinstance(event, fwcdev.RequestEvent)
assert (event.closure, event.tcode, event.offset, event.source_node_id, event.destination_node_id, event.generation, event.handle) == (
    0xABC, 0, fwcdev.FCP_COMMAND_OFFSET, 0xFFC1, 0xFFC0, 7, 42)
assert event.data == payload, "FCP payload stays in wire byte order"

reset = struct.pack("=QIIIIIII", 0, 0, 0xFFC1, 0xFFC0, 0xFFC0, 0xFFC0, 0xFFC0, 9)
for padded in (reset, reset + b"\0" * 4):
    event = fwcdev.parse_event(padded)
    assert isinstance(event, fwcdev.BusResetEvent)
    assert (event.node_id, event.local_node_id, event.generation) == (0xFFC1, 0xFFC0, 9)

response = fwcdev.parse_event(struct.pack("=QIII", 5, 1, fwcdev.RCODE_GENERATION, 0))
assert isinstance(response, fwcdev.ResponseEvent) and response.rcode == 0x13
assert isinstance(fwcdev.parse_event(struct.pack("=QI", 0, 3) + b"\0" * 12), fwcdev.UnknownEvent)

# Drive FwCdevDevice against a fake ioctl that behaves like the kernel:
# it reads our pointers and writes results back through them.
calls = []


def fake_ioctl(fd, request, arg, mutate=False):
    calls.append((request, bytes(arg)))
    if request == fwcdev.FW_CDEV_IOC_GET_INFO:
        version, rom_length, rom, bus_reset, closure, card = fwcdev.GET_INFO.unpack(bytes(arg))
        assert version == 4 and bus_reset != 0
        info = struct.pack("=QIIIIIII", closure, 0, 0xFFC0, 0xFFC0, 0xFFC0, 0xFFC0, 0xFFC0, 3)
        ctypes.memmove(bus_reset, info, len(info))
        arg[:] = fwcdev.GET_INFO.pack(5, 0, rom, bus_reset, closure, 0)
    elif request == fwcdev.FW_CDEV_IOC_ALLOCATE:
        offset, closure, length, handle, region_end = fwcdev.ALLOCATE.unpack(bytes(arg))
        assert (offset, length, region_end) == (0xFFFFF0000B00, 0x200, 0xFFFFF0000D00)
        arg[:] = fwcdev.ALLOCATE.pack(offset, closure, length, 77, region_end)
    elif request == fwcdev.FW_CDEV_IOC_ADD_DESCRIPTOR:
        immediate, key, data, length, handle = fwcdev.ADD_DESCRIPTOR.unpack(bytes(arg))
        assert (immediate, key, length) == (0, 0xD1000000, 3)
        assert list(struct.unpack("=3I", ctypes.string_at(data, 12))) == [0x00020000, 0x1200A02D, 0x13010001]
        arg[:] = fwcdev.ADD_DESCRIPTOR.pack(immediate, key, data, length, 88)
    elif request == fwcdev.FW_CDEV_IOC_SEND_REQUEST:
        tcode, length, offset, closure, data, generation = fwcdev.SEND_REQUEST.unpack(bytes(arg))
        calls[-1] = ("send", tcode, length, offset, ctypes.string_at(data, length), generation)
    elif request == fwcdev.FW_CDEV_IOC_SEND_RESPONSE:
        rcode, length, data, handle = fwcdev.SEND_RESPONSE.unpack(bytes(arg))
        calls[-1] = ("release", rcode, length, handle)
    return 0


fwcdev.fcntl.ioctl = fake_ioctl
device = fwcdev.FwCdevDevice("/dev/fw0", fd=-1)
device.get_info()
assert device.is_local and device.generation == 3
assert device.allocate_fcp_command() == 77
assert device.add_descriptor(fwcdev.avc_unit_directory()) == 88
device.send_write(fwcdev.FCP_RESPONSE_OFFSET, bytes.fromhex("0C20C460"), 3)
assert calls[-1] == ("send", 0, 4, 0xFFFFF0000D00, bytes.fromhex("0C20C460"), 3), calls[-1]
device.send_write(fwcdev.FCP_RESPONSE_OFFSET, bytes.fromhex("0CFF3107 20FFFFFF"), 3)
assert calls[-1][:3] == ("send", 1, 8), calls[-1]
device.release_request(42)
assert calls[-1] == ("release", 0, 0, 42)
PY

# 4. Config ROM: emulate the kernel's generate_config_rom with our descriptor
#    and parse it back the way librom1394 does.
PYTHONPATH=src python3 - <<'PY' || fail "config ROM unit directory must advertise an AV/C unit"
import struct

from equip1d import fwcdev

descriptor = fwcdev.avc_unit_directory()
# fw_core_add_descriptor: block lengths must add up to the descriptor length.
i = 0
while i < len(descriptor):
    i += (descriptor[i] >> 16) + 1
assert i == len(descriptor)
assert fwcdev.block_with_crc(descriptor)[0] == 0x0002DD9E, hex(fwcdev.block_with_crc(descriptor)[0])
# CRC-16/ITU-T reference value ("123456789" -> 0x31C3).
assert fwcdev.crc16_itu_t(b"123456789") == 0x31C3

guid = 0x0011063300AABBCC
rom = [0] * 7
rom[0] = (4 << 24) | (4 << 16)
rom[1] = 0x31333934
rom[2] = 0xF000A002
rom[3] = guid >> 32
rom[4] = guid & 0xFFFFFFFF
rom[6] = 0x0C0083C0
i, j = 7, 7 + 1
rom.append(fwcdev.KEY_UNIT_DIRECTORY | (j - i))
i += 1
rom[5] = (i - 5 - 1) << 16
rom.extend(descriptor)
k = 0
while k < len(rom):
    length = (rom[k] >> 16) & 0xFF
    rom[k : k + 1 + length] = fwcdev.block_with_crc(rom[k : k + 1 + length])
    k += length + 1
assert len(rom) <= 256

wire = b"".join(struct.pack(">I", q) for q in rom)
quad = lambda n: struct.unpack_from(">I", wire, n * 4)[0]
root = 5
root_length = quad(root) >> 16
unit = None
for n in range(root + 1, root + 1 + root_length):
    entry = quad(n)
    if entry >> 24 == 0xD1:
        unit = n + (entry & 0xFFFFFF)
assert unit is not None
values = {quad(n) >> 24: quad(n) & 0xFFFFFF for n in range(unit + 1, unit + 1 + (quad(unit) >> 16))}
assert values[0x12] == 0xA02D and values[0x13] == 0x010001
# rom1394_get_node_type: AV/C when spec_id 0xA02D and sw_version & 0x010000.
assert values[0x12] == 0xA02D and values[0x13] & 0x010000 and values[0x13] != 0x100
# Every block's CRC checks out.
for start in (0, root, unit):
    length = (quad(start) >> 16) & 0xFF
    assert quad(start) & 0xFFFF == fwcdev.crc16_itu_t(wire[(start + 1) * 4 : (start + 1 + length) * 4])
PY

# Shared fakes for sections 5-7: a scripted /dev/fw* backend on a simulated
# bus. Like the kernel, adding or removing the config ROM unit only schedules
# a bus reset; it is delivered later (from backend.wait) as a BUS_RESET event
# with a new generation to every open client.
fakes="$(mktemp -d)"
trap 'rm -rf "$fakes"' EXIT
cat > "$fakes/fwfakes.py" <<'PY'
import struct
import time

from equip1d import avc, fwcdev

LOCAL_NODE = 0xFFC0


class FakeBus:
    def __init__(self, generation=0):
        self.generation = generation
        self.devices = []
        self.pending = 0
        self.delay_waits = 0  # backend.wait calls before a pending reset lands
        self.hold = False  # never deliver (a reset the kernel keeps deferring)
        self.resets = []

    def schedule_reset(self, reason):
        self.pending += 1
        self.resets.append(("scheduled", reason))

    def tick(self):
        if not self.pending or self.hold:
            return
        if self.delay_waits > 0:
            self.delay_waits -= 1
            return
        self.pending = 0
        self.reset_now()

    def reset_now(self):
        self.generation += 1
        self.resets.append(("reset", self.generation))
        for device in self.devices:
            if not device.closed:
                device.events.append(fwcdev.BusResetEvent(0, device.own_node, LOCAL_NODE, LOCAL_NODE, LOCAL_NODE, LOCAL_NODE, self.generation))


class FakeDevice:
    def __init__(self, bus, path, node_id, log=None):
        self.bus, self.path, self.own_node = bus, path, node_id
        self.node_id, self.local_node_id, self.generation = node_id, LOCAL_NODE, bus.generation
        self.events, self.sent, self.released, self.closed = [], [], [], True
        self.log = log if log is not None else []
        self.descriptor = False
        bus.devices.append(self)

    @property
    def is_local(self):
        return self.node_id == self.local_node_id

    @property
    def name(self):
        return self.path.rsplit("/", 1)[-1]

    def fileno(self):
        return id(self)

    def get_info(self):
        self.generation = self.bus.generation
        return None

    def apply_bus_reset(self, event):
        self.node_id, self.local_node_id, self.generation = event.node_id, event.local_node_id, event.generation

    def allocate_fcp_command(self):
        self.log.append(("allocate", self.path))
        return 1

    def add_descriptor(self, quadlets):
        self.log.append(("descriptor", self.path, list(quadlets)))
        self.descriptor = True
        self.bus.schedule_reset("add " + self.path)
        return 2

    def send_write(self, offset, payload, generation):
        self.sent.append((offset, avc.format_frame(payload), generation))

    def release_request(self, handle):
        self.released.append(handle)

    def read_event(self):
        return self.events.pop(0) if self.events else None

    def close(self):
        if self.descriptor:
            self.descriptor = False
            self.bus.schedule_reset("remove " + self.path)
        self.closed = True


class FakeBackend:
    def __init__(self, bus, devices):
        self.bus = bus
        self.devices = {device.path: device for device in devices}
        self.open_errors = {}
        self.wait_error = None

    def device_paths(self):
        return sorted(self.devices)

    def open(self, path):
        if path in self.open_errors:
            raise self.open_errors[path]
        device = self.devices[path]
        device.closed = False
        device.generation = self.bus.generation  # GET_INFO in FwCdevDevice.open
        return device

    def guid(self, device):
        return {"fw0": 0x0011063300AABBCC, "fw1": 0x0000850000123456}.get(device.name)

    def wait(self, devices, timeout):
        if self.wait_error is not None:
            error, self.wait_error = self.wait_error, None
            raise error
        self.bus.tick()
        ready = [device for device in devices if device.events]
        if not ready and timeout:
            time.sleep(min(timeout, 0.01))
        return ready


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


def request(frame, source=0xFFC1, generation=1, handle=1, destination=LOCAL_NODE):
    payload = bytes.fromhex(frame)
    blob = struct.pack("=QIIQIIIIII", 0, 6, fwcdev.write_tcode(len(payload)), fwcdev.FCP_COMMAND_OFFSET, source, destination, 0, generation, handle, len(payload))
    return fwcdev.parse_event(blob + payload)


def wait_until(condition, timeout=3.0, message="condition"):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {message}")
        time.sleep(0.01)
PY

# 5. Listener loop against the scripted /dev/fw* backend.
PYTHONPATH="src:$fakes" python3 - <<'PY' || fail "camera REC trigger loop must ack, respond and dispatch correctly"
import threading
import time

from equip1d import avc, fwcdev
from equip1d.camera_trigger import CameraRecTrigger
from fwfakes import Clock, FakeBackend, FakeBus, FakeDevice, request, wait_until

log = []
bus = FakeBus(generation=4)
local = FakeDevice(bus, "/dev/fw0", 0xFFC0, log)
camera = FakeDevice(bus, "/dev/fw1", 0xFFC1, log)
backend = FakeBackend(bus, [local, camera])
commands = []


def on_command(action):
    # The AV/C response must already be on its way when the daemon is asked
    # to act (start_recording can take seconds).
    commands.append((action, list(camera.sent)))


clock = Clock()
trigger = CameraRecTrigger(on_command, backend=backend, clock=clock, allow_local=False)
trigger._try_setup(force=True)
assert log == [("allocate", "/dev/fw0"), ("descriptor", "/dev/fw0", [0x00020000, 0x1200A02D, 0x13010001])], log
assert bus.resets == [("scheduled", "add /dev/fw0"), ("reset", 5)], bus.resets
assert local.generation == 5, "setup must return only after the descriptor's bus reset"
snap = trigger.snapshot()
assert snap.active and snap.status == "listening", snap

# Status poll from the camera: released, answered on the camera's fd.
local.events.append(request("01 20 D0 7F", generation=5, handle=11))
trigger.step(0)
assert local.released == [11]
assert camera.sent == [(0xFFFFF0000D00, "0C 20 C4 60", 5)], camera.sent

# UNIT INFO carries the OUI of the local controller's GUID as company_ID.
local.events.append(request("01 FF 30 FF FF FF FF FF", generation=5, handle=12))
trigger.step(0)
assert camera.sent[-1] == (0xFFFFF0000D00, "0C FF 30 07 20 00 11 06", 5), camera.sent[-1]

# RECORD: ACCEPTED is sent first, then the daemon is told.
camera.sent.clear()
local.events.append(request("00 20 C2 75", generation=5, handle=13))
trigger.step(0)
assert commands == [("record", [(0xFFFFF0000D00, "09 20 C2 75", 5)])], commands
assert trigger.snapshot().last_command == "record"
assert trigger.snapshot().controller == "0x0000850000123456"
assert trigger.snapshot().reported_state == "recording"

# The daemon confirms; NOTIFY then fires CHANGED when recording stops.
trigger.update_status(avc.TargetStatus(recording=True))
local.events.append(request("03 20 D0 7F", generation=5, handle=14))
trigger.step(0)
assert camera.sent[-1] == (0xFFFFF0000D00, "0F 20 C2 75", 5)
trigger.update_status(avc.TargetStatus(recording=False))
trigger.step(0)
assert camera.sent[-1] == (0xFFFFF0000D00, "0D 20 C4 60", 5), camera.sent[-1]

# dvgrab's own discovery query arrives from the local node: refused locally.
local.events.append(request("01 FF 31 07 FF FF FF FF", source=0xFFC0, generation=5, handle=15))
trigger.step(0)
assert local.sent == [(0xFFFFF0000D00, "08 FF 31 07 FF FF FF FF", 5)], local.sent

# Bus reset to generation 6; a late generation-5 request is dropped (but released).
bus.reset_now()
trigger.step(0)
assert local.generation == 6 and camera.generation == 6
before = list(camera.sent)
local.events.append(request("01 20 D0 7F", generation=5, handle=16))
trigger.step(0)
assert local.released[-1] == 16 and camera.sent == before, "stale generation must not be answered"
local.events.append(request("01 20 D0 7F", generation=6, handle=17))
trigger.step(0)
assert camera.sent[-1] == (0xFFFFF0000D00, "0C 20 C4 60", 6)

# A controller that appeared after the last scan is found on demand.
late = FakeDevice(bus, "/dev/fw2", 0xFFC2, log)
backend.devices[late.path] = late
local.events.append(request("01 20 D0 7F", source=0xFFC2, generation=6, handle=18))
trigger.step(0)
assert late.sent == [(0xFFFFF0000D00, "0C 20 C4 60", 6)], late.sent


# A failing daemon callback reports the truth (stopped) right away.
def broken(action):
    raise RuntimeError("no loop")


trigger.on_command = broken
local.events.append(request("00 20 C2 75", generation=6, handle=19))
trigger.step(0)
assert trigger.snapshot().reported_state == "stopped"
assert "no loop" in (trigger.snapshot().error or "")
trigger.on_command = on_command

# Frames are kept for bring-up.
assert any("rx 0xFFC1 00 20 C2 75" in line for line in trigger.snapshot().frames)

# Stopping closes every fd, which removes the unit directory, and returns
# only after that bus reset (watched on a fresh client of the local node).
bus.delay_waits = 3
trigger.stop()
assert local.closed and camera.closed and late.closed
assert bus.resets[-2:] == [("scheduled", "remove /dev/fw0"), ("reset", 7)], bus.resets
assert not trigger.snapshot().active

# Never advertise (bus reset) while recording; never without a local node.
log.clear()
bus = FakeBus()
waiting = CameraRecTrigger(on_command, backend=FakeBackend(bus, [FakeDevice(bus, "/dev/fw0", 0xFFC0, log)]), clock=clock)
waiting.update_status(avc.TargetStatus(recording=True))
waiting._try_setup(force=True)
assert log == [] and waiting.snapshot().status == "waiting"
nolocal = CameraRecTrigger(on_command, backend=FakeBackend(bus, [FakeDevice(bus, "/dev/fw1", 0xFFC1, log)]), clock=clock)
nolocal._try_setup(force=True)
assert log == [] and nolocal.snapshot().status == "error"
assert nolocal.snapshot().error == "no local FireWire node (/dev/fw*)"

# An fd that cannot be opened is named, not reported as a missing node.
bus = FakeBus()
denied = FakeBackend(bus, [FakeDevice(bus, "/dev/fw0", 0xFFC0, log), FakeDevice(bus, "/dev/fw1", 0xFFC1, log)])
denied.open_errors["/dev/fw0"] = PermissionError(13, "Permission denied")
noaccess = CameraRecTrigger(on_command, backend=denied, clock=clock)
noaccess._try_setup(force=True)
snap = noaccess.snapshot()
assert snap.status == "error" and snap.error == "cannot open /dev/fw0: Permission denied", snap
assert log == []

# A bus reset the kernel never runs: setup gives up waiting after the timeout.
bus = FakeBus()
bus.hold = True
stuck_local = FakeDevice(bus, "/dev/fw0", 0xFFC0, log)
stuck = CameraRecTrigger(on_command, backend=FakeBackend(bus, [stuck_local]), clock=clock)
stuck.reset_timeout = 0.2
started = time.monotonic()
stuck._try_setup(force=True)
assert 0.2 <= time.monotonic() - started < 2.0
assert stuck.snapshot().active, "a missing reset is logged, not fatal"
stuck.stop()
assert stuck_local.closed

# The real thread: start() advertises synchronously and returns after the
# (delayed) bus reset; the thread answers; stop() joins it and closes the fds.
log.clear()
bus = FakeBus(generation=0)
bus.delay_waits = 5
local = FakeDevice(bus, "/dev/fw0", 0xFFC0, log)
camera = FakeDevice(bus, "/dev/fw1", 0xFFC1, log)
backend = FakeBackend(bus, [local, camera])
threaded = CameraRecTrigger(lambda action: None, backend=backend, clock=clock)
assert threaded.start() is True
assert log[0][0] == "allocate" and log[1][0] == "descriptor", "unit must be advertised before start() returns"
assert ("reset", 1) in bus.resets and local.generation == 1, "start() must return after the descriptor's bus reset"
assert any(thread.name == "fw-avc-target" for thread in threading.enumerate())
local.events.append(request("01 20 D0 7F", generation=1, handle=1))
wait_until(lambda: camera.sent, message="threaded answer")
assert camera.sent == [(0xFFFFF0000D00, "0C 20 C4 60", 1)], camera.sent

# An unexpected error in the loop while recording keeps the local fd (no bus
# reset mid-recording) and only drops the remote fds, which are reopened.
threaded.update_status(avc.TargetStatus(recording=True))
backend.wait_error = RuntimeError("boom")
wait_until(lambda: "boom" in (threaded.snapshot().error or ""), message="loop error")
assert not local.closed and threaded.snapshot().active, "the loop error must not remove the unit"
assert threaded.running
clock.now += 10  # next rescan reopens the camera
camera.sent.clear()
local.events.append(request("01 20 D0 7F", generation=1, handle=2))
wait_until(lambda: camera.sent, message="answer after loop error")
assert camera.sent == [(0xFFFFF0000D00, "0C 20 C2 75", 1)], camera.sent
assert bus.resets == [("scheduled", "add /dev/fw0"), ("reset", 1)], bus.resets

# The listener never sets itself up again; the daemon's retry_setup does.
threaded.update_status(avc.TargetStatus(recording=False))
# The local fd dies (controller gone): reads fail with ENODEV.
local.read_event = lambda: (_ for _ in ()).throw(OSError(19, "No such device"))
local.events.append(request("01 20 D0 7F", generation=1, handle=3))
wait_until(lambda: threaded.snapshot().status == "error", message="local node lost")
del local.read_event
assert threaded.snapshot().status == "error" and not threaded.snapshot().active
log.clear()
time.sleep(0.1)
assert log == [], "the listener thread must not re-advertise on its own"
assert threaded.needs_setup
assert threaded.retry_setup() is True
assert log[0][0] == "allocate" and log[1][0] == "descriptor"
assert not threaded.needs_setup
threaded.stop()
assert not threaded.running and local.closed
PY

# 6. Daemon wiring: default off, persisted, refuses to toggle mid-recording,
#    reports a failed camera REC.
PYTHONPATH=src python3 - <<'PY' || fail "daemon must expose and persist the camera REC trigger setting"
import asyncio
import os
import tempfile
from pathlib import Path

os.environ.pop("EQUIP1_CAMERA_REC_TRIGGER", None)
os.environ["EQUIP1_DAEMON_DEBUG_LOG"] = os.path.join(tempfile.gettempdir(), "equip1-camera-trigger-test.log")

from equip1d.models import DaemonState
from equip1d.service import CommandError, Equip1Daemon
from equip1d.settings import CAMERA_REC_TRIGGER_DEFAULT, Equip1Settings

assert CAMERA_REC_TRIGGER_DEFAULT is False

with tempfile.TemporaryDirectory() as tmp:
    ini = Path(tmp) / "equip-1.ini"
    settings = Equip1Settings(ini)
    assert settings.load_camera_rec_trigger() is False
    settings.save_camera_rec_trigger(True)
    assert settings.load_camera_rec_trigger() is True
    os.environ["EQUIP1_CAMERA_REC_TRIGGER"] = "0"
    assert settings.load_camera_rec_trigger() is False
    del os.environ["EQUIP1_CAMERA_REC_TRIGGER"]
    settings.save_camera_rec_trigger(False)

    daemon = Equip1Daemon(capture_dir=tmp, settings=settings)
    assert daemon.camera_rec_trigger is False

    class StubTrigger:
        def __init__(self):
            self.running = False
            self.failed = []
            self.statuses = []

        def start(self):
            self.running = True
            return True

        def stop(self):
            self.running = False

        def update_status(self, status):
            self.statuses.append(status)

        def intent_failed(self, message):
            self.failed.append(message)

        def snapshot(self):
            from equip1d.camera_trigger import TriggerSnapshot
            return TriggerSnapshot(active=self.running, status="listening" if self.running else "off")

    stub = StubTrigger()
    daemon.camera_trigger = stub

    async def main():
        state = await daemon.snapshot()
        assert state["settings"]["camera_rec_trigger"] is False
        assert state["camera_trigger"]["enabled"] is False and state["camera_trigger"]["status"] == "off"
        assert stub.statuses and stub.statuses[-1].recording is False

        state = await daemon.set_camera_rec_trigger(True)
        assert stub.running and state["camera_trigger"]["active"] is True
        assert Equip1Settings(ini).load_camera_rec_trigger() is True

        daemon.recorder.state.active = True
        daemon.recorder.poll = lambda: None
        try:
            await daemon.set_camera_rec_trigger(False)
        except CommandError as exc:
            assert "Stop recording" in str(exc)
        else:
            raise AssertionError("toggling while recording must be refused")
        assert stub.running
        daemon.recorder.state.active = False

        async def refuse():
            raise CommandError("Storage full")
        daemon.start_recording = refuse
        await daemon._camera_trigger_command("record")
        assert stub.failed and "Storage full" in stub.failed[-1]

        state = await daemon.set_camera_rec_trigger(False)
        assert not stub.running and state["camera_trigger"]["enabled"] is False

    asyncio.run(main())

assert "camera_trigger" in DaemonState.__dataclass_fields__
PY

# 7. Daemon wiring end to end: the real CameraRecTrigger on the fake bus,
#    with only the recorder, camera probe, storage and dvgrab stubbed.
PYTHONPATH="src:$fakes" python3 - <<'PY' || fail "camera REC/STOP must reach the daemon recorder and polls must report its real state"
import asyncio
import os
import tempfile
import time
from pathlib import Path

os.environ.pop("EQUIP1_CAMERA_REC_TRIGGER", None)
os.environ["EQUIP1_DAEMON_DEBUG_LOG"] = os.path.join(tempfile.gettempdir(), "equip1-camera-trigger-test.log")

from equip1d.camera import CameraProbe
from equip1d.camera_trigger import CameraRecTrigger
from equip1d.recorder import RecorderProcessState
from equip1d.service import Equip1Daemon
from equip1d.settings import Equip1Settings
from equip1d.storage import StorageSnapshot
from fwfakes import Clock, FakeBackend, FakeBus, FakeDevice, request

events = []


class StubRecorder:
    def __init__(self, bus, local):
        self.state = RecorderProcessState()
        self.bus, self.local = bus, local

    def start(self, **kwargs):
        events.append(("start", kwargs["extension"], len(self.bus.resets)))
        self.state = RecorderProcessState(active=True, filename="clip" + kwargs["extension"], started_at_monotonic=time.monotonic())
        return self.state

    def stop(self, timeout=2.0):
        events.append(("stop", self.local.closed))
        self.state = RecorderProcessState()
        return self.state

    def poll(self):
        return None

    def elapsed_seconds(self):
        return 0


async def noop(*args, **kwargs):
    return None


def make_daemon(tmp, devices_for):
    settings = Equip1Settings(Path(tmp) / "equip-1.ini")
    settings.save_camera_rec_trigger(True)
    daemon = Equip1Daemon(capture_dir=tmp, settings=settings)
    assert daemon.camera_rec_trigger is True
    bus = FakeBus(generation=0)
    devices = devices_for(bus)
    backend = FakeBackend(bus, devices)
    clock = Clock()
    daemon.camera_trigger = CameraRecTrigger(daemon._on_camera_trigger_command, backend=backend, clock=clock)
    daemon.camera.probe = lambda: CameraProbe(connected=True, device="/dev/fw1", name="Canon XH A1S")
    daemon.free_minutes = 120
    daemon.storage.snapshot = lambda: StorageSnapshot(
        capture_dir=tmp, total_bytes=1 << 40, used_bytes=0, free_bytes=1 << 40,
        recording_minutes_available=daemon.free_minutes,
    )
    daemon._storage_snapshot_ttl = -1
    # dvgrab: a live HDV stream at 25 frames/s.
    daemon.dv.ensure_running = noop
    daemon.dv.stop = noop
    daemon.dv._stream_format = "hdv"
    daemon.dv._hdv_fifty_hz = True
    daemon.preview.stop = noop
    daemon._finalize_recording = noop
    local = backend.devices["/dev/fw0"] if "/dev/fw0" in backend.devices else None
    daemon.recorder = StubRecorder(bus, local)
    return daemon, bus, backend, clock


async def until(condition, message, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {message}")
        await asyncio.sleep(0.01)


def last_answer(device):
    return device.sent[-1][1] if device.sent else None


async def ask(local, camera, frame, handle):
    count = len(camera.sent)
    local.events.append(request(frame, generation=local.generation, handle=handle))
    await until(lambda: len(camera.sent) > count, f"answer to {frame}")
    return last_answer(camera)


with tempfile.TemporaryDirectory() as tmp:
    holder = {}

    def devices(bus):
        holder["local"] = FakeDevice(bus, "/dev/fw0", 0xFFC0)
        holder["camera"] = FakeDevice(bus, "/dev/fw1", 0xFFC1)
        return [holder["local"], holder["camera"]]

    daemon, bus, backend, clock = make_daemon(tmp, devices)
    local, camera = holder["local"], holder["camera"]

    async def main():
        # Boot: start_monitor advertises the unit (setting on) and returns
        # only after its bus reset, before the monitor loop can spawn dvgrab.
        # A UI REC pressed meanwhile waits for that reset (daemon lock).
        bus.delay_waits = 30

        async def ui_rec():
            await asyncio.sleep(0.05)
            await daemon.start_recording()

        await asyncio.gather(daemon.start_monitor(), ui_rec())
        assert daemon.camera_trigger.running
        assert bus.resets == [("scheduled", "add /dev/fw0"), ("reset", 1)], bus.resets
        assert events == [("start", ".m2t", 2)], "a recording must not start before the descriptor's bus reset"
        await daemon.stop_monitor()
        await daemon.stop_recording()
        state = await daemon.snapshot()
        assert state["camera_trigger"]["enabled"] and state["camera_trigger"]["active"], state["camera_trigger"]
        assert state["camera_trigger"]["status"] == "listening"

        # 50 Hz HDV is answered with the 50 Hz HDV signal mode.
        assert await ask(local, camera, "01 20 79 FF", 1) == "0C 20 79 90"

        # A recording started from the UI: polls report it (no camera intent).
        await daemon.start_recording()
        await daemon.snapshot()
        assert await ask(local, camera, "01 20 D0 7F", 2) == "0C 20 C2 75"
        await daemon.stop_recording()
        assert await ask(local, camera, "01 20 D0 7F", 3) == "0C 20 C4 60"

        # Camera REC: ACCEPTED, then start_recording runs on the daemon loop.
        events.clear()
        assert await ask(local, camera, "00 20 C2 75", 4) == "09 20 C2 75"
        await until(lambda: daemon.recorder.state.active, "camera REC to start the recorder")
        assert events == [("start", ".m2t", 2)], events
        state = await daemon.snapshot()
        assert state["recording"]["active"] and state["camera_trigger"]["last_command"] == "record"
        assert state["camera_trigger"]["reported_state"] == "recording"
        assert await ask(local, camera, "01 20 D0 7F", 5) == "0C 20 C2 75"

        # Camera REC again (record pause): stop_recording runs.
        assert await ask(local, camera, "00 20 C2 7D", 6) == "09 20 C2 7D"
        await until(lambda: not daemon.recorder.state.active, "camera STOP to stop the recorder")
        await daemon.snapshot()
        assert await ask(local, camera, "01 20 D0 7F", 7) == "0C 20 C2 7D"

        # Storage full: REC is REJECTED and nothing starts.
        daemon.free_minutes = 0
        state = await daemon.snapshot()
        assert state["mode"] == "storage_full", state["mode"]
        events.clear()
        assert await ask(local, camera, "00 20 C2 75", 8) == "0A 20 C2 75"
        await asyncio.sleep(0.1)
        assert events == [] and not daemon.recorder.state.active
        daemon.free_minutes = 120

        # A REC the daemon cannot honour (camera probe lost) is reported as
        # stopped at once, with the reason in state.
        daemon.camera.probe = lambda: CameraProbe(connected=False)
        await daemon.snapshot()
        assert await ask(local, camera, "00 20 C2 75", 9) == "09 20 C2 75"
        await until(lambda: "No DV/HDV camera" in (daemon.camera_trigger.snapshot().error or ""), "intent_failed")
        assert await ask(local, camera, "01 20 D0 7F", 10) == "0C 20 C2 7D"
        daemon.camera.probe = lambda: CameraProbe(connected=True, device="/dev/fw1", name="Canon XH A1S")

        # Shutdown while recording: the capture is closed before the unit
        # (and its bus reset) goes, and shutdown returns after that reset.
        await daemon.start_recording()
        events.clear()
        resets_before = len(bus.resets)
        await daemon.shutdown()
        assert events == [("stop", False)], events
        assert local.closed and not daemon.camera_trigger.running
        assert bus.resets[resets_before:] == [("scheduled", "remove /dev/fw0"), ("reset", 2)], bus.resets

    asyncio.run(main())

# No FireWire node at boot: the monitor loop retries setup under the daemon
# lock, and never while recording.
with tempfile.TemporaryDirectory() as tmp:
    holder = {}

    def devices(bus):
        holder["bus"] = bus
        return []

    daemon, bus, backend, clock = make_daemon(tmp, devices)

    async def main():
        await daemon.start_monitor()
        assert daemon.camera_trigger.running
        state = await daemon.snapshot()
        assert state["camera_trigger"]["status"] == "error" and not state["camera_trigger"]["active"]
        local = FakeDevice(bus, "/dev/fw0", 0xFFC0)
        backend.devices[local.path] = local
        daemon.recorder.local = local
        # Recording (e.g. started before the controller re-appeared): no retry.
        daemon.recorder.state = RecorderProcessState(active=True, filename="clip.m2t", started_at_monotonic=time.monotonic())
        clock.now += 10
        await asyncio.sleep(1.3)
        assert not local.descriptor and bus.resets == [], bus.resets
        daemon.recorder.state = RecorderProcessState()
        await until(lambda: local.descriptor, "monitor loop retry_setup", timeout=3.0)
        assert bus.resets == [("scheduled", "add /dev/fw0"), ("reset", 1)], bus.resets
        await daemon.stop_monitor()
        await daemon.shutdown()

    asyncio.run(main())
PY

# 8. dvsource: 50 Hz is known for DV and DVCPRO HD (DIF profile) and for HDV
# (MPEG-2 frame rate).
PYTHONPATH=src:src/tests python3 - <<'PY' || fail "DV/HDV source must report 50 Hz streams for the signal-mode answer"
from dif_synth import build_frame
from equip1d import dif
from equip1d.dvsource import (
    DvSource,
    HDV_RATE_PROBE_BYTES,
    STREAM_FORMAT_DV,
    STREAM_FORMAT_DVCPROHD,
    STREAM_FORMAT_HDV,
    mpeg2_frame_rate_code,
)


class Loop:
    def call_soon_threadsafe(self, callback, *args):
        callback(*args)


for profile, stream_format in (
    (dif.DV25_625, STREAM_FORMAT_DV),
    (dif.DV25_525, STREAM_FORMAT_DV),
    (dif.DVCPROHD_1080I50, STREAM_FORMAT_DVCPROHD),
    (dif.DVCPROHD_720P60, STREAM_FORMAT_DVCPROHD),
):
    source = DvSource()
    assert source.stream_is_50hz is None
    source._prepare_chunk(build_frame(profile), Loop())
    assert source.stream_format == stream_format, (profile.name, source.stream_format)
    assert source.stream_is_50hz is profile.fifty_hz, (profile.name, source.stream_is_50hz)


def sequence_header(width, height, frame_rate_code):
    return b"\x00\x00\x01\xb3" + bytes((width >> 4, ((width & 0x0F) << 4) | (height >> 8), height & 0xFF, 0x30 | frame_rate_code)) + b"\xff" * 4


def ts_packet(payload=b""):
    body = payload + b"\xff" * (184 - len(payload))
    return b"\x47\x41\x00\x10" + body


# Pure parser: HDV2 1080i at 25 and 29.97, HDV1 720p at 50 and 59.94.
assert mpeg2_frame_rate_code(sequence_header(1440, 1080, 3)) == 3
assert mpeg2_frame_rate_code(sequence_header(1440, 1080, 4)) == 4
assert mpeg2_frame_rate_code(sequence_header(1280, 720, 6)) == 6
assert mpeg2_frame_rate_code(b"junk" + sequence_header(720, 576, 3) + sequence_header(1440, 1080, 4)) == 4, "non-HDV sizes are skipped"
assert mpeg2_frame_rate_code(sequence_header(1440, 1080, 0)) is None, "forbidden frame_rate_code"
assert mpeg2_frame_rate_code(sequence_header(1440, 1080, 3)[:7]) is None, "truncated header"
assert mpeg2_frame_rate_code(b"") is None

for code, expected in ((3, True), (4, False), (6, True), (7, False)):
    source = DvSource()
    loop = Loop()
    pes = b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05\x21\x00\x01\x00\x01"
    first = ts_packet() * 3
    second = ts_packet(pes + sequence_header(1440, 1080, code)) + ts_packet()
    assert source._prepare_chunk(first, loop) == first
    assert source.stream_format == STREAM_FORMAT_HDV
    assert source.stream_is_50hz is None, "unknown until a sequence header arrives"
    assert source._prepare_chunk(second, loop) == second, "the HDV stream must pass unchanged"
    assert source.stream_is_50hz is expected, (code, source.stream_is_50hz)

# The probe is bounded: after HDV_RATE_PROBE_BYTES without a header it stops.
source = DvSource()
loop = Loop()
block = ts_packet() * 1000
source._prepare_chunk(block, loop)
while source._hdv_rate_probe_left > 0:
    source._prepare_chunk(block, loop)
source._prepare_chunk(ts_packet(sequence_header(1440, 1080, 3)), loop)
assert source.stream_is_50hz is None, "no scanning past the probe budget"
assert HDV_RATE_PROBE_BYTES <= 16 * 1024 * 1024
PY

grep -q '^camera_rec_trigger = false' src/buildroot/overlay/etc/equip1/equip-1.ini || fail "default INI must keep camera_rec_trigger off"
grep -q 'EQUIP1_CAMERA_REC_TRIGGER recording camera_rec_trigger 0' src/buildroot/overlay/etc/init.d/S60equip1d || fail "init script must export the camera REC trigger default"
grep -q '/api/settings/camera-rec-trigger' src/equip1d/api.py || fail "REST API must expose the camera REC trigger setting"
grep -q 'setCameraRecTrigger' src/uis/web/composables/useEquip1State.ts || fail "web composable must expose the camera REC trigger setter"
grep -q 'Camera REC Trigger' src/uis/web/pages/index.vue || fail "web UI must show the camera REC trigger toggle"
grep -q 'camera_rec_trigger' src/docs/runtime-settings.md || fail "runtime settings docs must list camera_rec_trigger"
grep -q 'camera-rec-trigger.md' src/docs/README.md || fail "docs index must link the camera REC trigger notes"
[ -f src/docs/camera-rec-trigger.md ] || fail "camera REC trigger docs must exist"
if grep -Eq 'camera_trigger|fwcdev|from \.avc|import avc' src/equip1d/dvsource.py src/equip1d/recorder.py; then
  fail "the DV reader and recording sink must not depend on the FireWire target code"
fi
if grep -q -- '-guid' src/equip1d/dvsource.py; then
  fail "dvgrab must keep broadcast capture (no -guid, which switches to CMP)"
fi

echo "ok - camera REC trigger answers AV/C, stays off by default and is wired to the daemon"
