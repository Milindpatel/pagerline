"""Half-open interval algebra over on-call shifts.

Every shift is ``[start, end)`` in UTC. The schedule engine builds a final
roster by *painting* higher-priority shifts over lower-priority ones: wherever
the top list has coverage it wins, and the bottom list shows through the gaps.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Shift:
    user_id: str
    start: datetime
    end: datetime
    source: str

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("shift bounds must be timezone-aware")
        if self.end <= self.start:
            raise ValueError(f"empty or inverted shift {self.start} -> {self.end}")


def clip(shifts: list[Shift], since: datetime, until: datetime) -> list[Shift]:
    """Restrict shifts to ``[since, until)`` dropping anything that falls outside."""
    out: list[Shift] = []
    for s in shifts:
        start, end = max(s.start, since), min(s.end, until)
        if start < end:
            out.append(replace(s, start=start, end=end))
    return out


def subtract(shift: Shift, holes: list[tuple[datetime, datetime]]) -> list[Shift]:
    """Remove every hole from ``shift``; ``holes`` must be sorted by start."""
    pieces: list[Shift] = []
    cursor = shift.start
    for h_start, h_end in holes:
        if h_end <= cursor:
            continue
        if h_start >= shift.end:
            break
        if h_start > cursor:
            pieces.append(replace(shift, start=cursor, end=h_start))
        cursor = max(cursor, h_end)
        if cursor >= shift.end:
            break
    if cursor < shift.end:
        pieces.append(replace(shift, start=cursor, end=shift.end))
    return pieces


def paint(base: list[Shift], top: list[Shift]) -> list[Shift]:
    """Overlay ``top`` on ``base``: top wins wherever it has coverage."""
    holes = sorted((t.start, t.end) for t in top)
    out: list[Shift] = []
    for b in base:
        out.extend(subtract(b, holes))
    out.extend(top)
    return sorted(out, key=lambda s: (s.start, s.end, s.user_id))


def intersect(shifts: list[Shift], windows: list[tuple[datetime, datetime]]) -> list[Shift]:
    """Keep only the parts of each shift that fall inside one of ``windows``."""
    out: list[Shift] = []
    for s in shifts:
        for w_start, w_end in windows:
            start, end = max(s.start, w_start), min(s.end, w_end)
            if start < end:
                out.append(replace(s, start=start, end=end))
    return sorted(out, key=lambda s: (s.start, s.end))


def merge_adjacent(shifts: list[Shift]) -> list[Shift]:
    """Join back-to-back shifts for the same user from the same source."""
    out: list[Shift] = []
    for s in sorted(shifts, key=lambda s: (s.start, s.end)):
        if out and out[-1].user_id == s.user_id and out[-1].source == s.source:
            prev = out[-1]
            if s.start <= prev.end:
                out[-1] = replace(prev, end=max(prev.end, s.end))
                continue
        out.append(s)
    return out


def union_windows(windows: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(windows):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged
