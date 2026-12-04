"""Собрать packaging/AppIcon.icns из исходной картинки логотипа.

Логотип вписывается в сетку иконок macOS: холст 1024×1024, тело иконки
824×824 по центру (по 100 px прозрачного поля с каждой стороны), как у
системных иконок начиная с Big Sur. Затем iconutil собирает .icns из набора
размеров 16…1024.

    .venv/bin/python scripts/build_icon.py packaging/AppIcon-source.webp

Нужен Pillow (есть в .venv) и iconutil (Xcode Command Line Tools).
"""
from __future__ import annotations

import argparse
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

REPO = Path(__file__).resolve().parent.parent
CANVAS = 1024
BODY = 824
SIZES = (16, 32, 128, 256, 512)


def master(src: Path) -> Image.Image:
    """Холст 1024 с логотипом, вписанным в 824 по центру."""
    art = Image.open(src).convert("RGBA")
    bbox = art.getchannel("A").getbbox()
    if bbox:
        art = art.crop(bbox)  # без прозрачных полей исходника
    scale = BODY / max(art.size)
    art = art.resize((round(art.width * scale), round(art.height * scale)), Image.LANCZOS)
    canvas = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    canvas.paste(art, ((CANVAS - art.width) // 2, (CANVAS - art.height) // 2), art)
    return canvas


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("source", type=Path, help="картинка логотипа (PNG/WebP с прозрачностью)")
    ap.add_argument("--out", type=Path, default=REPO / "packaging/AppIcon.icns")
    a = ap.parse_args()

    img = master(a.source)
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "AppIcon.iconset"
        iconset.mkdir()
        for size in SIZES:
            img.resize((size, size), Image.LANCZOS).save(iconset / f"icon_{size}x{size}.png")
            img.resize((size * 2, size * 2), Image.LANCZOS).save(
                iconset / f"icon_{size}x{size}@2x.png"
            )
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(a.out)], check=True)
    print(f"[icon] {a.out}")


if __name__ == "__main__":
    main()
