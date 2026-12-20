"""Scripted /dev/fw* backend on a simulated FireWire bus.

Shared by the camera REC trigger tests and the simulated-camera test. Like
the kernel, adding or removing the config ROM unit only schedules a bus
reset; it is delivered later (from backend.wait) as a BUS_RESET event with a
new generation to every open client.
"""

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
