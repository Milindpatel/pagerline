"""Alert ingestion and the incident state machine.

    triggered ──ack──▶ acknowledged ──resolve──▶ resolved
        ▲                   │
        └──ack timeout──────┘

Every transition that changes *who should be paged* bumps the incident's
``generation``. Timers (escalate / notify / ack_timeout jobs) carry the
generation they were scheduled under, and the worker drops any job whose
generation no longer matches. That one integer is what makes "ack stops the
pager" and "escalation cancels the previous level's reminders" race-free,
without ever having to find and delete outstanding timers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

import psycopg
from psycopg.types.json import Jsonb

from ..db import new_id
from ..domain.escalation import PolicySpec, next_position
from ..domain.events import Event, fingerprint, urgency_for
from ..errors import Conflict, Invalid, NotFound
from . import directory

Row = dict[str, Any]
IngestStatus = Literal["created", "grouped", "acknowledged", "resolved", "suppressed", "ignored"]


@dataclass(frozen=True)
class IngestResult:
    status: IngestStatus
    dedup_key: str
    incident_id: str | None = None
    incident_number: int | None = None
    message: str = ""


# --- helpers -----------------------------------------------------------------


def log_event(
    conn: psycopg.Connection,
    incident_id: str,
    at: datetime,
    kind: str,
    message: str,
    data: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        "INSERT INTO incident_log (incident_id, at, kind, message, data) VALUES (%s, %s, %s, %s, %s)",
        (incident_id, at, kind, message, Jsonb(data or {})),
    )


def schedule_job(
    conn: psycopg.Connection,
    kind: str,
    incident_id: str,
    generation: int,
    run_at: datetime,
    payload: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        "INSERT INTO jobs (kind, incident_id, generation, run_at, payload) VALUES (%s, %s, %s, %s, %s)",
        (kind, incident_id, generation, run_at, Jsonb(payload or {})),
    )


def lock_incident(conn: psycopg.Connection, incident_id: str) -> Row:
    row = conn.execute(
        "SELECT * FROM incidents WHERE id = %s FOR UPDATE", (incident_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"incident {incident_id} not found")
    return row


def _bump(conn: psycopg.Connection, incident_id: str, **fields: Any) -> Row:
    sets = ", ".join(f"{k} = %({k})s" for k in fields)
    sql = "UPDATE incidents SET generation = generation + 1"
    if sets:
        sql += ", " + sets
    sql += " WHERE id = %(id)s RETURNING *"
    return conn.execute(sql, {**fields, "id": incident_id}).fetchone()


def resolve_targets(
    conn: psycopg.Connection, policy: PolicySpec, level: int, at: datetime
) -> tuple[list[str], list[str]]:
    """Users to page for ``level`` at ``at``; second list names empty schedules."""
    users: list[str] = []
    empty: list[str] = []
    for target in policy.levels[level].targets:
        if target.type == "user":
            uid: str | None = target.id
        else:
            uid = directory.oncall(conn, target.id, at)
            if uid is None:
                empty.append(target.id)
        if uid and uid not in users:
            users.append(uid)
    return users, empty


def page_level(conn: psycopg.Connection, inc: Row, policy: PolicySpec, at: datetime) -> Row:
    """Assign the incident to its current level and queue each user's notification rules."""
    level, loop = inc["escalation_level"], inc["escalation_loop"]
    users, empty = resolve_targets(conn, policy, level, at)
    inc = conn.execute(
        "UPDATE incidents SET assigned_to = %s WHERE id = %s RETURNING *", (users, inc["id"])
    ).fetchone()
    for sid in empty:
        log_event(
            conn,
            inc["id"],
            at,
            "no_oncall",
            f"schedule {sid} has nobody on call",
            {"schedule_id": sid},
        )
    log_event(
        conn,
        inc["id"],
        at,
        "assigned",
        f"level {level + 1} (loop {loop + 1}) paged: {', '.join(users) or 'nobody'}",
        {"level": level, "loop": loop, "users": users},
    )
    if users:
        rules = conn.execute(
            "SELECT id, user_id, contact_method_id, delay_minutes FROM notification_rules"
            " WHERE user_id = ANY(%s) AND urgency IN ('any', %s) ORDER BY delay_minutes",
            (users, inc["urgency"]),
        ).fetchall()
        for r in rules:
            schedule_job(
                conn,
                "notify",
                inc["id"],
                inc["generation"],
                at + timedelta(minutes=r["delay_minutes"]),
                {
                    "user_id": r["user_id"],
                    "contact_method_id": r["contact_method_id"],
                    "rule_id": r["id"],
                },
            )
    # low-urgency incidents page level 1 only and never escalate
    if inc["urgency"] == "high":
        delay = policy.levels[level].delay_minutes
        schedule_job(conn, "escalate", inc["id"], inc["generation"], at + timedelta(minutes=delay))
    return inc


def start_escalation(conn: psycopg.Connection, inc: Row, at: datetime) -> Row:
    policy = policy_for(conn, inc)
    inc = _bump(conn, inc["id"], escalation_level=0, escalation_loop=0, status="triggered")
    return page_level(conn, inc, policy, at)


def policy_for(conn: psycopg.Connection, inc: Row) -> PolicySpec:
    svc = directory.get_service(conn, inc["service_id"])
    return directory.get_policy(conn, svc["escalation_policy_id"])


# --- ingestion ---------------------------------------------------------------


def ingest(conn: psycopg.Connection, service: Row, event: Event, at: datetime) -> IngestResult:
    """Apply one Events-API event atomically."""
    if event.event_action == "trigger":
        if event.payload is None:
            raise Invalid("trigger events require a payload")
        dedup_key = event.dedup_key or fingerprint(event.payload)
    else:
        if event.dedup_key is None:
            raise Invalid(f"{event.event_action} events require a dedup_key")
        dedup_key = event.dedup_key

    p = event.payload
    alert_cols = (
        service["id"],
        event.event_action,
        dedup_key,
        p.severity if p else None,
        p.summary if p else None,
        p.source if p else None,
        Jsonb(p.model_dump(mode="json") if p else {}),
        at,
    )

    with conn.transaction():
        if event.event_action == "trigger" and directory.in_maintenance(conn, service["id"], at):
            conn.execute(
                "INSERT INTO alerts (service_id, action, dedup_key, severity, summary, source, payload,"
                " received_at, suppressed) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, true)",
                alert_cols,
            )
            return IngestResult(
                "suppressed", dedup_key, message="service is in a maintenance window"
            )

        if event.event_action == "trigger":
            assert p is not None
            return _trigger(conn, service, dedup_key, p, alert_cols, at)

        inc = conn.execute(
            "SELECT * FROM incidents WHERE service_id = %s AND dedup_key = %s AND status <> 'resolved'"
            " FOR UPDATE",
            (service["id"], dedup_key),
        ).fetchone()
        conn.execute(
            "INSERT INTO alerts (service_id, action, dedup_key, severity, summary, source, payload,"
            " received_at, incident_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (*alert_cols, inc["id"] if inc else None),
        )
        if inc is None:
            return IngestResult("ignored", dedup_key, message="no open incident for dedup_key")
        if event.event_action == "acknowledge":
            if inc["status"] == "acknowledged":
                return IngestResult(
                    "acknowledged", dedup_key, inc["id"], inc["number"], "already acknowledged"
                )
            inc = acknowledge(conn, inc["id"], None, at, via="event")
            return IngestResult("acknowledged", dedup_key, inc["id"], inc["number"])
        inc = resolve(conn, inc["id"], None, at, via="event")
        return IngestResult("resolved", dedup_key, inc["id"], inc["number"])


def _trigger(
    conn: psycopg.Connection,
    service: Row,
    dedup_key: str,
    p: Any,
    alert_cols: tuple[Any, ...],
    at: datetime,
) -> IngestResult:
    urgency = urgency_for(p.severity)
    # Fast path: a repeat of an open incident is a plain UPDATE (the common case
    # during an alert storm), which also keeps incident numbers gap-free.
    row = conn.execute(
        """
        UPDATE incidents SET alert_count = alert_count + 1,
                             last_alert_at = GREATEST(last_alert_at, %(at)s)
        WHERE service_id = %(svc)s AND dedup_key = %(key)s AND status <> 'resolved'
        RETURNING *, false AS inserted
        """,
        {"svc": service["id"], "key": dedup_key, "at": at},
    ).fetchone()
    # Slow path: INSERT .. ON CONFLICT against the partial unique index decides
    # "new incident or grouped alert" atomically when two triggers race.
    if row is None:
        row = conn.execute(
            """
            INSERT INTO incidents (id, service_id, dedup_key, status, urgency, severity, title,
                                   created_at, last_alert_at)
            VALUES (%(id)s, %(svc)s, %(key)s, 'triggered', %(urg)s, %(sev)s, %(title)s, %(at)s, %(at)s)
            ON CONFLICT (service_id, dedup_key) WHERE status <> 'resolved'
            DO UPDATE SET alert_count = incidents.alert_count + 1,
                          last_alert_at = GREATEST(incidents.last_alert_at, EXCLUDED.last_alert_at)
            RETURNING *, (xmax = 0) AS inserted
            """,
            {
                "id": new_id("inc"),
                "svc": service["id"],
                "key": dedup_key,
                "urg": urgency,
                "sev": p.severity,
                "title": p.summary,
                "at": at,
            },
        ).fetchone()
    conn.execute(
        "INSERT INTO alerts (service_id, action, dedup_key, severity, summary, source, payload,"
        " received_at, incident_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (*alert_cols, row["id"]),
    )
    if not row["inserted"]:
        log_event(
            conn,
            row["id"],
            at,
            "alert_grouped",
            f"alert #{row['alert_count']} grouped: {p.summary}",
        )
        return IngestResult("grouped", dedup_key, row["id"], row["number"])
    log_event(
        conn, row["id"], at, "triggered", p.summary, {"severity": p.severity, "urgency": urgency}
    )
    start_escalation(conn, row, at)
    return IngestResult("created", dedup_key, row["id"], row["number"])


# --- responder actions -------------------------------------------------------


def acknowledge(
    conn: psycopg.Connection, incident_id: str, user_id: str | None, at: datetime, via: str = "api"
) -> Row:
    with conn.transaction():
        inc = lock_incident(conn, incident_id)
        if inc["status"] == "resolved":
            raise Conflict("cannot acknowledge a resolved incident")
        if inc["status"] == "acknowledged":
            return inc
        if user_id is not None:
            directory.get_user(conn, user_id)
        inc = _bump(
            conn, incident_id, status="acknowledged", acknowledged_at=at, acknowledged_by=user_id
        )
        log_event(
            conn, incident_id, at, "acknowledged", f"acknowledged by {user_id or via}", {"via": via}
        )
        svc = directory.get_service(conn, inc["service_id"])
        if svc["ack_timeout_minutes"]:
            schedule_job(
                conn,
                "ack_timeout",
                incident_id,
                inc["generation"],
                at + timedelta(minutes=svc["ack_timeout_minutes"]),
            )
        return inc


def resolve(
    conn: psycopg.Connection, incident_id: str, user_id: str | None, at: datetime, via: str = "api"
) -> Row:
    with conn.transaction():
        inc = lock_incident(conn, incident_id)
        if inc["status"] == "resolved":
            return inc
        inc = _bump(conn, incident_id, status="resolved", resolved_at=at)
        log_event(conn, incident_id, at, "resolved", f"resolved by {user_id or via}", {"via": via})
        return inc


def escalate_now(conn: psycopg.Connection, incident_id: str, at: datetime) -> Row:
    """Manually push a triggered incident to the next level."""
    with conn.transaction():
        inc = lock_incident(conn, incident_id)
        if inc["status"] != "triggered":
            raise Conflict(f"only triggered incidents can be escalated (status is {inc['status']})")
        policy = policy_for(conn, inc)
        nxt = next_position(policy, inc["escalation_level"], inc["escalation_loop"])
        if nxt is None:
            raise Conflict("escalation policy is exhausted")
        return advance(conn, inc, policy, nxt, at, reason="manual")


def advance(
    conn: psycopg.Connection,
    inc: Row,
    policy: PolicySpec,
    position: tuple[int, int],
    at: datetime,
    reason: str,
) -> Row:
    level, loop = position
    inc = _bump(conn, inc["id"], escalation_level=level, escalation_loop=loop)
    log_event(
        conn,
        inc["id"],
        at,
        "escalated",
        f"escalated to level {level + 1} ({reason})",
        {"level": level, "loop": loop, "reason": reason},
    )
    return page_level(conn, inc, policy, at)


# --- queries -----------------------------------------------------------------


def get_incident(conn: psycopg.Connection, incident_id: str) -> Row:
    inc = conn.execute(
        "SELECT i.*, s.name AS service_name FROM incidents i JOIN services s ON s.id = i.service_id"
        " WHERE i.id = %s",
        (incident_id,),
    ).fetchone()
    if inc is None:
        raise NotFound(f"incident {incident_id} not found")
    inc["log"] = conn.execute(
        "SELECT at, kind, message, data FROM incident_log WHERE incident_id = %s ORDER BY id",
        (incident_id,),
    ).fetchall()
    inc["notifications"] = conn.execute(
        "SELECT user_id, kind, address, status, attempt, error, created_at FROM notifications"
        " WHERE incident_id = %s ORDER BY id",
        (incident_id,),
    ).fetchall()
    return inc


def list_incidents(
    conn: psycopg.Connection,
    status: str | None = None,
    service_id: str | None = None,
    limit: int = 50,
) -> list[Row]:
    clauses, params = [], []
    if status == "open":
        clauses.append("i.status <> 'resolved'")
    elif status:
        clauses.append("i.status = %s")
        params.append(status)
    if service_id:
        clauses.append("i.service_id = %s")
        params.append(service_id)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    return conn.execute(
        f"SELECT i.id, i.number, i.status, i.urgency, i.severity, i.title, i.alert_count,"
        f" i.escalation_level, i.assigned_to, i.created_at, i.acknowledged_at, i.resolved_at,"
        f" s.name AS service_name FROM incidents i JOIN services s ON s.id = i.service_id {where}"
        f" ORDER BY i.created_at DESC, i.number DESC LIMIT %s",
        params,
    ).fetchall()
