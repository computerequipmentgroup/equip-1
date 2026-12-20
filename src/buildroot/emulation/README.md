# Equip-1 Emulation Plan

Since the Equip-1 hardware isn't available during development, here's how to emulate each subsystem for testing.

## OLED Display (SH1106 over I2C)

Use `i2c-stub` kernel module to create a virtual I2C bus:

```bash
modprobe i2c-stub chip_addr=0x3C
```

The luma.oled library can then talk to the stub device. For visual output, set `LUMA_EMULATOR=1` to use luma.emulator's pygame-based display instead of real hardware.

## GPIO Buttons & Buzzer

Use `gpio-sim` (kernel 5.17+) to create virtual GPIO lines:

```bash
# Create a virtual GPIO chip with 32 lines
modprobe gpio-sim gpio_sim.num_banks=1 gpio_sim.label=equip1-emu
```

Alternatively, set `EQUIP_1_EMULATE=1` in environment and patch os.py to use mock GPIO:
- Buttons can be driven by keyboard input (stdin)
- Buzzer output redirected to console messages

## FireWire Device (/dev/fw1)

Create a mock device node:

```bash
# Simulate camera presence
mknod /dev/fw1 c 254 1
```

For actual capture testing, create a named pipe that feeds sample DV data:

```bash
mkfifo /tmp/dv-test-feed
# In another terminal, feed sample data:
cat sample.dv > /tmp/dv-test-feed
```

Mock `dvgrab` with a wrapper script that copies from the test feed.

## Simulated Camera (no root, macOS or Linux)

`src/tests/test_simulated_camera.sh` runs the real `Equip1Daemon` against a simulated camera and needs only ffmpeg/ffprobe (and optionally `uv`):

```bash
bash src/tests/test_simulated_camera.sh
```

- `src/tests/sim/fake_dvgrab.py` is set as `EQUIP1_DVGRAB_BIN` and streams ffmpeg-made clips in real time like `dvgrab -format raw -`: DV25 525/625, DVCPRO50 525/625, HDV 1080i 60/50 (188-byte MPEG-2 TS), DVCPRO HD 1080i50 and 720p60, and a synthetic 1035i stream.
- `src/tests/sim/virtual_camera.py` is a virtual Canon XH-A1s on the scripted `/dev/fw*` backend (`src/tests/fwfakes.py`). It drives the camera REC trigger over AV/C (UNIT/SUBUNIT INFO, status polls, RECORD, WIND STOP) and stands in for the camera probe.
- Per clip it checks stream classification, the DIF profile and 50/60 Hz, the AV/C signal mode and plug signal format (DVCPRO50 `74`/`F4`), REC refused on full storage, camera REC/STOP and API REC/STOP with the transport state the camera sees, the capture file growing within the write watchdog's limits, ffprobe of the finished file, and MP4 export (refused for 1035i).
- With `uv`, the FastAPI app is served as well (`uv run --no-project --with fastapi --with uvicorn`), and `/api/state` and the REC/STOP commands go over HTTP. Without it, the daemon is driven directly.

It does not cover the kernel firewire-cdev ioctls, the VT6315N/OHCI and isochronous reception, libiec61883/dvgrab, real camera AV/C behaviour (the command sequence is a guess) or real-time load on the RK3528.

## All-in-One Emulation Script

```bash
#!/bin/sh
# Start all emulation layers
export EQUIP_1_EMULATE=1
export EQUIP_1_BOARD_TYPE="rock2f"

# Virtual I2C for OLED
modprobe i2c-stub chip_addr=0x3C 2>/dev/null || true

# Mock FireWire device
[ ! -e /dev/fw1 ] && sudo mknod /dev/fw1 c 254 1

# Run with luma emulator for visual output
pip install luma.emulator 2>/dev/null
LUMA_EMULATOR=1 python3 /opt/equip1/os.py
```

## Testing Without Root

For development on a workstation without root:
1. Use `luma.emulator` for display (renders to a pygame window)
2. Replace `periphery.GPIO` with keyboard input via an emulation shim
3. Skip FireWire entirely — the app gracefully shows "NO CAM" when `/dev/fw1` is absent
