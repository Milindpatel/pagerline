import itertools
import random
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from pagerline.domain.intervals import Shift
from pagerline.domain.schedule import (
    Layer,
    Restriction,
    ScheduleSpec,
    gaps,
    layer_shifts,
    local_to_utc,
    oncall_at,
    render,
)

TOR = ZoneInfo("America/Toronto")


def t(s: str) -> datetime:
    return datetime.fromisoformat(s)


def spec(*layers: Layer, tz: str = "America/Toronto") -> ScheduleSpec:
    return ScheduleSpec(timezone=tz, layers=list(layers))


def weekly(start: str, people: list[str], **kw) -> Layer:
    return Layer(name="weekly", start=t(start), rotation="weekly", participants=people, **kw)


def who(s: ScheduleSpec, at: str, overrides=None) -> str | None:
    shift = oncall_at(s, t(at), overrides)
    return shift.user_id if shift else None


class TestRotation:
    def test_weekly_round_robin(self):
        s = spec(weekly("2026-01-05T09:00:00-05:00", ["ada", "bob", "cy"]))
        assert who(s, "2026-01-05T09:00:00-05:00") == "ada"
        assert who(s, "2026-01-12T08:59:59-05:00") == "ada"
        assert who(s, "2026-01-12T09:00:00-05:00") == "bob"
        assert who(s, "2026-01-19T12:00:00-05:00") == "cy"
        assert who(s, "2026-01-26T12:00:00-05:00") == "ada"

    def test_nobody_before_anchor(self):
        s = spec(weekly("2026-01-05T09:00:00-05:00", ["ada"]))
        assert who(s, "2026-01-05T08:59:00-05:00") is None

    def test_layer_end(self):
        layer = weekly(
            "2026-01-05T09:00:00-05:00", ["ada", "bob"], end=t("2026-01-15T00:00:00-05:00")
        )
        s = spec(layer)
        assert who(s, "2026-01-14T23:00:00-05:00") == "bob"
        assert who(s, "2026-01-15T00:00:00-05:00") is None

    def test_turn_length_multiplies_cadence(self):
        layer = Layer(
            name="x",
            start=t("2026-01-01T00:00:00Z"),
            rotation="daily",
            turn_length=3,
            participants=["a", "b"],
        )
        s = spec(layer, tz="UTC")
        assert who(s, "2026-01-03T23:00:00Z") == "a"
        assert who(s, "2026-01-04T00:00:00Z") == "b"
        assert who(s, "2026-01-07T00:00:00Z") == "a"

    def test_far_future_matches_brute_force(self):
        layer = Layer(
            name="x",
            start=t("2020-03-02T09:00:00-05:00"),
            rotation="weekly",
            participants=["a", "b", "c", "d", "e"],
        )
        s = spec(layer)
        at = t("2026-07-15T12:00:00-04:00")
        weeks = 0
        boundary = datetime(2020, 3, 2, 9, 0)
        while local_to_utc(boundary + timedelta(weeks=1), TOR) <= at:
            boundary += timedelta(weeks=1)
            weeks += 1
        assert who(s, at.isoformat()) == "abcde"[weeks % 5]


class TestDaylightSaving:
    def test_weekly_handoff_keeps_local_time_across_spring_forward(self):
        # DST begins Sunday 2026-03-08 in Toronto
        s = spec(weekly("2026-03-02T09:00:00-05:00", ["ada", "bob"]))
        shifts = render(s, t("2026-03-02T00:00:00Z"), t("2026-03-16T23:00:00Z"))
        first, second = shifts[0], shifts[1]
        assert first.user_id == "ada" and second.user_id == "bob"
        assert first.end == t("2026-03-09T13:00:00Z")  # 09:00 EDT
        assert first.end - first.start == timedelta(hours=167)

    def test_weekly_handoff_keeps_local_time_across_fall_back(self):
        # DST ends Sunday 2026-11-01 in Toronto
        s = spec(weekly("2026-10-26T09:00:00-04:00", ["ada", "bob"]))
        shifts = render(s, t("2026-10-26T00:00:00Z"), t("2026-11-03T00:00:00Z"))
        assert shifts[0].end == t("2026-11-02T14:00:00Z")  # 09:00 EST
        assert shifts[0].end - shifts[0].start == timedelta(hours=169)

    def test_hours_rotation_ignores_dst(self):
        layer = Layer(
            name="12h",
            start=t("2026-03-07T20:00:00-05:00"),
            rotation="hours",
            turn_length=12,
            participants=["day", "night"],
        )
        shifts = render(spec(layer), t("2026-03-08T00:00:00Z"), t("2026-03-09T12:00:00Z"))
        assert all(s.end - s.start <= timedelta(hours=12) for s in shifts)
        assert shifts[1].start == t("2026-03-08T13:00:00Z")  # 08:00 EST + 12h = 09:00 EDT

    def test_handoff_inside_spring_gap_moves_forward(self):
        layer = Layer(
            name="d",
            start=t("2026-03-06T02:30:00-05:00"),
            rotation="daily",
            participants=["a", "b"],
        )
        shifts = render(spec(layer), t("2026-03-07T12:00:00Z"), t("2026-03-09T12:00:00Z"))
        # 02:30 does not exist on 2026-03-08; handoff lands at 03:30 EDT == 07:30Z
        assert any(s.start == t("2026-03-08T07:30:00Z") for s in shifts)

    def test_ambiguous_time_uses_first_occurrence(self):
        assert local_to_utc(datetime(2026, 11, 1, 1, 30), TOR) == t("2026-11-01T05:30:00Z")


class TestLayersAndRestrictions:
    def business_hours(self) -> Layer:
        return Layer(
            name="day",
            start=t("2026-01-05T00:00:00-05:00"),
            rotation="weekly",
            participants=["day"],
            restrictions=[Restriction(kind="daily", start_time=time(9), duration_minutes=480)],
        )

    def test_higher_layer_wins_where_it_has_coverage(self):
        s = spec(weekly("2026-01-05T09:00:00-05:00", ["night"]), self.business_hours())
        assert who(s, "2026-01-06T10:00:00-05:00") == "day"
        assert who(s, "2026-01-06T17:00:00-05:00") == "night"
        assert who(s, "2026-01-06T08:59:00-05:00") == "night"

    def test_restriction_follows_wall_clock_across_dst(self):
        s = spec(self.business_hours())
        assert who(s, "2026-03-09T09:00:00-04:00") == "day"  # EDT
        assert who(s, "2026-03-06T09:00:00-05:00") == "day"  # EST
        assert who(s, "2026-03-09T08:30:00-04:00") is None

    def test_weekly_restriction_wraps_weekend(self):
        weekend = Layer(
            name="weekend",
            start=t("2026-01-01T00:00:00-05:00"),
            rotation="weekly",
            participants=["w"],
            restrictions=[
                Restriction(
                    kind="weekly",
                    start_day=4,
                    start_time=time(17),
                    duration_minutes=(2 * 24 + 16) * 60,
                )
            ],
        )
        s = spec(weekend)
        assert who(s, "2026-01-09T17:00:00-05:00") == "w"  # Friday 17:00
        assert who(s, "2026-01-11T12:00:00-05:00") == "w"  # Sunday noon
        assert who(s, "2026-01-12T09:00:00-05:00") is None  # Monday 09:00 ends it
        assert who(s, "2026-01-08T12:00:00-05:00") is None  # Thursday

    def test_gaps_report_uncovered_time(self):
        s = spec(self.business_hours())
        since, until = t("2026-01-06T00:00:00-05:00"), t("2026-01-07T00:00:00-05:00")
        g = gaps(render(s, since, until), since, until)
        assert g == [
            (since.astimezone(UTC), t("2026-01-06T14:00:00Z")),
            (t("2026-01-06T22:00:00Z"), until.astimezone(UTC)),
        ]

    def test_weekly_restriction_requires_day(self):
        with pytest.raises(ValidationError):
            Restriction(kind="weekly", start_time=time(9), duration_minutes=60)


class TestOverrides:
    def test_override_splits_a_shift(self):
        s = spec(weekly("2026-01-05T09:00:00-05:00", ["ada"]))
        ovr = [Shift("bob", t("2026-01-07T12:00:00Z"), t("2026-01-07T18:00:00Z"), "override")]
        shifts = render(s, t("2026-01-07T00:00:00Z"), t("2026-01-08T00:00:00Z"), ovr)
        assert [(x.user_id, x.source) for x in shifts] == [
            ("ada", "layer:0"),
            ("bob", "override"),
            ("ada", "layer:0"),
        ]
        assert who(s, "2026-01-07T13:00:00Z", ovr) == "bob"


class TestValidation:
    def test_bad_timezone(self):
        with pytest.raises(ValidationError):
            spec(weekly("2026-01-05T09:00:00-05:00", ["a"]), tz="Mars/Olympus")

    def test_naive_start_rejected(self):
        with pytest.raises(ValidationError):
            Layer(name="x", start=datetime(2026, 1, 1), rotation="daily", participants=["a"])

    def test_range_limits(self):
        s = spec(weekly("2026-01-05T09:00:00-05:00", ["a"]))
        with pytest.raises(ValueError):
            render(s, t("2026-01-02T00:00:00Z"), t("2026-01-01T00:00:00Z"))
        with pytest.raises(ValueError):
            render(s, t("2026-01-01T00:00:00Z"), t("2027-06-01T00:00:00Z"))


def test_randomised_schedules_are_consistent():
    """Rendered rosters never overlap, and agree with point queries."""
    rng = random.Random(1234)
    zones = ["America/Toronto", "Europe/London", "Australia/Sydney", "UTC", "Asia/Kolkata"]
    for _ in range(40):
        layers = []
        for i in range(rng.randint(1, 3)):
            rotation = rng.choice(["daily", "weekly", "hours"])
            restrictions = []
            if rng.random() < 0.5:
                restrictions = [
                    Restriction(
                        kind="daily",
                        start_time=time(rng.randint(0, 23)),
                        duration_minutes=rng.randint(60, 900),
                    )
                ]
            layers.append(
                Layer(
                    name=f"l{i}",
                    start=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=rng.randint(0, 2000)),
                    rotation=rotation,
                    turn_length=rng.randint(1, 3)
                    if rotation != "hours"
                    else rng.choice([6, 8, 12]),
                    participants=[f"u{j}" for j in range(rng.randint(1, 4))],
                    restrictions=restrictions,
                )
            )
        s = ScheduleSpec(timezone=rng.choice(zones), layers=layers)
        since = datetime(2026, 2, 1, tzinfo=UTC) + timedelta(hours=rng.randint(0, 5000))
        until = since + timedelta(days=rng.randint(1, 30))
        shifts = render(s, since, until)
        for a, b in itertools.pairwise(shifts):
            assert a.end <= b.start, "shifts overlap"
        for x in shifts:
            assert since <= x.start < x.end <= until
        for _ in range(10):
            at = since + (until - since) * rng.random()
            expected = next((x.user_id for x in shifts if x.start <= at < x.end), None)
            assert who(s, at.isoformat()) == expected


def test_layer_shifts_partition_time_without_restrictions():
    layer = weekly("2026-01-05T09:00:00-05:00", ["a", "b"])
    since, until = t("2026-02-01T00:00:00Z"), t("2026-05-01T00:00:00Z")
    shifts = layer_shifts(layer, 0, TOR, since, until)
    assert shifts[0].start == since and shifts[-1].end == until
    assert all(a.end == b.start for a, b in itertools.pairwise(shifts))
