from __future__ import annotations

import struct
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, QRectF
from PySide6.QtGui import QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

ROOT = Path(__file__).resolve().parent
SIZES = (16, 32, 48, 64, 128, 256)


def render_png(renderer: QSvgRenderer, size: int) -> bytes:
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()

    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
        raise RuntimeError("Could not open PNG image buffer.")
    if not image.save(buffer, "PNG"):
        raise RuntimeError("Could not render the application icon.")
    return bytes(buffer.data())


def main() -> None:
    renderer = QSvgRenderer(str(ROOT / "app-icon.svg"))
    if not renderer.isValid():
        raise RuntimeError("The application SVG icon is invalid.")

    frames = [(size, render_png(renderer, size)) for size in SIZES]
    (ROOT / "app-icon.png").write_bytes(frames[-1][1])

    offset = 6 + 16 * len(frames)
    entries = []
    image_data = []
    for size, png in frames:
        dimension = size if size < 256 else 0
        entries.append(
            struct.pack(
                "<BBBBHHII",
                dimension,
                dimension,
                0,
                0,
                1,
                32,
                len(png),
                offset,
            )
        )
        image_data.append(png)
        offset += len(png)

    header = struct.pack("<HHH", 0, 1, len(frames))
    (ROOT / "app-icon.ico").write_bytes(header + b"".join(entries + image_data))


if __name__ == "__main__":
    main()
