# /// script
# requires-python = ">=3.10"
# dependencies = ["pillow"]
# ///
"""Compose labelled screenshots side by side for a /ui-elevate review.

Usage:
  uv run ui-elevate/scripts/compose.py OUT.png [--crop LEFT,TOP,RIGHT,BOTTOM] [--scale 1.0] "Label A=a.png" "Label B=b.png" ...

When --crop is supplied, every image is cropped to that box in screenshot pixels.
When --crop is omitted, each image is used at full size and padded cleanly if
panel dimensions differ. Works zero-setup on macOS, Windows, and Linux via uv.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/SFNS.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


def load_label_font(size: int = 20) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def parse_crop(raw: str) -> tuple[int, int, int, int]:
    parts = [v.strip() for v in raw.split(",")]
    if len(parts) != 4:
        raise ValueError(f"invalid --crop {raw!r}: expected 4 comma-separated ints LEFT,TOP,RIGHT,BOTTOM")
    box = tuple(int(v) for v in parts)
    if box[2] <= box[0] or box[3] <= box[1]:
        raise ValueError(f"invalid --crop {raw!r}: RIGHT must exceed LEFT and BOTTOM must exceed TOP")
    return box


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("out", help="Output PNG path")
    parser.add_argument("--crop", help="Optional crop box LEFT,TOP,RIGHT,BOTTOM")
    parser.add_argument("--scale", type=float, default=1.0, help="Enlarge or shrink output, e.g. 2 for close-ups")
    parser.add_argument("panels", nargs="+", help='"Label=path.png"')
    args = parser.parse_args()

    try:
        box = parse_crop(args.crop) if args.crop else None
    except ValueError as exc:
        print(f"compose.py: {exc}", file=sys.stderr)
        return 2

    panels: list[tuple[str, Image.Image]] = []
    for spec in args.panels:
        label, sep, path_str = spec.partition("=")
        if not sep or not path_str:
            print(f"compose.py: bad panel {spec!r}; pass 'Label=path.png'", file=sys.stderr)
            return 2
        path = Path(path_str)
        if not path.is_file():
            print(f"compose.py: missing panel image {path_str!r} for label {label!r}", file=sys.stderr)
            return 2
        img = Image.open(path).convert("RGB")
        if box is not None:
            img = img.crop(box)
        panels.append((label, img))

    max_w = max(img.width for _, img in panels)
    max_h = max(img.height for _, img in panels)
    pad, top = 24, 44
    total_w = sum(img.width for _, img in panels) + pad * (len(panels) + 1)
    out = Image.new("RGB", (total_w, max_h + top + pad), "white")
    draw = ImageDraw.Draw(out)
    font = load_label_font(20)

    x = pad
    for label, image in panels:
        out.paste(image, (x, top))
        draw.text((x, 10), label, fill=(42, 35, 32), font=font)
        draw.rectangle((x - 1, top - 1, x + image.width, top + image.height), outline=(220, 215, 210))
        x += image.width + pad

    if args.scale != 1.0:
        out = out.resize((int(out.width * args.scale), int(out.height * args.scale)), Image.LANCZOS)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out.save(out_path)
    print(f"{out_path} {out.size[0]}x{out.size[1]} (panels={len(panels)}, max={max_w}x{max_h})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
