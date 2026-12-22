from datetime import UTC, datetime, timedelta

import pytest

from pagerline.domain.escalation import Level, PolicySpec, Target, next_position, total_steps
from pagerline.domain.events import Payload, fingerprint, normalize_summary, urgency_for
from pagerline.domain.intervals import Shift, merge_adjacent, paint, subtract

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def h(n: float) -> datetime:
    return T0 + timedelta(hours=n)


class TestIntervals:
    def test_subtract_middle(self):
        s = Shift("a", h(0), h(10), "x")
        parts = subtract(s, [(h(2), h(3)), (h(5), h(6))])
        assert [(p.start, p.end) for p in parts] == [(h(0), h(2)), (h(3), h(5)), (h(6), h(10))]

    def test_subtract_cover_all(self):
        assert subtract(Shift("a", h(1), h(2), "x"), [(h(0), h(5))]) == []

    def test_paint_top_wins(self):
        base = [Shift("a", h(0), h(10), "l0")]
        top = [Shift("b", h(4), h(6), "l1")]
        assert [(s.user_id, s.start, s.end) for s in paint(base, top)] == [
            ("a", h(0), h(4)),
            ("b", h(4), h(6)),
            ("a", h(6), h(10)),
        ]

    def test_merge_adjacent_same_user(self):
        merged = merge_adjacent(
            [Shift("a", h(0), h(1), "x"), Shift("a", h(1), h(2), "x"), Shift("b", h(2), h(3), "x")]
        )
        assert [(s.user_id, s.start, s.end) for s in merged] == [
            ("a", h(0), h(2)),
            ("b", h(2), h(3)),
        ]

    def test_shift_rejects_naive_and_empty(self):
        with pytest.raises(ValueError):
            Shift("a", datetime(2026, 1, 1), datetime(2026, 1, 2), "x")
        with pytest.raises(ValueError):
            Shift("a", h(1), h(1), "x")


class TestEscalation:
    policy = PolicySpec(
        levels=[
            Level(delay_minutes=5, targets=[Target(type="user", id="a")]),
            Level(delay_minutes=10, targets=[Target(type="user", id="b")]),
        ],
        repeat=1,
    )

    def test_walks_levels_then_loops_then_stops(self):
        pos, seen = (0, 0), [(0, 0)]
        while (nxt := next_position(self.policy, *pos)) is not None:
            seen.append(nxt)
            pos = nxt
        assert seen == [(0, 0), (1, 0), (0, 1), (1, 1)]
        assert len(seen) == total_steps(self.policy)

    def test_out_of_range(self):
        with pytest.raises(ValueError):
            next_position(self.policy, 5, 0)


class TestFingerprint:
    def p(self, summary: str, source: str = "db-1", component: str | None = None) -> Payload:
        return Payload(summary=summary, source=source, severity="critical", component=component)

    def test_numbers_ips_and_ids_are_normalised(self):
        assert normalize_summary("Disk 91% full on 10.0.0.4") == "disk <n>% full on <ip>"
        assert (
            normalize_summary("job 3f2a9c1e-1111-2222-3333-444455556666 failed")
            == "job <uuid> failed"
        )
        assert (
            normalize_summary("commit deadbeefcafe   broke   build") == "commit <hex> broke build"
        )

    def test_repeats_group(self):
        assert fingerprint(self.p("Disk 91% full")) == fingerprint(self.p("disk 97% FULL"))

    def test_different_source_or_component_splits(self):
        base = fingerprint(self.p("Disk 91% full"))
        assert base != fingerprint(self.p("Disk 91% full", source="db-2"))
        assert base != fingerprint(self.p("Disk 91% full", component="wal"))

    def test_urgency(self):
        assert urgency_for("critical") == urgency_for("error") == "high"
        assert urgency_for("warning") == urgency_for("info") == "low"
