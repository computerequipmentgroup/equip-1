# Flashing the Equip-1 SD card

## What you need

- A microSD card, 8 GB or larger (32 GB or more for recording).
- The Equip-1 image for your hardware from the
  [releases page](https://github.com/computerequipmentgroup/equip-1/releases):
  `equip-1-<version>-rock2f.img.xz` for Equip-1 (ROCK 2F),
  `equip-1-<version>-pi5-pisugar3plus.img.xz` for Raspberry Pi 5 + PiSugar 3 Plus.
- One of these flashing tools:
  - [Raspberry Pi Imager](https://www.raspberrypi.com/software/) 2.x
    (recommended): device *No filtering*, *Choose OS* → *Use custom* → the
    `.img.xz` file. If it offers OS customisation, choose **No**. Leave
    verification on.
  - [balenaEtcher](https://etcher.balena.io/): *Flash from file* (not *Flash
    from URL*) → the `.img.xz` file. Leave *Validate write on success* on
    (Settings). If Etcher reports a validation error (seen on macOS 15 and
    Windows 11 with compressed images), flash again with Raspberry Pi Imager.

Flash the `.img.xz` as it is; you do not need to unpack it. Rufus, USBImager
and GNOME Disks also take it directly. Win32 Disk Imager and `dd` need it
unpacked first (7-Zip, or `xz -dk`). Phones and tablets are not supported.

Check the download against `SHA256SUMS`. Use a genuine card and make sure the
SD adapter's lock switch is off.

## Steps

1. Flash the image to the card with one of the tools above.
2. When the tool says it is done, eject the card.
3. Put the card into Equip-1 and switch it on.
4. Wait for the first start to finish (about a minute). Equip-1 expands its
   recording drive to the whole card during this first start.

That is all. You do not need to partition or format anything on a computer.

## When your computer asks something

After flashing, the card shows up as a small drive called **EQUIP1** (64 MB)
with a file `EQUIP1-README.TXT`. That is expected: it becomes the size of the
card on the first start in Equip-1.

| Your computer says | Click |
| --- | --- |
| Windows: "You need to format the disk in drive X: before you can use it" | **Cancel** |
| Windows Disk Management: "Initialize Disk" | **Cancel** |
| macOS: "The disk you inserted was not readable by this computer" | **Ignore** |

Please do not:

- format the card or the EQUIP1 drive,
- create, delete or resize partitions (Windows Disk Management, macOS Disk
  Utility, GParted),
- copy files onto the EQUIP1 drive before the first start. Equip-1 only
  expands the drive while it is empty; with files on it the drive stays at
  64 MB.

After the first start, the EQUIP1 drive holds your recordings in `captures/`
and boot logs in `logs/`. You can copy recordings off it on any computer.

## If the card does not start

Symptoms: only the green power LED, nothing on the screen, no `Equip-1` Wi-Fi.

1. Flash the image again (this erases the card), using the steps above.
2. Put the card straight into Equip-1 without opening it on a computer first.

If it still does not start, put the card into a computer and send us the files
in `EQUIP1/logs/` (if the drive is there), the image file name, the flashing
tool, and the card size.

Formatting the card on a computer does **not** make it work again: the system
lives on the card next to the EQUIP1 drive. Only flashing restores it.

## Why

Older images (v0.2.0 and before) could stop booting after Windows had seen the
card: Windows rewrote the card's partition table in a way the Linux kernel
could not read. Newer images use a partition layout that Windows rewrites
correctly, ship the EQUIP1 drive in the image, and repair what they can on the
first start. Details for developers: [sd-card-layout.md](sd-card-layout.md).
