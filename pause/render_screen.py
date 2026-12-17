#!/usr/bin/env python3
"""Render the 480x480 screen the pause image shows on the Dial display.

The text sits inside the round display's visible circle. Run it on any machine
with Pillow and commit the resulting PNG; the image build only copies it.

    python3 pause/render_screen.py --ref 001622 \
        --font ../meticulous-dial/src/assets/fonts/abc-diatype-regular.otf
"""

import argparse
import math

from PIL import Image, ImageDraw, ImageFont

SIZE = 480
# Keep every line this far inside the round edge of the display.
EDGE_MARGIN = 36

BACKGROUND = (0, 0, 0)
TEXT = (255, 255, 255)
MUTED = (160, 160, 160)


def lines_for(ref, email):
    # (text, size, color, space before the line)
    return [
        ("Sorry for the", 30, TEXT, 0),
        ("inconvenience.", 30, TEXT, 4),
        ("We found an issue", 22, MUTED, 22),
        ("with this machine.", 22, MUTED, 4),
        ("Please contact Meticulous:", 22, MUTED, 22),
        (email, 22, TEXT, 8),
        (f"Ref: {ref}", 20, MUTED, 22),
    ]


def render(ref, email, font_path, out):
    img = Image.new("RGB", (SIZE, SIZE), BACKGROUND)
    draw = ImageDraw.Draw(img)

    rows = []
    for text, size, color, gap in lines_for(ref, email):
        font = ImageFont.truetype(font_path, size)
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        rows.append((text, font, color, gap, right - left, bottom - top, top))

    total = sum(gap + height for _, _, _, gap, _, height, _ in rows)
    y = (SIZE - total) / 2
    radius = SIZE / 2 - EDGE_MARGIN
    for text, font, color, gap, width, height, top in rows:
        y += gap
        # The narrowest point of the circle along this line must hold the text.
        dy = max(abs(y - SIZE / 2), abs(y + height - SIZE / 2))
        chord = 2 * math.sqrt(max(radius**2 - dy**2, 0))
        if width > chord:
            raise SystemExit(f"'{text}' is {width:.0f}px wide, only {chord:.0f}px fit at y={y:.0f}")
        draw.text(((SIZE - width) / 2, y - top), text, font=font, fill=color)
        y += height

    img.save(out, optimize=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ref", required=True, help="reference support asks for, e.g. the serial")
    parser.add_argument("--email", default="support@meticuloushome.com")
    parser.add_argument("--font", required=True, help="path to the Dial's abc-diatype-regular.otf")
    parser.add_argument("--out", default="pause/overlay/usr/share/meticulous-pause/pause-screen.png")
    args = parser.parse_args()
    render(args.ref, args.email, args.font, args.out)


if __name__ == "__main__":
    main()
