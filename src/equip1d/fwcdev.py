"""Linux firewire-cdev (/dev/fw*) ABI, shared by the camera REC trigger
(camera_trigger.py) and tape follow (tape_follow.py).

Only the handful of ioctls those two need: GET_INFO, ALLOCATE (the shared FCP
register regions), ADD_DESCRIPTOR (config ROM unit directory, trigger only),
SEND_REQUEST (write an FCP frame to another node) and SEND_RESPONSE (release
each inbound request). Struct layouts follow
include/uapi/linux/firewire-cdev.h, identical in mainline v6.1 and the Radxa
rk-6.1 kernel. Packing and parsing are pure functions so they can be tested on
any machine; ``FwCdevDevice`` is the thin wrapper that touches a real fd.

Pointers inside the structs (rom, bus_reset, data) point at ``array.array``
buffers kept alive for the duration of each ioctl, so no ctypes is needed.
"""

from __future__ import annotations

import array
import errno
import fcntl
import glob
import os
import struct
from dataclasses import dataclass
from pathlib import Path

# ---- constants -------------------------------------------------------------

CSR_REGISTER_BASE = 0xFFFFF0000000
FCP_COMMAND_OFFSET = CSR_REGISTER_BASE + 0xB00
FCP_RESPONSE_OFFSET = CSR_REGISTER_BASE + 0xD00
FCP_COMMAND_LENGTH = 0x200  # the kernel rejects FCP frames above 0x200 bytes

# Request REQUEST2 events (source/destination node ids and generation). Do not
# ask for 6: newer kernels then send REQUEST3, which this parser does not know.
CLIENT_VERSION = 4

EVENT_BUS_RESET = 0x00
EVENT_RESPONSE = 0x01
EVENT_REQUEST = 0x02
EVENT_REQUEST2 = 0x06

TCODE_WRITE_QUADLET_REQUEST = 0x0
TCODE_WRITE_BLOCK_REQUEST = 0x1

RCODE_COMPLETE = 0x0
RCODE_GENERATION = 0x13

# Config ROM unit directory for an AV/C unit (1394TA spec_id, AV/C sw_version).
KEY_UNIT_DIRECTORY = 0xD1000000
UNIT_SPEC_ID_1394TA = 0x00A02D
UNIT_SW_VERSION_AVC = 0x010001
KEY_UNIT_SPEC_ID = 0x12
KEY_UNIT_SW_VERSION = 0x13

# ---- struct layouts (native packing, explicit tail padding) ---------------

GET_INFO = struct.Struct("=IIQQQI4x")  # version, rom_length, rom, bus_reset, bus_reset_closure, card
SEND_REQUEST = struct.Struct("=IIQQQI4x")  # tcode, length, offset, closure, data, generation
ALLOCATE = struct.Struct("=QQIIQ")  # offset, closure, length, handle, region_end
DEALLOCATE = struct.Struct("=I")  # handle
SEND_RESPONSE = struct.Struct("=IIQI4x")  # rcode, length, data, handle
ADD_DESCRIPTOR = struct.Struct("=IIQII")  # immediate, key, data, length, handle
REMOVE_DESCRIPTOR = struct.Struct("=I")  # handle

EVENT_COMMON = struct.Struct("=QI")  # closure, type
EVENT_BUS_RESET_STRUCT = struct.Struct("=QIIIIIII")  # + node_id, local, bm, irm, root, generation
EVENT_RESPONSE_STRUCT = struct.Struct("=QIII")  # + rcode, length, data[]
EVENT_REQUEST2_STRUCT = struct.Struct("=QIIQIIIIII")  # + tcode, offset, src, dst, card, gen, handle, length, data[]

BUS_RESET_BUFFER_BYTES = 40  # sizeof(struct fw_cdev_event_bus_reset) with padding
EVENT_READ_BYTES = 4096 + 64


def _ioc(direction: int, nr: int, size: int) -> int:
    # Linux generic _IOC encoding (aarch64/x86): dir<<30 | size<<16 | type<<8 | nr.
    return (direction << 30) | (size << 16) | (ord("#") << 8) | nr


_IOC_WRITE = 1
_IOC_READWRITE = 3

FW_CDEV_IOC_GET_INFO = _ioc(_IOC_READWRITE, 0x00, GET_INFO.size)
FW_CDEV_IOC_SEND_REQUEST = _ioc(_IOC_WRITE, 0x01, SEND_REQUEST.size)
FW_CDEV_IOC_ALLOCATE = _ioc(_IOC_READWRITE, 0x02, ALLOCATE.size)
FW_CDEV_IOC_DEALLOCATE = _ioc(_IOC_WRITE, 0x03, DEALLOCATE.size)
FW_CDEV_IOC_SEND_RESPONSE = _ioc(_IOC_WRITE, 0x04, SEND_RESPONSE.size)
FW_CDEV_IOC_ADD_DESCRIPTOR = _ioc(_IOC_READWRITE, 0x06, ADD_DESCRIPTOR.size)
FW_CDEV_IOC_REMOVE_DESCRIPTOR = _ioc(_IOC_WRITE, 0x07, REMOVE_DESCRIPTOR.size)


# ---- events ---------------------------------------------------------------


@dataclass(frozen=True)
class BusResetEvent:
    closure: int
    node_id: int
    local_node_id: int
    bm_node_id: int
    irm_node_id: int
    root_node_id: int
    generation: int


@dataclass(frozen=True)
class ResponseEvent:
    closure: int
    rcode: int
    data: bytes


@dataclass(frozen=True)
class RequestEvent:
    closure: int
    tcode: int
    offset: int
    source_node_id: int
    destination_node_id: int
    card: int
    generation: int
    handle: int
    data: bytes


@dataclass(frozen=True)
class UnknownEvent:
    closure: int
    type: int


def parse_event(buffer: bytes) -> BusResetEvent | ResponseEvent | RequestEvent | UnknownEvent:
    """Decode one event as returned by a single read() on /dev/fw*."""

    if len(buffer) < EVENT_COMMON.size:
        raise ValueError(f"short firewire event ({len(buffer)} bytes)")
    closure, event_type = EVENT_COMMON.unpack_from(buffer)
    if event_type == EVENT_BUS_RESET:
        fields = EVENT_BUS_RESET_STRUCT.unpack_from(buffer)
        return BusResetEvent(closure, *fields[2:])
    if event_type == EVENT_RESPONSE:
        _, _, rcode, length = EVENT_RESPONSE_STRUCT.unpack_from(buffer)
        start = EVENT_RESPONSE_STRUCT.size
        return ResponseEvent(closure, rcode, bytes(buffer[start : start + length]))
    if event_type == EVENT_REQUEST2:
        (_, _, tcode, offset, source, destination, card, generation, handle, length) = EVENT_REQUEST2_STRUCT.unpack_from(buffer)
        start = EVENT_REQUEST2_STRUCT.size
        # The payload is in wire (big-endian quadlet) byte order.
        return RequestEvent(closure, tcode, offset, source, destination, card, generation, handle, bytes(buffer[start : start + length]))
    return UnknownEvent(closure, event_type)


# ---- config ROM -----------------------------------------------------------


def avc_unit_directory() -> list[int]:
    """Unit directory quadlets (CPU values) for FW_CDEV_IOC_ADD_DESCRIPTOR.

    The header carries the block length; the kernel fills in the CRC.
    """

    return [
        2 << 16,
        (KEY_UNIT_SPEC_ID << 24) | UNIT_SPEC_ID_1394TA,
        (KEY_UNIT_SW_VERSION << 24) | UNIT_SW_VERSION_AVC,
    ]


def crc16_itu_t(data: bytes, crc: int = 0) -> int:
    """CRC-16/ITU-T (poly 0x1021, MSB first), the kernel's config ROM CRC."""

    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def block_with_crc(quadlets: list[int]) -> list[int]:
    length = (quadlets[0] >> 16) & 0xFF
    body = b"".join(struct.pack(">I", q) for q in quadlets[1 : 1 + length])
    return [(quadlets[0] & 0xFFFF0000) | crc16_itu_t(body), *quadlets[1:]]


# ---- ioctl argument packing -----------------------------------------------


def pack_get_info(rom_length: int, rom_ptr: int, bus_reset_ptr: int, closure: int = 0, version: int = CLIENT_VERSION) -> bytearray:
    return bytearray(GET_INFO.pack(version, rom_length, rom_ptr, bus_reset_ptr, closure, 0))


def pack_allocate(offset: int, length: int, region_end: int, closure: int = 0) -> bytearray:
    return bytearray(ALLOCATE.pack(offset, closure, length, 0, region_end))


def pack_add_descriptor(data_ptr: int, length: int, key: int = KEY_UNIT_DIRECTORY, immediate: int = 0) -> bytearray:
    return bytearray(ADD_DESCRIPTOR.pack(immediate, key, data_ptr, length, 0))


def pack_send_request(tcode: int, offset: int, data_ptr: int, length: int, generation: int, closure: int = 0) -> bytearray:
    return bytearray(SEND_REQUEST.pack(tcode, length, offset, closure, data_ptr, generation))


def pack_send_response(handle: int, rcode: int = RCODE_COMPLETE) -> bytearray:
    return bytearray(SEND_RESPONSE.pack(rcode, 0, 0, handle))


def write_tcode(length: int) -> int:
    # raw1394_write and libavc use a quadlet write for 4-byte frames.
    return TCODE_WRITE_QUADLET_REQUEST if length == 4 else TCODE_WRITE_BLOCK_REQUEST


# ---- device wrapper -------------------------------------------------------


class FwCdevDevice:
    """One open /dev/fwN client."""

    def __init__(self, path: str, fd: int):
        self.path = path
        self.fd = fd
        self.node_id = 0xFFFF
        self.local_node_id = 0xFFFF
        self.generation = -1
        self.card = -1
        self._keep: list[array.array] = []

    @classmethod
    def open(cls, path: str) -> "FwCdevDevice":
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
        device = cls(path, fd)
        try:
            device.get_info()
        except OSError:
            device.close()
            raise
        return device

    @property
    def is_local(self) -> bool:
        return self.node_id == self.local_node_id

    @property
    def name(self) -> str:
        return Path(self.path).name

    def fileno(self) -> int:
        return self.fd

    def get_info(self) -> BusResetEvent:
        reset = array.array("B", bytes(BUS_RESET_BUFFER_BYTES))
        arg = pack_get_info(0, 0, reset.buffer_info()[0])
        fcntl.ioctl(self.fd, FW_CDEV_IOC_GET_INFO, arg, True)
        info = GET_INFO.unpack(bytes(arg))
        self.card = info[5]
        event = parse_event(reset.tobytes())
        assert isinstance(event, BusResetEvent)
        self.apply_bus_reset(event)
        return event

    def apply_bus_reset(self, event: BusResetEvent) -> None:
        self.node_id = event.node_id
        self.local_node_id = event.local_node_id
        self.generation = event.generation

    def allocate_fcp_command(self) -> int:
        """Our share of FCP_COMMAND: AV/C commands sent to us (REC trigger)."""

        return self._allocate_fcp(FCP_COMMAND_OFFSET)

    def allocate_fcp_response(self) -> int:
        """Our share of FCP_RESPONSE: answers to queries we sent (tape follow)."""

        return self._allocate_fcp(FCP_RESPONSE_OFFSET)

    def _allocate_fcp(self, offset: int) -> int:
        # juju lets every client share the FCP registers; the region is on our
        # own card whichever device this fd addresses.
        arg = pack_allocate(offset, FCP_COMMAND_LENGTH, offset + FCP_COMMAND_LENGTH)
        fcntl.ioctl(self.fd, FW_CDEV_IOC_ALLOCATE, arg, True)
        return ALLOCATE.unpack(bytes(arg))[3]

    def add_descriptor(self, quadlets: list[int], key: int = KEY_UNIT_DIRECTORY) -> int:
        data = array.array("I", quadlets)  # CPU-endian quadlets, as the kernel expects
        arg = pack_add_descriptor(data.buffer_info()[0], len(quadlets), key=key)
        fcntl.ioctl(self.fd, FW_CDEV_IOC_ADD_DESCRIPTOR, arg, True)
        return ADD_DESCRIPTOR.unpack(bytes(arg))[4]

    def send_write(self, offset: int, payload: bytes, generation: int) -> None:
        data = array.array("B", payload)
        # The kernel copies the payload during the ioctl; keep the last few
        # buffers referenced anyway until their RESPONSE events arrive.
        self._keep = (self._keep + [data])[-8:]
        arg = pack_send_request(write_tcode(len(payload)), offset, data.buffer_info()[0], len(payload), generation)
        fcntl.ioctl(self.fd, FW_CDEV_IOC_SEND_REQUEST, arg)

    def release_request(self, handle: int) -> None:
        fcntl.ioctl(self.fd, FW_CDEV_IOC_SEND_RESPONSE, pack_send_response(handle))

    def read_event(self) -> BusResetEvent | ResponseEvent | RequestEvent | UnknownEvent | None:
        try:
            buffer = os.read(self.fd, EVENT_READ_BYTES)
        except BlockingIOError:
            return None
        except OSError as exc:
            if exc.errno == errno.EAGAIN:
                return None
            raise
        if not buffer:
            return None
        return parse_event(buffer)

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.fd = -1


def device_paths(pattern: str = "/dev/fw*") -> list[str]:
    def sort_key(path: str) -> tuple[int, str]:
        suffix = path.rsplit("fw", 1)[-1]
        return (int(suffix) if suffix.isdigit() else 1 << 30, path)

    return sorted((path for path in glob.glob(pattern) if path.rsplit("fw", 1)[-1].isdigit()), key=sort_key)


def sysfs_guid(name: str, sysfs_root: str = "/sys/bus/firewire/devices") -> int | None:
    try:
        return int((Path(sysfs_root) / name / "guid").read_text(encoding="utf-8").strip(), 16)
    except (OSError, ValueError):
        return None
