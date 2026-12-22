"""How the owner wants the picture: brighter, softer, more colourful, ...

A ``Look`` is six sliders. It becomes ffmpeg filters, the same ones for a still
picture and for a live view, so a preview shows what the live view will look
like. ``best`` finds good values for a picture by itself.
"""

from __future__ import annotations

import io
import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from typing import Final, Self

import numpy as np
from PIL import Image

from .crop import Crop

LIMIT: Final = 100
# Black of a video with limited range, and how many steps up to white.
BLACK: Final = 16
LEVELS: Final = 219
# These only go up from "leave it alone".
ONE_SIDED: Final = frozenset({"sharpness", "denoise"})


@dataclass(frozen=True, slots=True)
class Look:
    """Sliders from -100 or 0 to 100; 0 leaves the picture alone."""

    brightness: int = 0
    shadows: int = 0
    contrast: int = 0
    saturation: int = 0
    sharpness: int = 0
    denoise: int = 0

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Self:
        """Read stored or submitted values; ValueError if they are none."""
        values = {}
        for slider in fields(cls):
            value = data.get(slider.name, 0)
            low = 0 if slider.name in ONE_SIDED else -LIMIT
            if isinstance(value, bool) or not isinstance(value, int):
                msg = f"{slider.name} is not a whole number"
                raise ValueError(msg)  # noqa: TRY004
            if not low <= value <= LIMIT:
                msg = f"{slider.name} is not between {low} and {LIMIT}"
                raise ValueError(msg)
            values[slider.name] = value
        return cls(**values)

    def as_dict(self) -> dict[str, int]:
        """Return what ``from_dict`` reads."""
        return asdict(self)

    def towards(self, other: Look, share: float) -> Look:
        """Return a look on the way to another one."""
        mine, theirs = self.as_dict(), other.as_dict()
        return Look(**{k: round(v + (theirs[k] - v) * share) for k, v in mine.items()})

    def is_close(self, other: Look, most: int) -> bool:
        """Whether no slider differs by more than ``most``."""
        theirs = other.as_dict()
        return all(abs(v - theirs[k]) <= most for k, v in self.as_dict().items())

    # ------------------------------------------------------------ brightness ---

    @property
    def _steps(self) -> tuple[float, float, float]:
        """Exponent, shadow lift and contrast; each keeps dark below bright."""
        lift = self.shadows / LIMIT * (3 if self.shadows > 0 else 0.9)
        return 2 ** (-self.brightness / LIMIT), lift, self.contrast / LIMIT * 0.95

    def tone(self, value: float) -> float:
        """Return what becomes of a brightness from 0 to 1; black and white stay."""
        exponent, lift, contrast = self._steps
        value = math.pow(value, exponent)
        value += lift * value * (1 - value) ** 4
        return value + contrast * (2 * value - 1) * value * (1 - value)

    def tone_expression(self, value: str) -> str:
        """Write ``tone`` of an expression for ffmpeg."""
        if not (self.brightness or self.shadows or self.contrast):
            return value
        exponent, lift, contrast = self._steps
        return (
            f"(st(0,pow(clip({value},0,1),{exponent:.4f}));"
            f"st(0,ld(0)+{lift:.4f}*ld(0)*pow(1-ld(0),4));"
            f"ld(0)+{contrast:.4f}*(2*ld(0)-1)*ld(0)*(1-ld(0)))"
        )

    def tone_for_chip(self) -> str | None:
        """Return the tone for ``chip.py``, None if it has nothing to do.

        The chip has one curve for brightness and colours (see ``Toner``). So
        the colours start where the curve gives the middle back, and are drawn
        out so that they end up as near as possible to where they should.
        """
        if not (self.brightness or self.shadows or self.contrast or self.saturation):
            return None
        at = np.minimum(np.arange(33) * 2048, 0xFFFF) / 0xFFFF * 255
        curve = [
            v
            if v <= BLACK
            else BLACK + LEVELS * self.tone(min(1, (v - BLACK) / LEVELS))
            for v in at.tolist()
        ]
        middle = float(np.interp(128, curve, at))
        away = np.arange(-40, 41)
        # Most colours are pale: those count more.
        weight = np.exp(-((away / 20) ** 2))
        gains = np.arange(0, 6, 0.01)
        got = np.interp(middle + gains[:, None] * away, at, curve)
        wrong = ((got - 128 - self.colour * away) ** 2 * weight).sum(axis=1)
        return json.dumps(
            {
                "curve": [round(v / 255 * 0xFFFF) for v in curve],
                "gain": round(float(gains[wrong.argmin()]), 2),
                "middle": round(middle, 2),
            }
        )

    @property
    def colour(self) -> float:
        """How many times as colourful the picture gets."""
        return 1 + self.saturation / LIMIT

    # --------------------------------------------------------------- filters ---

    def filters(self, *, live: bool = False) -> list[str]:
        """Return the ffmpeg filters for ``yuv420p`` with limited range.

        A ``live`` view is not sharpened: that takes too long.
        """
        out = []
        if self.denoise:
            space, time = (most * self.denoise / LIMIT for most in (6, 9))
            out.append(f"hqdn3d={space:.1f}:{space:.1f}:{time:.1f}:{time:.1f}")
        if self.brightness or self.shadows or self.contrast or self.saturation:
            y = f"16.5+219*{self.tone_expression('(val-16)/219')}"
            colour = f"clip(128.5+(val-128)*{self.colour:.2f},16,240)"
            out.append(f"lutyuv=y='{y}':u='{colour}':v='{colour}'")
        return out if live else out + self.sharpening()

    def sharpening(self) -> list[str]:
        """Return the filter that sharpens, the slowest of them, if wanted."""
        if not self.sharpness:
            return []
        return [f"unsharp=5:5:{1.5 * self.sharpness / LIMIT:.2f}:5:5:0"]


NEUTRAL: Final = Look()

# ------------------------------------------------------------------- automatic ---

# How bright the middle of the picture's brightnesses may be, at least and at most
# (0 to 1): a night should still look like one. Cameras aim for a mean of about 0.17
# in linear light; in a scene with deep shadows that is a middle of 0.28 to 0.36.
DAY_MIDDLE: Final = (0.34, 0.5)
NIGHT_MIDDLE: Final = (0.28, 0.4)
# Go only this far of the way there: a snowy yard is bright, a dusk is dark, and
# the camera has already chosen an exposure.
SHARE: Final = 0.5
MAX_BRIGHTER: Final = 30
MAX_DARKER: Final = 15
MAX_SHADOWS: Final = 25
# Brightening by this much brings out all the grain we expect.
GRAINY: Final = 60
# Below this (a quarter of the picture is darker) details drown.
DARK_QUARTER: Final = 0.2
# From darkest to brightest a clear picture spans about this much.
CLEAR_SPAN: Final = 0.85
# Mean distance from grey of a picture with healthy colours (0 to 1).
COLOURFUL: Final = 0.07
THUMBNAIL: Final = (180, 240)
# Where a visitor stands, if the owner did not say what matters.
DOOR: Final = Crop(0.1, 0.3, 0.8, 0.6)
# What the rest of the picture counts: much sky must not decide how bright the
# yard gets.
ELSEWHERE: Final = 0.2


def best(jpeg: bytes, *, night: bool, door: Crop = DOOR) -> Look:
    """Find the values that suit a picture (``night``: with the night look).

    How bright it should be depends mostly on the ``door`` part of it.
    """
    with Image.open(io.BytesIO(jpeg)) as image:
        image.draft("YCbCr", THUMBNAIL)
        small = image.convert("YCbCr").resize(THUMBNAIL, Image.Resampling.BOX)
    planes = np.asarray(small, np.float32)
    dark, bright = (float(v) for v in np.percentile(planes[..., 0], (2, 98)) / 255)
    if bright - dark < 0.02:  # noqa: PLR2004 - all one colour: nothing to see
        return Look()
    weights = np.full(planes.shape[:2], ELSEWHERE)
    left, top, right, bottom = door.box(*THUMBNAIL)
    weights[top:bottom, left:right] = 1
    quarter, middle = (
        float(v) / 255
        for v in np.percentile(
            planes[..., 0], (25, 50), weights=weights, method="inverted_cdf"
        )
    )

    least, most = NIGHT_MIDDLE if night else DAY_MIDDLE
    middle = min(max(middle, 0.01), 0.95)
    exponent = math.log(min(max(middle, least), most)) / math.log(middle)
    brightness = -LIMIT * math.log2(exponent) * SHARE
    brightness = min(max(brightness, -MAX_DARKER), MAX_BRIGHTER)

    # What the brightness leaves dark, for example a doorway against the light.
    quarter **= 2 ** (-brightness / LIMIT)
    shadows = min(max(0.0, 1 - quarter / DARK_QUARTER) * 60, MAX_SHADOWS)
    contrast = min(max(0.0, CLEAR_SPAN - (bright - dark)) * 80, 30)
    if night:
        # The night look has denoised, brightened and coloured it already.
        return Look(round(brightness), round(shadows / 2), round(contrast), 0, 10)
    colour = float(np.hypot(*(planes[..., i] - 128 for i in (1, 2))).mean()) / 128
    # Fog and dusk have little colour of their own; more would be noise.
    saturation = min(max(0.0, 1 - colour / COLOURFUL) * 30, 20) if middle > 0.1 else 0  # noqa: PLR2004
    # Brightening brings out the grain, and sharpening more of it.
    grain = max(0.0, brightness) / GRAINY
    return Look(
        round(brightness),
        round(shadows),
        round(contrast),
        round(saturation),
        round(30 - 20 * grain),
        round(30 * grain),
    )
