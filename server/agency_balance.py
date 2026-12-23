"""Shoots, limits and settings that keep Getty selections varied and balanced.

Everything here is decided in code. The model request for place views is in
agency_reviewer.py.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path

from PIL import Image

from .config import setting
from .photo_metadata_adapter import _extract_gps_from_image


SHOOT_MAXIMUM_GAP = timedelta(minutes=60)
SHOOT_MAXIMUM_STEP_METERS = 5000.0
EARTH_RADIUS_METERS = 6371008.8

_EXIF_IFD = 0x8769
_DATE_TIME_ORIGINAL = 36867
_DATE_TIME = re.compile(
    r"(\d{4})[-:](\d{2})[-:](\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?"
)
_XMP_TIME_FIELDS = (
    "exif:DateTimeOriginal",
    "photoshop:DateCreated",
    "xmp:CreateDate",
)


@dataclass(frozen=True)
class PhotoFacts:
    position: tuple[float, float] | None = None
    captured: datetime | None = None


@dataclass(frozen=True)
class BalanceSettings:
    minimum_shoot_size: int = 8
    maximum_getty_ratio: float = 0.30
    minimum_getty_ratio: float = 0.10
    place_views: int = 1
    place_views_large_shoot: int = 2
    large_shoot_size: int = 40
    maximum_per_location: int = 3
    location_radius_meters: float = 300.0
    period_minutes: float = 10.0

    def place_view_count(self, shoot_size: int) -> int:
        """Base number of place views; 0 means no pick for this shoot."""
        if shoot_size < self.minimum_shoot_size:
            return 0
        if shoot_size >= self.large_shoot_size:
            return self.place_views_large_shoot
        return self.place_views

    def minimum_getty_count(self, shoot_size: int) -> int:
        # Rounded first so that float error can't change a whole number.
        return math.floor(round(self.minimum_getty_ratio * shoot_size, 9))

    def maximum_getty_count(self, shoot_size: int) -> int:
        return math.ceil(round(self.maximum_getty_ratio * shoot_size, 9))


def load_balance_settings() -> BalanceSettings:
    """Read the YAML settings. An unusable value gives the default."""
    defaults = BalanceSettings()

    def read(name: str, convert, valid):
        default = getattr(defaults, name)
        raw = setting(f"metadata.agency_review.balance.{name}", default)
        if isinstance(raw, bool):
            return default
        try:
            value = convert(raw)
        except (TypeError, ValueError, OverflowError):
            return default
        return value if valid(value) else default

    def count(name: str) -> int:
        return read(name, lambda raw: int(str(raw).strip()), lambda v: v >= 0)

    def ratio(name: str) -> float:
        return read(name, float, lambda v: 0.0 <= v <= 1.0)

    return BalanceSettings(
        minimum_shoot_size=count("minimum_shoot_size"),
        maximum_getty_ratio=ratio("maximum_getty_ratio"),
        minimum_getty_ratio=ratio("minimum_getty_ratio"),
        place_views=count("place_views"),
        place_views_large_shoot=count("place_views_large_shoot"),
        large_shoot_size=count("large_shoot_size"),
        maximum_per_location=count("maximum_per_location"),
        location_radius_meters=read(
            "location_radius_meters", float, lambda v: math.isfinite(v) and v >= 0
        ),
        period_minutes=read(
            "period_minutes", float, lambda v: math.isfinite(v) and v >= 0
        ),
    )


def read_photo_facts(path: Path) -> PhotoFacts:
    """Position and capture time of a preview; None for what can't be read."""
    latitude, longitude = _extract_gps_from_image(path)
    position = None
    if latitude is not None and longitude is not None:
        position = (latitude, longitude)
    return PhotoFacts(position=position, captured=_read_capture_time(path))


def _read_capture_time(path: Path) -> datetime | None:
    """Camera wall-clock time. EXIF DateTime isn't used: exports rewrite it."""
    try:
        with Image.open(path) as image:
            value = image.getexif().get_ifd(_EXIF_IFD).get(_DATE_TIME_ORIGINAL)
    except Exception:
        value = None
    captured = _parse_time(value)
    if captured:
        return captured
    try:
        text = path.read_bytes().decode("utf-8", errors="ignore")
    except OSError:
        return None
    for field in _XMP_TIME_FIELDS:
        match = re.search(
            rf"<{field}>(.*?)</{field}>|{field}=[\"'](.*?)[\"']", text, re.DOTALL
        )
        if match:
            captured = _parse_time(match.group(1) or match.group(2))
            if captured:
                return captured
    return None


def _parse_time(value: object) -> datetime | None:
    match = _DATE_TIME.search(str(value or ""))
    if not match:
        return None
    try:
        return datetime(*(int(part or 0) for part in match.groups()))
    except ValueError:
        return None


def distance_meters(
    first: tuple[float, float], second: tuple[float, float]
) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*first, *second))
    half_chord = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_METERS * math.asin(min(1.0, math.sqrt(half_chord)))


def split_shoots(
    photo_ids: list[str], facts: dict[str, PhotoFacts]
) -> list[list[str]]:
    """Split a job into shoots. ``photo_ids`` and each shoot are in job order.

    Without a capture time for every photo, the job order stands in for time and
    only distance splits. A photo without a position never splits by distance.
    """
    order = {photo_id: index for index, photo_id in enumerate(photo_ids)}
    use_time = all(facts[photo_id].captured for photo_id in photo_ids)
    sequence = (
        sorted(photo_ids, key=lambda pid: (facts[pid].captured, order[pid]))
        if use_time
        else list(photo_ids)
    )
    shoots: list[list[str]] = []
    previous_time = None
    previous_position = None
    for photo_id in sequence:
        current = facts[photo_id]
        split = not shoots
        if shoots and use_time:
            split = current.captured - previous_time > SHOOT_MAXIMUM_GAP
        if shoots and current.position and previous_position:
            split = split or (
                distance_meters(previous_position, current.position)
                > SHOOT_MAXIMUM_STEP_METERS
            )
        if split:
            shoots.append([])
            previous_position = None
        shoots[-1].append(photo_id)
        previous_time = current.captured
        previous_position = current.position or previous_position
    return [sorted(shoot, key=order.__getitem__) for shoot in shoots]


def split_periods(
    shoots: list[list[str]],
    facts: dict[str, PhotoFacts],
    period_minutes: float,
) -> dict[str, tuple[int, int]]:
    """(shoot, period) of each photo, counted from the shoot's first capture.

    A shoot with a capture time missing is one period. 0 minutes turns periods
    off: the whole job is one period.
    """
    # Exact arithmetic: a boundary stays exact and a tiny length can't overflow.
    length = Fraction(str(period_minutes)) * 60
    periods: dict[str, tuple[int, int]] = {}
    for number, shoot in enumerate(shoots):
        times = [facts[photo_id].captured for photo_id in shoot]
        first = min(times) if all(times) else None
        for photo_id, captured in zip(shoot, times):
            if not length:
                periods[photo_id] = (0, 0)
            elif first is None:
                periods[photo_id] = (number, 0)
            else:
                elapsed = (captured - first) // timedelta(seconds=1)
                periods[photo_id] = (number, int(elapsed // length))
    return periods


def priority_place_views(
    *,
    photo_ids: list[str],
    getty_ids: list[str],
    facts: dict[str, PhotoFacts],
    scores: dict[str, tuple[int, int]],
    place_views: set[str],
    maximum: int,
    radius_meters: float,
) -> set[str]:
    """The best Getty place view of each location, over the whole job.

    With the location limit off, every place view has priority, and so does one
    without a position.
    """
    views = place_views.intersection(getty_ids)
    if maximum <= 0:
        return views
    order = {photo_id: index for index, photo_id in enumerate(photo_ids)}
    priority: set[str] = set()
    taken: list[tuple[float, float]] = []
    for photo_id in sorted(
        views, key=lambda pid: (-scores[pid][0], -scores[pid][1], order[pid])
    ):
        position = facts[photo_id].position
        if position:
            if any(
                distance_meters(position, other) <= radius_meters for other in taken
            ):
                continue
            taken.append(position)
        priority.add(photo_id)
    return priority


def over_location_limit(
    *,
    photo_ids: list[str],
    getty_ids: list[str],
    facts: dict[str, PhotoFacts],
    periods: dict[str, tuple[int, int]],
    scores: dict[str, tuple[int, int]],
    place_views: set[str],
    maximum: int,
    radius_meters: float,
) -> list[str]:
    """Getty photos beyond ``maximum`` per location and period; 0 turns it off.

    ``scores`` holds (getty_score, technical_score). ``place_views`` are the
    ones with priority: they go first.
    """
    if maximum <= 0:
        return []
    order = {photo_id: index for index, photo_id in enumerate(photo_ids)}
    kept: list[str] = []
    moved: list[str] = []
    ranked = sorted(
        getty_ids,
        key=lambda pid: (
            pid not in place_views,
            -scores[pid][0],
            -scores[pid][1],
            order[pid],
        ),
    )
    for photo_id in ranked:
        position = facts[photo_id].position
        if not position:
            continue
        nearby = sum(
            periods[other] == periods[photo_id]
            and distance_meters(position, facts[other].position) <= radius_meters
            for other in kept
        )
        if nearby < maximum:
            kept.append(photo_id)
        else:
            moved.append(photo_id)
    return moved


def over_maximum_share(
    *,
    photo_ids: list[str],
    shoots: list[list[str]],
    getty_ids: set[str],
    scores: dict[str, tuple[int, int]],
    place_views: set[str],
    settings: BalanceSettings,
) -> list[str]:
    """Lowest Getty photos of each shoot above its maximum share."""
    if settings.maximum_getty_ratio >= 1.0:
        return []
    order = {photo_id: index for index, photo_id in enumerate(photo_ids)}
    moved: list[str] = []
    for shoot in shoots:
        if len(shoot) < settings.minimum_shoot_size:
            continue
        getty = [photo_id for photo_id in shoot if photo_id in getty_ids]
        excess = len(getty) - settings.maximum_getty_count(len(shoot))
        if excess <= 0:
            continue
        movable = sorted(
            (photo_id for photo_id in getty if photo_id not in place_views),
            key=lambda pid: (scores[pid][0], scores[pid][1], -order[pid]),
        )
        moved.extend(movable[:excess])
    return moved
