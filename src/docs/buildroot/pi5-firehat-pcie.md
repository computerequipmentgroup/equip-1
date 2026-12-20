# Firehat PCIe on Raspberry Pi 5

On the ROCK 2F the image switches the Firehat's PCIe power on itself: `src/buildroot/dts/pcie-enable.dts` holds GPIO1_A4 (PCIE_EN, FFC pin 13) high. Without it PCIe never links.

On the Pi 5, FFC pin 13 is PCIE_PWR_EN, and Linux cannot switch it. The Pi firmware raises it only for a board it detects at boot. It detects a board from PCIE_DET_WAKE (pin 14), which the Raspberry Pi connector spec (RP-008298) says must be pulled up from 5 V or an always-on 3.3 V. On the Firehat that pull-up (R17) hangs off the 3.3 V regulator that pin 13 itself switches on. So the Pi sees no board, the regulator stays off, the VT6315 gets no power, and the log shows:

```
brcm-pcie 1000110000.pcie: link down
```

with no `/dev/fw*`. The OLED and web UI then say "no FireWire card" instead of "no camera".

## Check it

1. With the Pi running, measure FFC pin 13, or the Firehat 3.3 V regulator output at C26 or R17. 0 V means PWR_EN is not raised.
2. Let the bootloader probe non-HAT+ boards. Run this once from Raspberry Pi OS (it is stored in the EEPROM and stays set with the Equip-1 image):

   ```sh
   sudo rpi-eeprom-config --edit
   # add:
   PCIE_PROBE=1
   ```

   Reboot into Equip-1 with `log_level = debug` under `[logging]` in `equip-1.ini`. Then look in `late-debug.log` (`/var/log/equip1/`, mirrored to `/data/logs/`): "pcie and firewire kernel messages" should show `link up`, and "pci devices" a `0x1106 0x3403` entry.
3. Bench test only: tie the regulator enable (pin 13 net) to the 40-pin header's 3.3 V (pin 1) **through a 1 kΩ resistor**. Never directly, because the Pi drives pin 13 low.

## Cable type

The FFC must connect pin n to pin n (16-pin, 0.5 mm pitch, 50 mm or shorter). Which contact sides that needs depends on the Firehat revision:

| Firehat | FPC1 side | Cable |
|---|---|---|
| Rev 4 | top (F.Cu) | same-side contacts; the standard Pi 5 PCIe cable does not fit |
| Rev 5 | bottom (B.Cu) | opposite-side contacts (standard Pi 5 PCIe cable); the Rev 4 stock cable does not fit |

A wrong cable reverses every pin and puts 5 V on the VT6315's PERST# and CLKREQ#. Units that ran with a wrong cable should be checked on a ROCK 2F that is known to work.

## Hardware fix

Pull PCIE_DET_WAKE up from 5 V through a 3.6k/6.8k divider, or through 2.2k to an always-on 3.3 V, so the Pi detects the Firehat and raises PCIE_PWR_EN itself.
