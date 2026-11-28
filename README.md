<p align="center">
  <img src="docs/images/splash.png" alt="1920×720 waiting screen: white Kia emblem and Connecting CarPlay on black" width="100%">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/dongle-AX1800M-111111" alt="AX1800M">
  <img src="https://img.shields.io/badge/Python-3-3776AB?logo=python&logoColor=white" alt="Python 3">
  <img src="https://img.shields.io/badge/flasher-macOS-555555?logo=apple&logoColor=white" alt="macOS flasher">
  <img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT license">
</p>

**carplay-dongle** is a small set of tools for an EKIY wired-to-wireless CarPlay dongle (AX1800M board, SuDing firmware). It builds the waiting screen the car shows while the phone connects, flashes that package, reads the dongle's version and logs, and can put the stock package back.

The picture above is the default screen, 1920×720, for a Kia Sportage NQ5. Pass your own image, and the width and height of your car's display, if it is different.

<p align="center">
  <img src="docs/images/cabin.png" alt="The same frame drawn inside a wide dashboard screen" width="820">
</p>

<p align="center">
  <sub>Preview of the decoded frame in a wide screen. Not a photograph of the car.</sub>
</p>

## What you can do

- **Waiting screen.** One H.264 still at the car's resolution, with the MD5 the dongle actually checks. A normal `md5` hex string fails that check, and the dongle deletes the file and shows the old screen again.
- **Flash.** Upload first. Nothing is installed until `--commit`.
- **Version.** `--verify` joins the dongle and prints its version. It does not install anything.
- **Logs.** `--logs` saves the dongle's log zip under `logs_latest/`.
- **Restore.** `--restore` sends the stock package back.
- **Bench test.** `simulate_car.py` runs the dongle's MIPS code on the package you built and decodes the frame.

## Requirements

- macOS, for the flasher (`networksetup`). Building and the simulator do not need the dongle.
- Python 3, Pillow (`pip install pillow`), ffmpeg, and `rsvg-convert` (librsvg) for the default Kia picture.

## Stock package

The screen package is the dongle's own firmware with one library patched and one frame added. That stock file is not in this repo. Put your copy at:

```text
vendor/ax_202610081657.bin
```

It is a GNU tar. The builder refuses anything whose MD5 is not `fa902131b3c7a11fdd00012b8baceb5a`.

## Build

```bash
git clone https://github.com/dhinic/carplay-dongle.git
cd carplay-dongle
python3 build_splash.py
```

Another picture, at another size:

```bash
python3 build_splash.py --image photo.png --caption "" --width 1920 --height 720
```

Width and height have to be the resolution the car negotiates. The dongle only plays the folder that matches, `u<width>x<height>`. This writes `dist/screen.tar` and `dist/stock.tar`.

## Wi-Fi name

`flash_dongle.sh` defaults to SSID `smartBOX-8F47`, password `88888888`, address `192.168.1.101`.

`smartBOX-8F47` is the network **one** EKIY unit broadcasts. It is not a universal name. Each dongle emits its own `smartBOX-` name: it is printed on the unit, and it shows up as a Wi-Fi network when the dongle has USB power. Before you flash, set `DONGLE_SSID` to the name your dongle is actually emitting. If you leave the default and yours is different, the script joins the wrong network.

```bash
DONGLE_SSID=smartBOX-ABCD DONGLE_PASS=88888888 ./flash_dongle.sh
```

`88888888` is the password these units ship with, unless you changed it.

## Flash, version, logs, restore

```bash
./flash_dongle.sh                 # upload dist/screen.tar, stop before install
./flash_dongle.sh --commit        # install and reboot
./flash_dongle.sh --verify        # print the version, install nothing
./flash_dongle.sh --logs          # save logs
./flash_dongle.sh --restore --commit
```

The first flash command waits for `file check success` and does not install. `--commit` installs and reboots.

## Check it before the car

```bash
python3 simulate_car.py
```

The script boots `dist/screen.tar`, runs `check_md5` and the screen-record path from `libSdCommon.so`, and decodes the frame. It also shows that a normal MD5 hex string is rejected.

## How the picture gets onto the screen

The car never sees a PNG. The dongle plays `ui_000.h264` from `/usr/data/lib/u<width>x<height>/` and checks `ui_000.md5` first. If the check fails, it deletes the file and records the old UI off the framebuffer instead.

Two details in that check matter:

- The MD5 file has to be the digest the dongle computes, not the usual 32 hex characters. Each byte is loaded with a signed `lb`, so any byte `>= 0x80` is printed as eight hex digits. `build_splash.py` writes that form.
- The library looks for the file under `/tmp/h264/uiresWxH/` until those two strings are patched to `/usr/data/lib/uWxH/`. The patch is the same length, in place.

On a 1920×720 screen the player has a save count of 1, so this is one still, resent whenever the car asks for a keyframe. It is not a GIF or a video. A second file is only played at 800×480.

## Limitations

- Tried in one car: EKIY, platform AX1800M, `custom: suding`, Kia Sportage NQ5 at 1920×720. Other sizes can be packed; they have not been tried on a head unit.
- The flasher talks to the dongle's update pages. It does not touch the phone's CarPlay session. After the phone connects, the car shows the phone, not this picture.
- Not affiliated with Kia, Apple, or EKIY. CarPlay is Apple's. The Kia emblem in the default picture is Kia's.

## License

MIT. See [LICENSE](LICENSE).
