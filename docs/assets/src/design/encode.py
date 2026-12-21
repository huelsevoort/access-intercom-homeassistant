#!/usr/bin/env python3
"""Encode the PNG screenshots: WebP for the README, optimised PNG for the preview."""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image

LOSSLESS_LIMIT = 110_000


def encode(source: Path, target: Path) -> None:
    """Keep flat drawings lossless; use high-quality lossy WebP for the renders."""
    image = Image.open(source)
    if target.suffix == ".png":
        image.convert("RGB").save(target, optimize=True)
        return
    image.save(target, lossless=True, quality=100, method=6)
    if target.stat().st_size > LOSSLESS_LIMIT:
        image.save(target, quality=95, method=6, use_sharp_yuv=True)


if __name__ == "__main__":
    for source, target in zip(sys.argv[1::2], sys.argv[2::2], strict=True):
        encode(Path(source), Path(target))
