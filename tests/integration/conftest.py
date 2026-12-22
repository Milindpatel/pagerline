from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from pagerline.api.app import create_app
from pagerline.clock import FrozenClock
from pagerline.config import Settings
from pagerline.db import make_pool, migrate, truncate_all
from pagerline.services.notifier import MockNotifier
from pagerline.services.worker import RunStats, run_due

DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/pagerline_test"
)
TOKEN = "test-token"
START = datetime(2026, 1, 6, 15, 0, tzinfo=UTC)  # Tuesday 10:00 in Toronto


def _db_available() -> bool:
    try:
        psycopg.connect(DB_URL, connect_timeout=3).close()
        return True
    except psycopg.OperationalError:
        return False


pytestmark = pytest.mark.integration


@pytest.fixture(scope="session")
def pool():
    if not _db_available():
        msg = f"PostgreSQL not reachable at {DB_URL}"
        if os.environ.get("PAGERLINE_REQUIRE_DB") == "1":
            pytest.fail(msg)
        pytest.skip(msg)
    p = make_pool(DB_URL, min_size=2, max_size=24)
    with p.connection() as conn:
        migrate(conn)
    yield p
    p.close()


@pytest.fixture()
def conn(pool) -> Iterator[psycopg.Connection]:
    with pool.connection() as c:
        truncate_all(c)
        yield c


@pytest.fixture()
def clock() -> FrozenClock:
    return FrozenClock(START)


@pytest.fixture()
def notifier() -> MockNotifier:
    return MockNotifier()


@pytest.fixture()
def client(pool, conn, clock, notifier) -> Iterator[TestClient]:
    settings = Settings(
        database_url=DB_URL,
        admin_token=TOKEN,
        notifier="mock",
        worker_interval_seconds=1,
        auto_migrate=False,
    )
    app = create_app(settings, pool=pool, clock=clock, notifier=notifier)
    with TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        yield c


@pytest.fixture()
def tick(conn, clock, notifier):
    def _tick(**advance: float) -> RunStats:
        if advance:
            clock.advance(**advance)
        return run_due(conn, notifier, clock.now())

    return _tick


def make_user(
    client: TestClient, handle: str, *, sms_delay: int | None = 3, email: str | None = None
) -> dict[str, Any]:
    contacts = [{"kind": "email", "address": email or f"{handle}@example.com"}]
    rules = [{"contact_index": 0, "delay_minutes": 0}]
    if sms_delay is not None:
        contacts.append({"kind": "sms", "address": "+15555550100"})
        rules.append({"contact_index": 1, "delay_minutes": sms_delay, "urgency": "high"})
    r = client.post(
        "/v1/users",
        json={
            "name": handle.title(),
            "email": f"{handle}@example.com",
            "contact_methods": contacts,
            "notification_rules": rules,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture()
def team(client):
    """Two-level policy: on-call schedule (ada/bob weekly), then the manager, looped once."""
    ada, bob, mgr = make_user(client, "ada"), make_user(client, "bob"), make_user(client, "mgr")
    sched = client.post(
        "/v1/schedules",
        json={
            "name": "primary",
            "spec": {
                "timezone": "America/Toronto",
                "layers": [
                    {
                        "name": "weekly",
                        "start": "2026-01-05T09:00:00-05:00",
                        "rotation": "weekly",
                        "participants": [ada["id"], bob["id"]],
                    }
                ],
            },
        },
    )
    assert sched.status_code == 201, sched.text
    policy = client.post(
        "/v1/escalation-policies",
        json={
            "name": "platform",
            "spec": {
                "repeat": 1,
                "levels": [
                    {
                        "delay_minutes": 5,
                        "targets": [{"type": "schedule", "id": sched.json()["id"]}],
                    },
                    {"delay_minutes": 10, "targets": [{"type": "user", "id": mgr["id"]}]},
                ],
            },
        },
    )
    assert policy.status_code == 201, policy.text
    svc = client.post(
        "/v1/services",
        json={
            "name": "checkout",
            "escalation_policy_id": policy.json()["id"],
            "ack_timeout_minutes": 30,
        },
    )
    assert svc.status_code == 201, svc.text
    return {
        "ada": ada,
        "bob": bob,
        "mgr": mgr,
        "schedule": sched.json(),
        "policy": policy.json(),
        "service": svc.json(),
        "key": svc.json()["routing_key"],
    }


def trigger(
    client: TestClient,
    key: str,
    summary: str = "Disk 91% full",
    severity: str = "critical",
    dedup_key: str | None = None,
    source: str = "db-1",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "event_action": "trigger",
        "payload": {"summary": summary, "source": source, "severity": severity},
    }
    if dedup_key:
        body["dedup_key"] = dedup_key
    r = client.post("/v1/events", json=body, headers={"X-Routing-Key": key})
    assert r.status_code == 202, r.text
    return r.json()
