"""On-call schedule engine.

A schedule is a stack of rotation *layers* in one IANA time zone, plus ad-hoc
*overrides*. Each layer hands the pager from one participant to the next at a
fixed cadence; later layers take priority over earlier ones wherever they have
coverage, and overrides beat every layer.

Daily and weekly rotations hand off at the same *local wall-clock time* every
turn, so a weekly rotation that hands off Monday 09:00 in America/Toronto still
hands off at 09:00 after a DST change (that turn is 167h or 169h long). The
``hours`` rotation is the opposite: a fixed absolute length, ignoring DST.

Restrictions limit a layer to recurring local windows ("weekdays 09:00-17:00").
Windows are wall-clock too, so business hours stay business hours year-round.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator

from .intervals import Shift, clip, intersect, merge_adjacent, paint, union_windows

MAX_RANGE = timedelta(days=366)


class Restriction(BaseModel):
    """A recurring local-time window during which a layer is active."""

    kind: Literal["daily", "weekly"]
    start_time: time
    duration_minutes: int = Field(ge=1, le=7 * 24 * 60)
    start_day: int | None = Field(default=None, ge=0, le=6, description="0=Monday, weekly only")

    @model_validator(mode="after")
    def _check(self) -> Restriction:
        if self.kind == "weekly" and self.start_day is None:
            raise ValueError("weekly restriction needs start_day (0=Monday)")
        if self.kind == "daily" and self.duration_minutes > 24 * 60:
            raise ValueError("daily restriction cannot exceed 24h")
        return self


class Layer(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    start: datetime = Field(description="Rotation anchor; first participant starts here")
    end: datetime | None = None
    rotation: Literal["daily", "weekly", "hours"]
    turn_length: int = Field(default=1, ge=1, le=10_000)
    participants: list[str] = Field(min_length=1, max_length=200)
    restrictions: list[Restriction] = Field(default_factory=list)

    @field_validator("start", "end")
    @classmethod
    def _aware(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("datetimes must include a UTC offset")
        return v

    @model_validator(mode="after")
    def _check(self) -> Layer:
        if self.end is not None and self.end <= self.start:
            raise ValueError("layer end must be after start")
        return self


class ScheduleSpec(BaseModel):
    timezone: str
    layers: list[Layer] = Field(min_length=1, max_length=10)

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {v!r}") from exc
        return v

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def local_to_utc(naive: datetime, tz: ZoneInfo) -> datetime:
    """Interpret a naive local wall time in ``tz``.

    Ambiguous times (fall back) resolve to the first occurrence; times inside a
    spring-forward gap resolve to the instant the gap ends shifted by the gap
    size, i.e. 02:30 on a gap day becomes 03:30 local. Both follow PEP 495
    fold=0 semantics, which is what people expect from "the 02:30 handoff".
    """
    return naive.replace(tzinfo=tz, fold=0).astimezone(UTC)


class _LayerClock:
    """Computes turn boundaries for a single layer."""

    def __init__(self, layer: Layer, tz: ZoneInfo) -> None:
        self.layer = layer
        self.tz = tz
        self.anchor_utc = layer.start.astimezone(UTC)
        self.anchor_local = layer.start.astimezone(tz).replace(tzinfo=None)
        if layer.rotation == "hours":
            self.approx = timedelta(hours=layer.turn_length)
        elif layer.rotation == "daily":
            self.approx = timedelta(days=layer.turn_length)
        else:
            self.approx = timedelta(weeks=layer.turn_length)

    def boundary(self, k: int) -> datetime:
        if self.layer.rotation == "hours":
            return self.anchor_utc + k * self.approx
        return local_to_utc(self.anchor_local + k * self.approx, self.tz)

    def first_turn(self, since: datetime) -> int:
        if since <= self.anchor_utc:
            return 0
        # DST can skew a calendar turn by at most a couple of hours, so start
        # one turn early and walk forward.
        k = max(0, int((since - self.anchor_utc) / self.approx) - 1)
        while self.boundary(k + 1) <= since:
            k += 1
        return k


def _restriction_windows(
    restrictions: list[Restriction], tz: ZoneInfo, since: datetime, until: datetime
) -> list[tuple[datetime, datetime]]:
    first = since.astimezone(tz).date() - timedelta(days=8)
    last = until.astimezone(tz).date() + timedelta(days=1)
    windows: list[tuple[datetime, datetime]] = []
    day: date = first
    while day <= last:
        for r in restrictions:
            if r.kind == "weekly" and day.weekday() != r.start_day:
                continue
            start_local = datetime.combine(day, r.start_time)
            end_local = start_local + timedelta(minutes=r.duration_minutes)
            start, end = local_to_utc(start_local, tz), local_to_utc(end_local, tz)
            if start < end:
                windows.append((start, end))
        day += timedelta(days=1)
    return union_windows(windows)


def layer_shifts(
    layer: Layer, index: int, tz: ZoneInfo, since: datetime, until: datetime
) -> list[Shift]:
    """All shifts a single layer produces inside ``[since, until)``."""
    clock = _LayerClock(layer, tz)
    lo = max(since, clock.anchor_utc)
    hi = until if layer.end is None else min(until, layer.end.astimezone(UTC))
    if lo >= hi:
        return []
    shifts: list[Shift] = []
    k = clock.first_turn(lo)
    n = len(layer.participants)
    source = f"layer:{index}"
    while True:
        start, end = clock.boundary(k), clock.boundary(k + 1)
        if start >= hi:
            break
        if end > start:
            shifts.append(Shift(layer.participants[k % n], start, end, source))
        k += 1
    shifts = clip(shifts, lo, hi)
    if layer.restrictions:
        shifts = intersect(shifts, _restriction_windows(layer.restrictions, tz, lo, hi))
    return shifts


def _check_range(since: datetime, until: datetime) -> None:
    if since.tzinfo is None or until.tzinfo is None:
        raise ValueError("range bounds must be timezone-aware")
    if until <= since:
        raise ValueError("until must be after since")
    if until - since > MAX_RANGE:
        raise ValueError("range may span at most 366 days")


def render(
    spec: ScheduleSpec,
    since: datetime,
    until: datetime,
    overrides: list[Shift] | None = None,
) -> list[Shift]:
    """The final on-call roster for ``[since, until)``, in UTC.

    Gaps (nobody on call) are simply absent from the result.
    """
    _check_range(since, until)
    since, until = since.astimezone(UTC), until.astimezone(UTC)
    tz = spec.tz
    roster: list[Shift] = []
    for i, layer in enumerate(spec.layers):
        roster = paint(roster, layer_shifts(layer, i, tz, since, until))
    if overrides:
        roster = paint(roster, clip(overrides, since, until))
    return merge_adjacent(roster)


def oncall_at(
    spec: ScheduleSpec, at: datetime, overrides: list[Shift] | None = None
) -> Shift | None:
    """Who holds the pager at instant ``at`` (``None`` if nobody)."""
    shifts = render(spec, at, at + timedelta(microseconds=1), overrides)
    return shifts[0] if shifts else None


def gaps(shifts: list[Shift], since: datetime, until: datetime) -> list[tuple[datetime, datetime]]:
    """Uncovered intervals inside ``[since, until)`` — useful for coverage alerts."""
    out: list[tuple[datetime, datetime]] = []
    cursor = since
    for s in sorted(shifts, key=lambda s: s.start):
        if s.start > cursor:
            out.append((cursor, s.start))
        cursor = max(cursor, s.end)
    if cursor < until:
        out.append((cursor, until))
    return out
