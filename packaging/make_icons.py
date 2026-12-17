"""Draw the app icon (same design as static/icon.svg) and save .png, .ico and .icns."""

import sys
from pathlib import Path

from PIL import Image, ImageDraw

DARK, MINT = (19, 38, 31, 255), (143, 227, 190, 255)


def draw(size: int = 1024) -> Image.Image:
    s = size / 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, size - 1, size - 1), radius=int(14 * s), fill=DARK)
    w = int(5 * s)
    for y, x2 in ((20, 46), (30, 46), (40, 34)):
        d.line((18 * s, y * s, x2 * s, y * s), fill=MINT, width=w)
        for x in (18, x2):
            d.ellipse(((x * s) - w / 2, (y * s) - w / 2, (x * s) + w / 2, (y * s) + w / 2), fill=MINT)
    d.ellipse((38 * s, 36 * s, 52 * s, 50 * s), fill=MINT)
    return img


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "build/icons")
    out.mkdir(parents=True, exist_ok=True)
    img = draw()
    img.save(out / "icon.png")
    img.save(out / "icon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    img.save(out / "icon.icns")
    print(out)
