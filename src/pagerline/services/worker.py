"""Durable timer processing.

Jobs live in PostgreSQL. Any number of workers can run ``run_due``
concurrently: each claims one due job with ``FOR UPDATE SKIP LOCKED``, handles
it in the same transaction, and deletes it. A crash before commit releases the
row lock and the job is simply picked up again — at-least-once delivery, with
the incident ``generation`` fence turning stale or duplicate timers into no-ops.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import psycopg

from ..domain.escalation import next_position
from . import incidents as inc_svc
from .notifier import DeliveryError, Message, Notifier

log = logging.getLogger("pagerline.worker")

MAX_ATTEMPTS = 4
Row = dict[str, Any]


def backoff(attempt: int) -> timedelta:
    """30s, 60s, 120s, ... capped at 10 minutes."""
    return timedelta(seconds=min(30 * 2 ** (attempt - 1), 600))


@dataclass
class RunStats:
    processed: int = 0
    stale: int = 0
    retried: int = 0
    dead: int = 0
    kinds: dict[str, int] = field(default_factory=dict)


class _Retry(Exception):
    pass


def run_due(
    conn: psycopg.Connection, notifier: Notifier, now: datetime, limit: int = 500
) -> RunStats:
    """Process every job due at ``now`` (up to ``limit``)."""
    stats = RunStats()
    for _ in range(limit):
        if not _run_one(conn, notifier, now, stats):
            break
    return stats


def _run_one(conn: psycopg.Connection, notifier: Notifier, now: datetime, stats: RunStats) -> bool:
    with conn.transaction():
        job = conn.execute(
            "SELECT * FROM jobs WHERE NOT dead AND run_at <= %s ORDER BY run_at, id"
            " LIMIT 1 FOR UPDATE SKIP LOCKED",
            (now,),
        ).fetchone()
        if job is None:
            return False
        inc = conn.execute(
            "SELECT * FROM incidents WHERE id = %s FOR UPDATE", (job["incident_id"],)
        ).fetchone()
        if inc is None or inc["generation"] != job["generation"]:
            conn.execute("DELETE FROM jobs WHERE id = %s", (job["id"],))
            stats.stale += 1
            return True
        try:
            with conn.transaction():  # savepoint: a failed attempt must not leave partial writes
                _handle(conn, notifier, job, inc, now)
        except _Retry as exc:
            attempts = job["attempts"] + 1
            if attempts >= MAX_ATTEMPTS:
                conn.execute(
                    "UPDATE jobs SET attempts = %s, last_error = %s, dead = true WHERE id = %s",
                    (attempts, str(exc), job["id"]),
                )
                inc_svc.log_event(
                    conn,
                    inc["id"],
                    now,
                    "notify_failed",
                    f"giving up after {attempts} attempts: {exc}",
                    job["payload"],
                )
                stats.dead += 1
            else:
                conn.execute(
                    "UPDATE jobs SET attempts = %s, last_error = %s, run_at = %s WHERE id = %s",
                    (attempts, str(exc), now + backoff(attempts), job["id"]),
                )
                stats.retried += 1
            _record_failure(conn, job, inc, attempts, str(exc), now)
            return True
        conn.execute("DELETE FROM jobs WHERE id = %s", (job["id"],))
        stats.processed += 1
        stats.kinds[job["kind"]] = stats.kinds.get(job["kind"], 0) + 1
        return True


def _handle(
    conn: psycopg.Connection, notifier: Notifier, job: Row, inc: Row, now: datetime
) -> None:
    kind = job["kind"]
    if kind == "escalate":
        if inc["status"] != "triggered":
            return
        policy = inc_svc.policy_for(conn, inc)
        nxt = next_position(policy, inc["escalation_level"], inc["escalation_loop"])
        if nxt is None:
            inc_svc.log_event(
                conn,
                inc["id"],
                now,
                "escalation_exhausted",
                "policy exhausted; incident stays assigned to the last level",
            )
            return
        inc_svc.advance(conn, inc, policy, nxt, now, reason="timeout")
    elif kind == "ack_timeout":
        if inc["status"] != "acknowledged":
            return
        conn.execute(
            "UPDATE incidents SET acknowledged_at = NULL, acknowledged_by = NULL WHERE id = %s",
            (inc["id"],),
        )
        inc_svc.log_event(
            conn,
            inc["id"],
            now,
            "ack_timeout",
            "acknowledgement expired without resolution; re-triggering",
        )
        inc_svc.start_escalation(conn, inc, now)
    elif kind == "notify":
        if inc["status"] != "triggered":
            return
        _notify(conn, notifier, job, inc, now)
    else:  # pragma: no cover - guarded by a CHECK constraint
        raise ValueError(f"unknown job kind {kind}")


def _notify(
    conn: psycopg.Connection, notifier: Notifier, job: Row, inc: Row, now: datetime
) -> None:
    cm = conn.execute(
        "SELECT * FROM contact_methods WHERE id = %s", (job["payload"]["contact_method_id"],)
    ).fetchone()
    if cm is None:
        return  # contact method deleted since the job was queued
    svc = conn.execute("SELECT name FROM services WHERE id = %s", (inc["service_id"],)).fetchone()
    msg = Message(
        inc["id"], inc["number"], inc["title"], inc["urgency"], svc["name"], inc["status"]
    )
    try:
        notifier.send(cm["kind"], cm["address"], msg)
    except DeliveryError as exc:
        raise _Retry(str(exc)) from exc
    conn.execute(
        "INSERT INTO notifications (incident_id, user_id, contact_method_id, kind, address, status,"
        " attempt, created_at) VALUES (%s, %s, %s, %s, %s, 'sent', %s, %s)",
        (inc["id"], cm["user_id"], cm["id"], cm["kind"], cm["address"], job["attempts"] + 1, now),
    )
    inc_svc.log_event(
        conn,
        inc["id"],
        now,
        "notified",
        f"{cm['kind']} sent to {cm['user_id']}",
        {"user_id": cm["user_id"], "kind": cm["kind"]},
    )


def _record_failure(
    conn: psycopg.Connection, job: Row, inc: Row, attempt: int, error: str, now: datetime
) -> None:
    if job["kind"] != "notify":
        return
    cm = conn.execute(
        "SELECT * FROM contact_methods WHERE id = %s", (job["payload"]["contact_method_id"],)
    ).fetchone()
    if cm is None:
        return
    conn.execute(
        "INSERT INTO notifications (incident_id, user_id, contact_method_id, kind, address, status,"
        " attempt, error, created_at) VALUES (%s, %s, %s, %s, %s, 'failed', %s, %s, %s)",
        (inc["id"], cm["user_id"], cm["id"], cm["kind"], cm["address"], attempt, error, now),
    )


def next_due(conn: psycopg.Connection) -> datetime | None:
    row = conn.execute("SELECT min(run_at) AS at FROM jobs WHERE NOT dead").fetchone()
    return row["at"] if row else None
