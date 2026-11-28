<p align="center">
  <img src="docs/images/splash.png" alt="1920×720 waiting screen: white Kia emblem and Connecting CarPlay on black" width="100%">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/dongle-AX1800M-111111" alt="AX1800M">
  <img src="https://img.shields.io/badge/screen-1920%C3%97720-3DDC84" alt="1920 by 720">
  <img src="https://img.shields.io/badge/Python-3-3776AB?logo=python&logoColor=white" alt="Python 3">
  <img src="https://img.shields.io/badge/flasher-macOS-555555?logo=apple&logoColor=white" alt="macOS flasher">
  <img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT license">
</p>

**ekiy-carplay-splash** replaces the waiting screen on an EKIY wired-to-wireless CarPlay dongle. The dongle is an AX1800M board running SuDing firmware. While the phone is connecting, the car shows whatever H.264 frame is stored on the dongle. This repo builds that frame, checks it the way the dongle does, and flashes it.

The picture above is the default: a 1920×720 Kia splash for a Sportage NQ5. Pass your own image if the car is different.

<p align="center">
  <img src="docs/images/cabin.png" alt="The same frame drawn inside a wide dashboard screen" width="820">
</p>

<p align="center">
  <sub>Preview of the decoded frame in a wide screen. Not a photograph of the car.</sub>
</p>

## What you get

- **A still the car will actually decode.** One 1920×720 H.264 picture, High profile, the same layout the dongle's screen recorder writes.
- **The dongle's own MD5 check, including its bug.** The checker sign-extends each digest byte. A normal MD5 hex string fails and the dongle deletes your file and goes back to the old screen.
- **A dry-run flasher.** Upload and MD5 check first. Nothing is installed until you pass `--commit`. `--restore` puts the stock package back.
- **A bench test.** `simulate_car.py` loads the package you just built and runs the dongle's MIPS code far enough to show the splash was accepted and the frame decodes.

## Requirements

- macOS, for the flasher (`networksetup`). Building and the simulator do not need the dongle.
- Python 3, Pillow (`pip install pillow`), ffmpeg, and `rsvg-convert` (librsvg) for the default Kia picture.

## Stock package

The builder starts from the dongle's own firmware package and patches one library inside it. That package is not in this repo. Put your copy at:

```text
vendor/ax_202610081657.bin
```

It is a GNU tar. The builder refuses anything whose MD5 is not `fa902131b3c7a11fdd00012b8baceb5a`.

## Build

```bash
git clone https://github.com/dhinic/ekiy-carplay-splash.git
cd ekiy-carplay-splash
python3 build_splash.py
```

Use another picture, fitted onto a black 1920×720 frame:

```bash
python3 build_splash.py --image photo.png --caption ""
```

This writes `dist/kia_splash_ax1800m.tar` and `dist/stock_restore_ax1800m.tar`.

## Check it before the car

```bash
python3 simulate_car.py
```

The script boots the tar you just built, runs `check_md5` and the screen-record path from `libSdCommon.so`, and decodes the frame the car would receive. A bad MD5 (the kind a normal `md5` tool prints) is rejected on purpose, which is the failure that put the old waiting screen back.

## Flash

Power the dongle from USB so its Wi-Fi is up. The defaults match one EKIY unit: SSID `smartBOX-8F47`, password `88888888`, address `192.168.1.101`. Override them if yours differs.

```bash
DONGLE_SSID=smartBOX-XXXX DONGLE_PASS=88888888 ./flash_dongle.sh
./flash_dongle.sh --commit
```

The first command only uploads and waits for `file check success`. `--commit` installs and reboots. To go back:

```bash
./flash_dongle.sh --restore --commit
```

`--logs` saves the dongle's log zip under `logs_latest/`.

## How the picture gets onto the screen

The car never sees a PNG. The dongle plays `ui_000.h264` from `/usr/data/lib/u1920x720/` and checks `ui_000.md5` first. If the check fails, it deletes the file and records the old UI off the framebuffer instead.

Two details in that check matter:

- The MD5 file has to be the digest the dongle computes, not the usual 32 hex characters. Each byte is loaded with a signed `lb`, so any byte `>= 0x80` is printed as eight hex digits. `build_splash.py` writes that form.
- The library looks for the file under `/tmp/h264/uiresWxH/` until those two strings are patched to `/usr/data/lib/uWxH/`. The patch is the same length, in place.

On a 1920×720 screen the player has a save count of 1, so this is one still, resent whenever the car asks for a keyframe. It is not a GIF or a video. A second file is only played at 800×480.

## Limitations

- Tested on one dongle: EKIY, platform AX1800M, `custom: suding`, in a Kia Sportage NQ5 at 1920×720.
- The flasher talks to the dongle's update pages. It does not touch the phone's CarPlay session. After the phone connects, the car shows the phone, not this picture.
- Other resolutions need their own `u<width>x<height>` file. This package only adds 1920×720.
- Not affiliated with Kia, Apple, or EKIY. CarPlay is Apple's. The Kia emblem in the default picture is Kia's.

## License

MIT. See [LICENSE](LICENSE).
