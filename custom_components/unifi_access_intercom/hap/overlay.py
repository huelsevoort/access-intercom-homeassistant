"""Info cards drawn into the picture: what they look like and where they sit.

One layout serves every picture, from a 640x360 notification to the portrait
live view: a card's position is its share of the free room, so it can never
leave the picture and a card in a corner stays in that corner; its size
follows the picture's shorter side.

Drawing is slow (Pillow) and belongs in an executor. Fonts and icons are in
``overlay_art`` with their licences (Inter, Lucide).
"""

from __future__ import annotations

import asyncio
import io
import itertools
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Final, Self

from PIL import Image, ImageDraw, ImageFont

_LOGGER = logging.getLogger(__name__)

ART: Final = Path(__file__).parent / "overlay_art"

MIN_SCALE: Final = 0.5
MAX_SCALE: Final = 2.5
JPEG_QUALITY: Final = 88

# All lengths below are pixels of a picture whose shorter side has this many.
UNIT: Final = 360
MARGIN: Final = 10
PADDING: Final = 11
TILE: Final = 36
TILE_RADIUS: Final = 6
ICON: Final = 22
GAP: Final = 10
RADIUS: Final = 10
TITLE_SIZE: Final = 15
TEXT_SIZE: Final = 12.5
LINE_GAP: Final = 5
BAR: Final = 3
# Drawn this much bigger and scaled down, for smooth edges.
OVERSAMPLE: Final = 3
MIN_WIDTH: Final = 60
# Seconds of video for which a live view has its cards in advance. A busy
# Home Assistant may pause this long before the video does.
LEAD_S: Final = 4

BACKGROUND: Final = (28, 30, 35, 236)
BORDER: Final = (58, 61, 69, 255)
TITLE: Final = (255, 255, 255, 255)
TEXT: Final = (178, 182, 191, 255)


class Tone(StrEnum):
    """The colour of a card's icon tile."""

    PLAIN = "plain"
    ACTIVE = "active"
    GOOD = "good"
    WARNING = "warning"


TILES: Final = {
    Tone.PLAIN: (52, 55, 62, 255),
    Tone.ACTIVE: (0, 111, 255, 255),
    Tone.GOOD: (36, 161, 84, 255),
    Tone.WARNING: (214, 120, 0, 255),
}


@dataclass(frozen=True, slots=True)
class Place:
    """Where a card sits: shares of the free room (0 to 1), and its size."""

    x: float
    y: float
    scale: float = 1.0

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Self:
        """Read a stored or submitted place; ValueError if it is none."""
        values = []
        for key, low, high in (
            ("x", 0, 1),
            ("y", 0, 1),
            ("scale", MIN_SCALE, MAX_SCALE),
        ):
            value = data.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                msg = f"{key} is not a number"
                raise ValueError(msg)  # noqa: TRY004 - one error for bad input
            if not low <= value <= high:  # NaN fails too
                msg = f"{key} is not between {low} and {high}"
                raise ValueError(msg)
            values.append(round(float(value), 4))
        return cls(*values)

    def as_dict(self) -> dict[str, float]:
        """Return what ``from_dict`` reads."""
        return {"x": self.x, "y": self.y, "scale": self.scale}


@dataclass(frozen=True, slots=True)
class Card:
    """What a card says."""

    icon: str
    title: str
    text: str = ""
    tone: Tone = Tone.PLAIN
    # Share of a bar under the text; None for no bar.
    progress: float | None = None


type Placed = tuple[Place, Card]


class View(StrEnum):
    """The pictures that can have cards; each has its own layout."""

    PREVIEW = "preview"
    LIVE = "live"


@dataclass(frozen=True, slots=True)
class VideoFacts:
    """What is known about the video a picture belongs to."""

    fps: int
    size: tuple[int, int] | None = None
    kbps: float | None = None


@lru_cache(maxsize=16)
def _font(name: str, size: float) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(ART / f"Inter-{name}.ttf", size)


@lru_cache(maxsize=16)
def _icon(name: str, size: int) -> Image.Image:
    with Image.open(ART / f"{name}.png") as image:
        return image.convert("L").resize((size, size), Image.Resampling.LANCZOS)


@lru_cache(maxsize=16)
def draw_card(card: Card, unit: float, max_width: int) -> Image.Image:
    """Draw a card; ``unit`` is the pixels per length unit. Do not change it."""
    s = unit * OVERSAMPLE
    title_font = _font("SemiBold", TITLE_SIZE * s)
    text_font = _font("Medium", TEXT_SIZE * s)
    # Heights of capitals: the look does not depend on which letters there are.
    title_h = -title_font.getbbox("H", anchor="ls")[1]
    text_h = -text_font.getbbox("H", anchor="ls")[1]
    text_w = max(
        title_font.getlength(card.title), text_font.getlength(card.text), MIN_WIDTH * s
    )
    if not card.text:
        text_w = title_font.getlength(card.title)
    left = (PADDING + TILE + GAP) * s
    width = round(left + text_w + (PADDING + 2) * s)
    height = round((2 * PADDING + TILE) * s)

    image = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (0, 0, width - 1, height - 1), RADIUS * s, BACKGROUND, BORDER, max(1, round(s))
    )
    tile = [round(PADDING * s), round((PADDING + TILE) * s)]
    draw.rounded_rectangle(
        (tile[0], tile[0], tile[1], tile[1]), TILE_RADIUS * s, TILES[card.tone]
    )
    icon = _icon(card.icon, round(ICON * s))
    at = round((PADDING + (TILE - ICON) / 2) * s)
    image.paste(TITLE, (at, at), icon)

    lines = title_h
    if card.text:
        lines += (LINE_GAP + 2) * s + text_h
    if card.progress is not None:
        lines += (LINE_GAP + 3 + BAR) * s
    y = (height - lines) / 2 + title_h
    draw.text((left, y), card.title, TITLE, title_font, anchor="ls")
    if card.text:
        y += (LINE_GAP + 2) * s + text_h
        draw.text((left, y), card.text, TEXT, text_font, anchor="ls")
    if card.progress is not None:
        top = y + (LINE_GAP + 3) * s
        right = left + text_w
        done = left + text_w * min(max(card.progress, 0.0), 1.0)
        shape = BAR * s / 2
        draw.rounded_rectangle((left, top, right, top + BAR * s), shape, BORDER)
        if done - left >= BAR * s:
            draw.rounded_rectangle(
                (left, top, done, top + BAR * s), shape, TILES[card.tone]
            )

    size = (max(1, round(width / OVERSAMPLE)), max(1, round(height / OVERSAMPLE)))
    if size[0] > max_width:
        size = (max_width, max(1, round(size[1] * max_width / size[0])))
    # Pillow blends transparent edges correctly when it scales RGBA.
    return image.resize(size, Image.Resampling.LANCZOS)


def place_cards(
    cards: Sequence[Placed], size: tuple[int, int]
) -> list[tuple[Image.Image, tuple[int, int]]]:
    """Draw cards for a picture of ``size`` and say where each goes."""
    unit = min(size) / UNIT
    margin = round(MARGIN * unit)
    placed = []
    for place, card in cards:
        image = draw_card(card, round(unit * place.scale, 3), size[0] - 2 * margin)
        room = [max(0, size[i] - 2 * margin - image.size[i]) for i in (0, 1)]
        at = (margin + round(place.x * room[0]), margin + round(place.y * room[1]))
        placed.append((image, at))
    return placed


def draw_on_jpeg(jpeg: bytes, cards: Sequence[Placed]) -> bytes:
    """Draw cards into a JPEG."""
    if not cards:
        return jpeg
    with Image.open(io.BytesIO(jpeg)) as source:
        picture = source.convert("RGB")
    for image, at in place_cards(cards, picture.size):
        picture.paste(image, at, image)
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=JPEG_QUALITY)
    return out.getvalue()


def card_png(card: Card, unit: float) -> bytes:
    """Return one card by itself, for the page where cards are placed."""
    out = io.BytesIO()
    draw_card(card, unit, 10_000).save(out, "PNG")
    return out.getvalue()


class LiveLayer:
    """The cards of a live view as a stream of pictures for ffmpeg.

    ffmpeg shows the k-th picture during the k-th second of the video, and
    holds the video until it has the next one. So they are sent ahead, each
    drawn for the time at which it will be seen.
    """

    def __init__(
        self,
        cards: Callable[[float], Sequence[Placed]],
        size: tuple[int, int],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """``cards`` gets the time (Unix) at which they will be seen."""
        self._cards = cards
        self._size = size
        self._clock = clock
        self._drawn: list[Placed] = []
        self._png = b""
        # Only the strip with cards is laid over the video: less to blend.
        self._top = 0
        self._bottom = size[1]

    @property
    def top(self) -> int:
        """The line of the video where the pictures start."""
        return self._top

    async def async_prepare(self) -> bool:
        """Draw the first picture; False if there is nothing to show."""
        cards = list(self._cards(self._clock()))
        if not cards:
            return False
        await asyncio.get_running_loop().run_in_executor(None, self._first, cards)
        return True

    def _first(self, cards: list[Placed]) -> None:
        spots = place_cards(cards, self._size)
        self._top = min(at[1] for _, at in spots) // 2 * 2
        self._bottom = max(at[1] + image.height for image, at in spots)
        self._draw(cards)

    def _draw(self, cards: list[Placed]) -> None:
        layer = Image.new("RGBA", (self._size[0], self._bottom - self._top))
        for image, (x, y) in place_cards(cards, self._size):
            layer.alpha_composite(image, (x, y - self._top))
        out = io.BytesIO()
        layer.save(out, "PNG", compress_level=1)
        self._png, self._drawn = out.getvalue(), cards

    async def async_feed(self, pipe: asyncio.StreamWriter) -> None:
        """Send pictures until ffmpeg ends."""
        loop = asyncio.get_running_loop()
        started, wall = loop.time(), self._clock()
        for second in itertools.count():
            await asyncio.sleep(max(0.0, started + second - LEAD_S - loop.time()))
            try:
                cards = list(self._cards(wall + second))
                if cards != self._drawn:
                    await loop.run_in_executor(None, self._draw, cards)
            except Exception:
                # The video waits for the next picture: send the last one.
                _LOGGER.exception("The info cards of a live view stay as they are")
            if pipe.is_closing():
                return
            try:
                pipe.write(self._png)
                await pipe.drain()
            except OSError:  # ffmpeg is gone
                return
