# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow>=12", "resvg-py>=0.3", "uharfbuzz>=0.50"]
# ///
"""Build the flowcharts (SVG) and step pictures (WebP) in ``docs/assets``.

Run from anywhere: ``uv run docs/assets/src/diagrams/build.py``. Needs the Inter
OTF files; ``INTER_DIR`` names their folder if it is not the Debian one.
"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import flowcharts
import resvg_py
import steps
from kit import DARK, LIGHT
from PIL import Image

ASSETS = Path(__file__).resolve().parents[2]


def main() -> None:
    """Write every file in both themes."""
    for name, build in flowcharts.BUILDERS.items():
        for theme in (LIGHT, DARK):
            path = ASSETS / f"diagram-{name}-{theme.name}.svg"
            path.write_text(build(theme).svg(), encoding="utf-8")
    for name, build in steps.BUILDERS.items():
        for theme in (LIGHT, DARK):
            png = resvg_py.svg_to_bytes(svg_string=build(theme).svg(), zoom=2)
            path = ASSETS / f"step-{name}-{theme.name}.webp"
            with Image.open(BytesIO(png)) as image:
                image.save(path, lossless=True, method=6)


if __name__ == "__main__":
    main()
