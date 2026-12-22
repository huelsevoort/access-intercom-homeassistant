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
import math
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import ClassVar, Final, Self

import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageDraw, ImageFont

from .chip import Bitmap, cards_message, dial_message, for_level
from .ffmpeg import Band, Dial, DialSheet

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
# A dial sits in the tile. Its point goes round once a second.
DIAL: Final = 28
DIAL_RING: Final = 11
DIAL_LINE: Final = 1.4
DIAL_POINT: Final = 2.6
DIAL_TAIL: Final = 75
DIAL_NUMBER: Final = 11
TURNS: Final = 30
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
    # A second line of text.
    more: str = ""
    # Whether a dial turns in the place of the icon, with every picture of a
    # live view. Then the card must not move: ``room`` is its longest text.
    dial: bool = False
    room: str = ""


type Placed = tuple[Place, Card]
# A drawn card and its upper left corner.
type Spot = tuple[Image.Image, tuple[int, int]]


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
    # Which of the camera's three videos it is: high, medium or low.
    channel: str | None = None
    # The size a live view was asked for, where from (``Connection``), and what
    # the owner chose for there (``Quality``).
    asked: tuple[int, int] | None = None
    connection: str | None = None
    quality: str | None = None
    # Pictures missing before the video was sent, and packets lost on the way.
    missing: int | None = None
    lost: int | None = None
    # How many devices show it. Of several, ``lost`` is the most that one lost.
    viewers: int = 1


@lru_cache(maxsize=16)
def _font(name: str, size: float) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(ART / f"Inter-{name}.ttf", size)


@lru_cache(maxsize=16)
def _icon(name: str, size: int) -> Image.Image:
    with Image.open(ART / f"{name}.png") as image:
        return image.convert("L").resize((size, size), Image.Resampling.LANCZOS)


def draw_dial(
    turn: int, size: int, colour: tuple[int, ...], over: int = OVERSAMPLE
) -> Image.Image:
    """Draw a dial on a tile of a colour: which of the ``TURNS`` it is at."""
    s = size * over / DIAL
    image = Image.new("RGB", (size * over,) * 2, colour[:3])
    draw = ImageDraw.Draw(image)

    def light(share: float) -> tuple[int, ...]:
        return tuple(round(c + (255 - c) * share) for c in colour[:3])

    middle = DIAL * s / 2
    ring, line = (DIAL_RING + DIAL_LINE / 2) * s, max(1, round(DIAL_LINE * s))
    box = (middle - ring, middle - ring, middle + ring, middle + ring)
    draw.ellipse(box, outline=light(0.3), width=line)
    angle = 360 * turn / TURNS - 90
    steps = 15
    for step in range(steps):
        start = angle - DIAL_TAIL * (1 - step / steps)
        end = start + DIAL_TAIL / steps + 1
        draw.arc(box, start, end, light(0.3 + 0.7 * step / steps), line)
    x = middle + DIAL_RING * s * math.cos(math.radians(angle))
    y = middle + DIAL_RING * s * math.sin(math.radians(angle))
    point = DIAL_POINT * s
    draw.ellipse((x - point, y - point, x + point, y + point), TITLE[:3])
    font = _font("SemiBold", round(DIAL_NUMBER * s))
    draw.text((middle, middle), str(turn + 1), TITLE[:3], font, anchor="mm")
    return image.resize((size, size), Image.Resampling.LANCZOS)


@lru_cache(maxsize=2)
def dial_turns(size: int, colour: tuple[int, ...]) -> list[NDArray[np.uint8]]:
    """Draw a whole round of a dial."""
    return [np.asarray(draw_dial(turn, size, colour)) for turn in range(TURNS)]


def _card_height(unit: float) -> int:
    """Return the height of a card; one that is too wide gets smaller."""
    return max(1, round((2 * PADDING + TILE) * unit))


@lru_cache(maxsize=16)
def draw_card(card: Card, unit: float, max_width: int) -> Image.Image:
    """Draw a card; ``unit`` is the pixels per length unit. Do not change it."""
    s = unit * OVERSAMPLE
    title_font = _font("SemiBold", TITLE_SIZE * s)
    text_font = _font("Medium", TEXT_SIZE * s)
    # Heights of capitals: the look does not depend on which letters there are.
    title_h = -title_font.getbbox("H", anchor="ls")[1]
    text_h = -text_font.getbbox("H", anchor="ls")[1]
    texts = (card.text, card.more, card.room)
    text_w = max(
        title_font.getlength(card.title),
        *(text_font.getlength(text) for text in texts),
        MIN_WIDTH * s,
    )
    if not card.text:
        text_w = title_font.getlength(card.title)
    left = (PADDING + TILE + GAP) * s
    width = round(left + text_w + (PADDING + 2) * s)
    height = _card_height(unit) * OVERSAMPLE

    image = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (0, 0, width - 1, height - 1), RADIUS * s, BACKGROUND, BORDER, max(1, round(s))
    )
    tile = [round(PADDING * s), round((PADDING + TILE) * s)]
    draw.rounded_rectangle(
        (tile[0], tile[0], tile[1], tile[1]), TILE_RADIUS * s, TILES[card.tone]
    )
    if card.dial:
        dial = draw_dial(0, round(DIAL * s), TILES[card.tone], 1)
        at = round((PADDING + (TILE - DIAL) / 2) * s)
        image.paste(dial, (at, at))
    else:
        icon = _icon(card.icon, round(ICON * s))
        at = round((PADDING + (TILE - ICON) / 2) * s)
        image.paste(TITLE, (at, at), icon)

    under = [text for text in (card.text, card.more) if text]
    lines = title_h + len(under) * ((LINE_GAP + 2) * s + text_h)
    if card.progress is not None:
        lines += (LINE_GAP + 3 + BAR) * s
    y = (height - lines) / 2 + title_h
    draw.text((left, y), card.title, TITLE, title_font, anchor="ls")
    for text in under:
        y += (LINE_GAP + 2) * s + text_h
        draw.text((left, y), text, TEXT, text_font, anchor="ls")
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

    size = (max(1, round(width / OVERSAMPLE)), _card_height(unit))
    if size[0] > max_width:
        size = (max_width, max(1, round(size[1] * max_width / size[0])))
    # Pillow blends transparent edges correctly when it scales RGBA.
    return image.resize(size, Image.Resampling.LANCZOS)


def place_cards(cards: Sequence[Placed], size: tuple[int, int]) -> list[Spot]:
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


def place_dial(cards: Sequence[Placed], spots: Sequence[Spot]) -> Dial | None:
    """Say where the dial of the drawn cards is, if one has any."""
    for (_, card), (image, (left, top)) in zip(cards, spots, strict=True):
        if card.dial:
            # What the card was drawn with, also if it was too wide.
            unit = image.height / (2 * PADDING + TILE)
            inset = (PADDING + (TILE - DIAL) / 2) * unit
            # Colours have half the resolution: even numbers.
            size = round(DIAL * unit / 2) * 2
            x, y = (round((at + inset) / 2) * 2 for at in (left, top))
            return Dial(x, y, size, TILES[card.tone])
    return None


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


def card_bands(places: Iterable[Place], size: tuple[int, int]) -> list[Band]:
    """Return the lines of a picture that cards can cover, from top to bottom.

    They hold whatever the cards say: a card with a long text can only get
    smaller, and stays within the lines of the full one.
    """
    unit = min(size) / UNIT
    margin = round(MARGIN * unit)
    lines = []
    for place in places:
        height = _card_height(round(unit * place.scale, 3))
        top = margin + round(place.y * max(0, size[1] - 2 * margin - height))
        # A line more on both sides for rounding, then even: colours have half
        # the resolution.
        lines.append((max(0, top - 1) // 2 * 2, (top + height + 2) // 2 * 2))
    bands: list[Band] = []
    for top, bottom in sorted(lines):
        if bands and top <= (end := bands[-1].top + bands[-1].height):
            start = bands.pop().top
            bands.append(Band(start, max(bottom, end) - start))
        else:
            bands.append(Band(top, bottom - top))
    return bands


class LiveLayer:
    """The cards of a live view as a stream of pictures for ffmpeg.

    ffmpeg shows the k-th picture during the k-th second of the video, and
    holds the video until it has the next one. So they are sent ahead, each
    drawn for the time at which it will be seen.
    """

    lead_s: ClassVar[int] = LEAD_S
    # Whether every second needs a picture, or only a change does.
    every_second: ClassVar[bool] = True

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
        self._data = b""
        # Only these lines are laid over the video: the less, the cheaper.
        self.bands: list[Band] = []
        # The dial of a card: it stays where it is for the whole live view.
        self.dial: Dial | None = None

    @property
    def sheet(self) -> DialSheet | None:
        """Where the pictures have all the turns of the dial: under the bands."""
        if self.dial is None:
            return None
        columns = self._size[0] // self.dial.size
        return DialSheet(self.dial, sum(b.height for b in self.bands), columns, TURNS)

    async def async_prepare(self) -> bool:
        """Draw the first picture; False if there is nothing to show."""
        cards = list(self._cards(self._clock()))
        if not cards:
            return False
        self.bands = card_bands((place for place, _ in cards), self._size)
        await asyncio.get_running_loop().run_in_executor(None, self._draw, cards)
        return True

    def _draw(self, cards: list[Placed]) -> None:
        spots = place_cards(cards, self._size)
        if not self._drawn:
            self.dial = place_dial(cards, spots)
        self._data = self._pack(spots)
        self._drawn = cards

    def _pack(self, spots: list[Spot]) -> bytes:
        """Return a PNG of the bands, one below the other, and the dial's turns."""
        height = sum(b.height for b in self.bands)
        sheet = self.sheet
        size = (self._size[0], height + (sheet.height if sheet else 0))
        layer = Image.new("RGBA", size)
        start = 0
        for band in self.bands:
            for image, (x, y) in spots:
                if band.top <= y <= band.top + band.height - image.height:
                    layer.alpha_composite(image, (x, start + y - band.top))
            start += band.height
        if sheet:
            turns = dial_turns(sheet.dial.size, sheet.dial.colour)
            for turn, shown in enumerate(turns):
                layer.paste(Image.fromarray(shown), sheet.place(turn))
        out = io.BytesIO()
        layer.save(out, "PNG", compress_level=1)
        return out.getvalue()

    def _once(self) -> bytes:
        """Return what follows the first picture."""
        return b""

    async def async_feed(self, pipe: asyncio.StreamWriter) -> None:
        """Send pictures until the program that takes them ends."""
        loop = asyncio.get_running_loop()
        started, wall = loop.time(), self._clock()
        sent = b""
        for second in itertools.count():
            due = started + second - self.lead_s
            await asyncio.sleep(max(0.0, due - loop.time()))
            try:
                cards = list(self._cards(wall + second))
                if cards != self._drawn:
                    await loop.run_in_executor(None, self._draw, cards)
            except Exception:
                # The video waits for the next picture: send the last one.
                _LOGGER.exception("The info cards of a live view stay as they are")
            if pipe.is_closing():
                return
            if self._data is sent and not self.every_second:
                continue
            first, sent = not sent, self._data
            try:
                pipe.write(sent)
                if first and (once := await loop.run_in_executor(None, self._once)):
                    pipe.write(once)
                await pipe.drain()
            except OSError:  # the program is gone
                return


class ChipLayer(LiveLayer):
    """The cards of a live view for ``chip.py``, which shows them at once."""

    lead_s = 0
    every_second = False

    def _pack(self, spots: list[Spot]) -> bytes:
        bitmaps = []
        for image, (x, y) in spots:
            # Colours have half the resolution: start and end on even pixels.
            left, top = x % 2, y % 2
            width = (left + image.width + 1) // 2 * 2
            height = (top + image.height + 1) // 2 * 2
            canvas = Image.new("RGBA", (width, height))
            canvas.paste(image, (left, top))
            bitmaps.append(Bitmap(x - left, y - top, width, height, canvas.tobytes()))
        return for_level(self._size[1], cards_message(bitmaps))

    def _once(self) -> bytes:
        """Return the dial. Drawing it takes a while, so the video starts first."""
        if (dial := self.dial) is None:
            return b""
        turns = dial_turns(dial.size, dial.colour)
        return for_level(self._size[1], dial_message(dial.x, dial.y, turns))
