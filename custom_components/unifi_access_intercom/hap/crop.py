"""The part of the portrait picture that previews show."""

from __future__ import annotations

import io
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Self

from PIL import Image

# Smaller parts would be blurry even from the high channel.
MIN_SIZE: Final = 0.1
_ROUNDING: Final = 0.001


@dataclass(frozen=True, slots=True)
class Crop:
    """A rectangle in fractions of the picture, so it fits every channel."""

    x: float
    y: float
    width: float
    height: float

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Self:
        """Read a stored or submitted rectangle; ValueError if it is none."""
        values = []
        for key in ("x", "y", "width", "height"):
            value = data.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                msg = f"{key} is not a number"
                raise ValueError(msg)  # noqa: TRY004 - one error for bad input
            values.append(round(float(value), 4))
        x, y, width, height = values
        # Written so that NaN fails too.
        if not (
            x >= 0
            and y >= 0
            and width >= MIN_SIZE
            and height >= MIN_SIZE
            and x + width <= 1 + _ROUNDING
            and y + height <= 1 + _ROUNDING
        ):
            msg = "the rectangle is not inside the picture"
            raise ValueError(msg)
        return cls(x, y, min(width, 1 - x), min(height, 1 - y))

    def as_dict(self) -> dict[str, float]:
        """Return what ``from_dict`` reads."""
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}

    def ffmpeg_filter(self) -> str:
        """Cut the rectangle out, whatever the size of the input."""
        return (
            f"crop=iw*{self.width:.4f}:ih*{self.height:.4f}"
            f":iw*{self.x:.4f}:ih*{self.y:.4f}"
        )

    def box(self, width: int, height: int) -> tuple[int, int, int, int]:
        """Left, top, right, bottom in pixels of a picture of that size."""
        return (
            round(self.x * width),
            round(self.y * height),
            round((self.x + self.width) * width),
            round((self.y + self.height) * height),
        )


def cut_middle(image: bytes, width: int, height: int) -> bytes:
    """Cut a JPEG to the shape of ``width`` x ``height`` (in an executor).

    The middle over the full width stays, as when a tile is filled with it.
    """
    with Image.open(io.BytesIO(image)) as picture:
        lines = min(picture.height, round(picture.width * height / width))
        top = (picture.height - lines) // 2
        out = io.BytesIO()
        cut = picture.crop((0, top, picture.width, top + lines))
        cut.save(out, "JPEG", quality=90)
    return out.getvalue()


def crop_jpeg(image: bytes, crop: Crop) -> bytes:
    """Cut a JPEG (in an executor)."""
    with Image.open(io.BytesIO(image)) as picture:
        cut = picture.crop(crop.box(*picture.size))
        out = io.BytesIO()
        cut.save(out, "JPEG", quality=90)
    return out.getvalue()
