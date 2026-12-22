"""Users, schedules, escalation policies and services."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from ..db import new_id
from ..domain.escalation import PolicySpec
from ..domain.intervals import Shift, paint
from ..domain.schedule import ScheduleSpec, gaps, oncall_at, render
from ..errors import Conflict, Invalid, NotFound

Row = dict[str, Any]


@dataclass(frozen=True)
class ContactInput:
    kind: str
    address: str


@dataclass(frozen=True)
class RuleInput:
    contact_index: int
    delay_minutes: int
    urgency: str = "any"


# --- users -----------------------------------------------------------------


def create_user(
    conn: psycopg.Connection,
    name: str,
    email: str,
    contacts: list[ContactInput],
    rules: list[RuleInput],
) -> Row:
    for r in rules:
        if not 0 <= r.contact_index < len(contacts):
            raise Invalid(f"rule references contact #{r.contact_index}, which does not exist")
    uid = new_id("usr")
    with conn.transaction():
        try:
            conn.execute(
                "INSERT INTO users (id, name, email) VALUES (%s, %s, %s)",
                (uid, name, email.lower()),
            )
        except psycopg.errors.UniqueViolation as exc:
            raise Conflict(f"a user with email {email} already exists") from exc
        contact_ids = []
        for c in contacts:
            cid = new_id("cm")
            conn.execute(
                "INSERT INTO contact_methods (id, user_id, kind, address) VALUES (%s, %s, %s, %s)",
                (cid, uid, c.kind, c.address),
            )
            contact_ids.append(cid)
        for r in rules:
            conn.execute(
                "INSERT INTO notification_rules (id, user_id, contact_method_id, delay_minutes, urgency)"
                " VALUES (%s, %s, %s, %s, %s)",
                (new_id("nr"), uid, contact_ids[r.contact_index], r.delay_minutes, r.urgency),
            )
    return get_user(conn, uid)


def get_user(conn: psycopg.Connection, user_id: str) -> Row:
    user = conn.execute("SELECT * FROM users WHERE id = %s", (user_id,)).fetchone()
    if user is None:
        raise NotFound(f"user {user_id} not found")
    user["contact_methods"] = conn.execute(
        "SELECT id, kind, address FROM contact_methods WHERE user_id = %s ORDER BY id", (user_id,)
    ).fetchall()
    user["notification_rules"] = conn.execute(
        "SELECT id, contact_method_id, delay_minutes, urgency FROM notification_rules"
        " WHERE user_id = %s ORDER BY delay_minutes, id",
        (user_id,),
    ).fetchall()
    return user


def list_users(conn: psycopg.Connection) -> list[Row]:
    return conn.execute("SELECT id, name, email FROM users ORDER BY name").fetchall()


def _require_users(conn: psycopg.Connection, ids: set[str]) -> None:
    if not ids:
        return
    found = {r["id"] for r in conn.execute("SELECT id FROM users WHERE id = ANY(%s)", (list(ids),))}
    missing = sorted(ids - found)
    if missing:
        raise Invalid(f"unknown user(s): {', '.join(missing)}")


# --- schedules -------------------------------------------------------------


def create_schedule(conn: psycopg.Connection, name: str, spec: ScheduleSpec) -> Row:
    _require_users(conn, {p for layer in spec.layers for p in layer.participants})
    sid = new_id("sch")
    conn.execute(
        "INSERT INTO schedules (id, name, spec) VALUES (%s, %s, %s)",
        (sid, name, Jsonb(spec.model_dump(mode="json"))),
    )
    return get_schedule(conn, sid)


def get_schedule(conn: psycopg.Connection, schedule_id: str) -> Row:
    row = conn.execute("SELECT * FROM schedules WHERE id = %s", (schedule_id,)).fetchone()
    if row is None:
        raise NotFound(f"schedule {schedule_id} not found")
    return row


def list_schedules(conn: psycopg.Connection) -> list[Row]:
    return conn.execute("SELECT id, name, spec FROM schedules ORDER BY name").fetchall()


def schedule_spec(conn: psycopg.Connection, schedule_id: str) -> ScheduleSpec:
    return ScheduleSpec.model_validate(get_schedule(conn, schedule_id)["spec"])


def add_override(
    conn: psycopg.Connection, schedule_id: str, user_id: str, starts_at: datetime, ends_at: datetime
) -> Row:
    get_schedule(conn, schedule_id)
    _require_users(conn, {user_id})
    if ends_at <= starts_at:
        raise Invalid("override must end after it starts")
    oid = new_id("ovr")
    return conn.execute(
        "INSERT INTO schedule_overrides (id, schedule_id, user_id, starts_at, ends_at)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING *",
        (oid, schedule_id, user_id, starts_at, ends_at),
    ).fetchone()


def overrides_between(
    conn: psycopg.Connection, schedule_id: str, since: datetime, until: datetime
) -> list[Shift]:
    rows = conn.execute(
        "SELECT user_id, starts_at, ends_at FROM schedule_overrides"
        " WHERE schedule_id = %s AND starts_at < %s AND ends_at > %s ORDER BY id",
        (schedule_id, until, since),
    ).fetchall()
    # later overrides win over earlier ones
    shifts: list[Shift] = []
    for r in rows:
        shifts = paint(shifts, [Shift(r["user_id"], r["starts_at"], r["ends_at"], "override")])
    return shifts


def render_schedule(
    conn: psycopg.Connection, schedule_id: str, since: datetime, until: datetime
) -> dict[str, Any]:
    spec = schedule_spec(conn, schedule_id)
    try:
        shifts = render(spec, since, until, overrides_between(conn, schedule_id, since, until))
    except ValueError as exc:
        raise Invalid(str(exc)) from exc
    return {"shifts": shifts, "gaps": gaps(shifts, since, until)}


def oncall(conn: psycopg.Connection, schedule_id: str, at: datetime) -> str | None:
    spec = schedule_spec(conn, schedule_id)
    ovr = overrides_between(conn, schedule_id, at, at + timedelta(microseconds=1))
    shift = oncall_at(spec, at, ovr)
    return shift.user_id if shift else None


# --- escalation policies -----------------------------------------------------


def create_policy(conn: psycopg.Connection, name: str, spec: PolicySpec) -> Row:
    users = {t.id for lvl in spec.levels for t in lvl.targets if t.type == "user"}
    schedules = {t.id for lvl in spec.levels for t in lvl.targets if t.type == "schedule"}
    _require_users(conn, users)
    if schedules:
        found = {
            r["id"]
            for r in conn.execute("SELECT id FROM schedules WHERE id = ANY(%s)", (list(schedules),))
        }
        if missing := sorted(schedules - found):
            raise Invalid(f"unknown schedule(s): {', '.join(missing)}")
    pid = new_id("pol")
    return conn.execute(
        "INSERT INTO escalation_policies (id, name, spec) VALUES (%s, %s, %s) RETURNING *",
        (pid, name, Jsonb(spec.model_dump(mode="json"))),
    ).fetchone()


def get_policy(conn: psycopg.Connection, policy_id: str) -> PolicySpec:
    row = conn.execute(
        "SELECT spec FROM escalation_policies WHERE id = %s", (policy_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"escalation policy {policy_id} not found")
    return PolicySpec.model_validate(row["spec"])


# --- services ----------------------------------------------------------------


def create_service(
    conn: psycopg.Connection, name: str, policy_id: str, ack_timeout_minutes: int | None
) -> Row:
    get_policy(conn, policy_id)
    sid = new_id("svc")
    key = "rk_" + secrets.token_urlsafe(24)
    try:
        with conn.transaction():
            return conn.execute(
                "INSERT INTO services (id, name, routing_key, escalation_policy_id, ack_timeout_minutes)"
                " VALUES (%s, %s, %s, %s, %s) RETURNING *",
                (sid, name, key, policy_id, ack_timeout_minutes),
            ).fetchone()
    except psycopg.errors.UniqueViolation as exc:
        raise Conflict(f"service {name!r} already exists") from exc


def get_service(conn: psycopg.Connection, service_id: str) -> Row:
    row = conn.execute("SELECT * FROM services WHERE id = %s", (service_id,)).fetchone()
    if row is None:
        raise NotFound(f"service {service_id} not found")
    return row


def list_services(conn: psycopg.Connection) -> list[Row]:
    return conn.execute(
        "SELECT id, name, escalation_policy_id, ack_timeout_minutes FROM services ORDER BY name"
    ).fetchall()


def service_by_routing_key(conn: psycopg.Connection, key: str) -> Row | None:
    return conn.execute("SELECT * FROM services WHERE routing_key = %s", (key,)).fetchone()


def add_maintenance(
    conn: psycopg.Connection, service_id: str, starts_at: datetime, ends_at: datetime, reason: str
) -> Row:
    get_service(conn, service_id)
    if ends_at <= starts_at:
        raise Invalid("maintenance window must end after it starts")
    return conn.execute(
        "INSERT INTO maintenance_windows (id, service_id, starts_at, ends_at, reason)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING *",
        (new_id("mw"), service_id, starts_at, ends_at, reason),
    ).fetchone()


def in_maintenance(conn: psycopg.Connection, service_id: str, at: datetime) -> bool:
    row = conn.execute(
        "SELECT 1 FROM maintenance_windows WHERE service_id = %s AND starts_at <= %s AND ends_at > %s",
        (service_id, at, at),
    ).fetchone()
    return row is not None
