#!/usr/bin/env python3
"""Build a waiting-screen firmware tar for an AX1800M (SuDing) CarPlay dongle."""

import argparse
import ctypes
import hashlib
import io
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from PIL import Image

ROOT = Path(__file__).resolve().parent
VENDOR_TAR = ROOT / "vendor" / "ax_202610081657.bin"
VENDOR_MD5 = "fa902131b3c7a11fdd00012b8baceb5a"
WIDTH, HEIGHT = 1920, 720

# Official 2021+ Kia emblem vector path (viewBox 0..24, y=9.176..14.824)
KIA_PATH = (
    "M13.923 14.175c0 .046.015.072.041.072a.123.123 0 0 0 .058-.024l7.48-4.854"
    "a.72.72 0 0 1 .432-.13h1.644c.252 0 .422.168.422.42v3.139c0 .38-.084.6-.42.801"
    "l-1.994 1.2a.137.137 0 0 1-.067.024c-.024 0-.048-.019-.048-.088v-3.663"
    "c0-.043-.012-.071-.041-.071a.113.113 0 0 0-.058.024l-5.466 3.551a.733.733 0 0 1-.42.127"
    "h-3.624c-.254 0-.422-.168-.422-.422V9.757c0-.033-.015-.064-.044-.064"
    "a.118.118 0 0 0-.057.024L7.732 11.88c-.036.024-.046.041-.046.058 0 .014.008.029.032.055"
    "l2.577 2.575c.034.034.058.06.058.089 0 .024-.039.043-.084.043H7.94"
    "c-.183 0-.324-.026-.423-.125l-1.562-1.56a.067.067 0 0 0-.048-.024.103.103 0 0 0-.048.015"
    "l-2.61 1.57a.72.72 0 0 1-.423.122H.425C.168 14.7 0 14.53 0 14.279v-3.08"
    "c0-.38.084-.6.422-.8L2.43 9.192a.103.103 0 0 1 .052-.016c.032 0 .048.03.048.1V13.4"
    "c0 .043.01.063.041.063a.144.144 0 0 0 .06-.024L9.407 9.36a.733.733 0 0 1 .446-.124"
    "h3.648c.252 0 .422.168.422.42l-.002 4.518z"
)


def render_default_kia_splash(out_png: Path, caption: str = "Connecting CarPlay\u2026") -> None:
    logo_w = 432.0 * WIDTH / 1920.0
    scale = logo_w / 24.0
    tx = (WIDTH - logo_w) / 2.0
    ty = 318.0 * HEIGHT / 720.0 - 12.0 * scale

    caption_el = ""
    if caption:
        caption_y = round(448 * HEIGHT / 720)
        caption_el = (
            f'<text x="{WIDTH / 2}" y="{caption_y}" text-anchor="middle" '
            'fill="#8E8E93" font-family="Helvetica Neue, -apple-system, Arial, sans-serif" '
            f'font-size="25" font-weight="400" letter-spacing="1.2">{caption}</text>'
        )

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}">
  <rect width="{WIDTH}" height="{HEIGHT}" fill="#000000"/>
  <g transform="translate({tx:.3f}, {ty:.3f}) scale({scale:.4f})">
    <path d="{KIA_PATH}" fill="#FFFFFF"/>
  </g>
  {caption_el}
</svg>
"""
    svg_path = out_png.with_suffix(".svg")
    svg_path.write_text(svg, encoding="utf-8")
    subprocess.run(["rsvg-convert", "-w", str(WIDTH), "-h", str(HEIGHT), str(svg_path), "-o", str(out_png)], check=True)


def normalize_input_image(src: Path, dst: Path) -> None:
    with Image.open(src) as im:
        im = im.convert("RGB")
        if im.size != (WIDTH, HEIGHT):
            # Fit inside the target frame on pure black without stretching aspect ratio
            canvas = Image.new("RGB", (WIDTH, HEIGHT), (0, 0, 0))
            im.thumbnail((WIDTH, HEIGHT), Image.Resampling.LANCZOS)
            canvas.paste(im, ((WIDTH - im.width) // 2, (HEIGHT - im.height) // 2))
            im = canvas
        im.save(dst, format="PNG")


def parse_annexb_nals(data: bytes) -> list[tuple[int, bytes]]:
    nals: list[tuple[int, bytes]] = []
    i, n = 0, len(data)
    while i < n:
        if data[i : i + 4] == b"\x00\x00\x00\x01":
            sc = 4
        elif data[i : i + 3] == b"\x00\x00\x01":
            sc = 3
        else:
            i += 1
            continue
        j = i + sc
        while j < n:
            if data[j : j + 4] == b"\x00\x00\x00\x01" or data[j : j + 3] == b"\x00\x00\x01":
                break
            j += 1
        payload = data[i + sc : j]
        nals.append((payload[0] & 0x1F, payload))
        i = j
    return nals


def encode_dongle_h264(png_path: Path) -> bytes:
    """Encode one High@L3.1 IDR frame matching ScreenRecord's ui_000.h264 layout."""
    with tempfile.NamedTemporaryFile(suffix=".h264") as tmp:
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(png_path),
                "-frames:v", "1",
                "-pix_fmt", "yuv420p",
                "-c:v", "libx264",
                "-preset", "slow",
                "-tune", "zerolatency",
                "-crf", "12",
                "-profile:v", "high",
                "-level:v", "3.1",
                "-x264-params", "bframes=0:ref=1:sliced-threads=0:threads=1",
                "-f", "h264", tmp.name,
            ],
            check=True,
        )
        raw = Path(tmp.name).read_bytes()

    # ScreenRecord strips SEI (type 6) and writes 4-byte start codes for SPS (7), PPS (8), IDR (5)
    kept = [payload for ntype, payload in parse_annexb_nals(raw) if ntype in (7, 8, 5)]
    types = [p[0] & 0x1F for p in kept]
    assert types == [7, 8, 5], f"Expected [SPS(7), PPS(8), IDR(5)], got {types}"
    return b"".join(b"\x00\x00\x00\x01" + p for p in kept)


def sim_get_sps_pps_size(h264_bytes: bytes) -> int:
    """Exact replica of libSdUtils.so::get_sps_pps_size(buf)."""
    total = 0
    for ntype, payload in parse_annexb_nals(h264_bytes):
        if ntype == 7:
            total += 4 + len(payload)
        elif ntype == 8:
            total += 4 + len(payload)
            return total
    return 0


def suding_signed_md5_hex(data: bytes) -> bytes:
    """Match libSdCommon.so's signed-char MIPS `lb` + sprintf('%02x'*16) MD5 bug."""
    return "".join(
        f"{ctypes.c_uint32(ctypes.c_int8(b).value).value:02x}"
        for b in hashlib.md5(data).digest()
    ).encode("ascii")


def sim_suding_check_md5(h264_bytes: bytes, md5_file_bytes: bytes) -> bool:
    """Exact replica of libSdCommon.so::check_md5 (0x6cb0..0x7004)."""
    buf_from_file = md5_file_bytes[:32].ljust(32, b"\x00")
    buf_computed = suding_signed_md5_hex(h264_bytes)[:32].ljust(32, b"\x00")
    return buf_computed == buf_from_file


def patch_libsdcommon(orig: bytes) -> bytes:
    """In-place replace '/tmp/h264/' + '%s/uires%dx%d/' -> '/usr/data/' + '%s/lib/u%dx%d/'."""
    # Path strings are fixed width. The WxH numbers are filled in at runtime by the dongle.
    old_base = b"/tmp/h264/\x00\x00"
    new_base = b"/usr/data/\x00\x00"
    old_fmt = b"%s/uires%dx%d/\x00\x00"
    new_fmt = b"%s/lib/u%dx%d/\x00\x00"

    assert len(old_base) == len(new_base) == 12
    assert len(old_fmt) == len(new_fmt) == 16
    assert orig.count(old_base) == 1, "Expected exactly 1 '/tmp/h264/' string"
    assert orig.count(old_fmt) == 1, "Expected exactly 1 '%s/uires%dx%d/' string"

    patched = orig.replace(old_base, new_base, 1).replace(old_fmt, new_fmt, 1)
    assert len(patched) == len(orig)
    diffs = [i for i, (a, b) in enumerate(zip(orig, patched)) if a != b]
    assert min(diffs) >= 0x14984 and max(diffs) < 0x149A0, f"Unexpected diff range: {diffs}"
    return patched


def add_gnu_member(tf: tarfile.TarFile, name: str, data: bytes | None, mtime: int, is_dir: bool = False) -> None:
    ti = tarfile.TarInfo(name=name)
    ti.mode = 0o777
    ti.uid = 0
    ti.gid = 0
    ti.uname = ""
    ti.gname = ""
    ti.mtime = mtime
    if is_dir:
        ti.type = tarfile.DIRTYPE
        ti.size = 0
        tf.addfile(ti)
    else:
        assert data is not None
        ti.type = tarfile.REGTYPE
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))


def main() -> None:
    global WIDTH, HEIGHT
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--image", type=Path, help="Picture to show. Default is a Kia splash.")
    ap.add_argument("--caption", default="Connecting CarPlay\u2026", help="Subtitle under the default logo (empty string for none)")
    ap.add_argument("--width", type=int, default=WIDTH, help="Screen width. Must match the car (default 1920).")
    ap.add_argument("--height", type=int, default=HEIGHT, help="Screen height. Must match the car (default 720).")
    args = ap.parse_args()
    if args.width < 2 or args.height < 2 or args.width % 2 or args.height % 2:
        raise SystemExit("Width and height must be even and at least 2.")
    WIDTH, HEIGHT = args.width, args.height

    if not VENDOR_TAR.is_file():
        raise SystemExit(
            f"Missing {VENDOR_TAR.relative_to(ROOT)}.\n"
            "The stock AX1800M package is not in this repo. "
            f"Place your own copy there (MD5 {VENDOR_MD5})."
        )
    vendor_bytes = VENDOR_TAR.read_bytes()
    assert hashlib.md5(vendor_bytes).hexdigest() == VENDOR_MD5, "Vendor base tar MD5 mismatch!"

    assets_dir = ROOT / "assets"
    dist_dir = ROOT / "dist"
    assets_dir.mkdir(exist_ok=True)
    dist_dir.mkdir(exist_ok=True)

    splash_png = assets_dir / f"splash_{WIDTH}x{HEIGHT}.png"
    if args.image:
        normalize_input_image(args.image, splash_png)
    else:
        render_default_kia_splash(splash_png, caption=args.caption)

    h264_bytes = encode_dongle_h264(splash_png)
    h264_md5 = suding_signed_md5_hex(h264_bytes)

    # Self-check 1: verify get_sps_pps_size + IDR split + SuDing signed-char check_md5
    sps_pps_len = sim_get_sps_pps_size(h264_bytes)
    assert sps_pps_len >= 24, f"Invalid SPS+PPS length: {sps_pps_len}"
    assert h264_bytes[sps_pps_len : sps_pps_len + 5] in (b"\x00\x00\x00\x01\x65", b"\x00\x00\x00\x01\x25")
    assert sim_suding_check_md5(h264_bytes, h264_md5), "SuDing signed-char MD5 check failed!"

    # Self-check 2: decode the H.264 stream back to PNG and verify the frame size
    h264_out = dist_dir / "ui_000.h264"
    decoded_png = dist_dir / "decoded.png"
    h264_out.write_bytes(h264_bytes)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(h264_out), str(decoded_png)], check=True)
    with Image.open(decoded_png) as dec_im:
        assert dec_im.size == (WIDTH, HEIGHT), f"Decoded frame size mismatch: {dec_im.size}"

    # Patched libSdCommon.so plus u{W}x{H}/ui_000.h264 and ui_000.md5
    out_tar = dist_dir / "screen.tar"
    with tarfile.open(fileobj=io.BytesIO(vendor_bytes), mode="r:") as src_tf, \
         tarfile.open(out_tar, mode="w:", format=tarfile.GNU_FORMAT) as dst_tf:
        mtime = 1791449869
        for m in src_tf.getmembers():
            mtime = m.mtime
            fobj = src_tf.extractfile(m)
            assert fobj is not None
            payload = fobj.read()
            if m.name == "libSdCommon.so":
                payload = patch_libsdcommon(payload)
            add_gnu_member(dst_tf, m.name, payload, m.mtime)

        res_dir = f"u{WIDTH}x{HEIGHT}"
        add_gnu_member(dst_tf, res_dir, None, mtime, is_dir=True)
        add_gnu_member(dst_tf, f"{res_dir}/ui_000.h264", h264_bytes, mtime)
        add_gnu_member(dst_tf, f"{res_dir}/ui_000.md5", h264_md5, mtime)

    # Self-check 3: verify GNU tar header magic and zero PAX/AppleDouble clutter
    tar_raw = out_tar.read_bytes()
    assert tar_raw[257:265] == b"ustar  \x00", f"Expected GNU ustar header, got {tar_raw[257:265]!r}"
    with tarfile.open(out_tar, mode="r:") as chk_tf:
        names = chk_tf.getnames()
        assert all(not n.startswith(("PaxHeader", "._", "/")) and ".." not in n for n in names), names

    restore_tar = dist_dir / "stock.tar"
    shutil.copyfile(VENDOR_TAR, restore_tar)

    print(f"Splash PNG:      {splash_png} ({WIDTH}x{HEIGHT})")
    print(f"Decoded verify:  {decoded_png} ({WIDTH}x{HEIGHT})")
    print(f"H.264 IDR frame: {len(h264_bytes):,} bytes (SPS+PPS={sps_pps_len}B, SuDing MD5[:32]={h264_md5[:32].decode()})")
    print(f"Custom FW tar:   {out_tar} ({len(tar_raw):,} bytes, MD5={hashlib.md5(tar_raw).hexdigest()})")
    print(f"Stock restore:   {restore_tar} ({len(vendor_bytes):,} bytes, MD5={VENDOR_MD5})")


if __name__ == "__main__":
    main()
