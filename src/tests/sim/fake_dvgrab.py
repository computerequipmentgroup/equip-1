#!/usr/bin/env python3
"""Stand-in for `dvgrab -buffers N -format raw -` (EQUIP1_DVGRAB_BIN).

Streams the clip named in the file $EQUIP1_SIM_FEED to stdout in real time,
the way dvgrab passes on what the camera sends: whole DIF frames for DV and
DVCPRO HD, 188-byte MPEG-2 TS packets for HDV (libiec61883 strips the
4-byte source packet header). The feed file holds one line,

    <clip path> <unit bytes> <units per second> <first unit>

so a camera that is already playing is joined mid-clip; the clip loops.
"""

import os
import signal
import sys
import time


def main() -> int:
    if sys.argv[-3:] != ["-format", "raw", "-"]:
        print(f"fake dvgrab: unexpected arguments {sys.argv[1:]}", file=sys.stderr)
        return 2
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with open(os.environ["EQUIP1_SIM_FEED"], encoding="utf-8") as handle:
        path, unit, rate, first = handle.read().split()
    unit, rate, first = int(unit), float(rate), int(first)
    with open(path, "rb") as handle:
        data = handle.read()
    units = len(data) // unit
    print("Capture Started", file=sys.stderr, flush=True)
    started = time.monotonic()
    sent = 0
    try:
        while True:
            index = (first + sent) % units
            os.write(1, data[index * unit : (index + 1) * unit])
            sent += 1
            delay = started + sent / rate - time.monotonic()
            if delay > 0:
                time.sleep(delay)
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
