from __future__ import annotations

import threading

import psycopg
from psycopg.rows import dict_row

from pagerline.domain.events import Event
from pagerline.services import incidents as inc_svc
from pagerline.services.directory import service_by_routing_key
from pagerline.services.worker import run_due

from .conftest import DB_URL, make_user, trigger


def kinds(client, incident_id):
    return [e["kind"] for e in client.get(f"/v1/incidents/{incident_id}").json()["log"]]


def test_full_escalation_path(client, team, tick, notifier):
    ev = trigger(client, team["key"])
    assert ev["status"] == "created" and ev["incident_number"] == 1
    inc = client.get(f"/v1/incidents/{ev['incident_id']}").json()
    assert inc["status"] == "triggered"
    assert inc["assigned_to"] == [team["ada"]["id"]]  # ada holds week 1

    stats = tick()  # immediate email rule
    assert stats.kinds == {"notify": 1}
    assert [s[1] for s in notifier.sent] == ["ada@example.com"]

    tick(minutes=3)  # high-urgency SMS rule
    assert [s[0] for s in notifier.sent] == ["email", "sms"]

    tick(minutes=2)  # level 1 delay (5m) elapses -> manager is paged
    inc = client.get(f"/v1/incidents/{ev['incident_id']}").json()
    assert inc["escalation_level"] == 1 and inc["assigned_to"] == [team["mgr"]["id"]]
    tick()
    assert notifier.sent[-1][1] == "mgr@example.com"

    r = client.post(
        f"/v1/incidents/{ev['incident_id']}/acknowledge", json={"user_id": team["mgr"]["id"]}
    )
    assert r.status_code == 200 and r.json()["status"] == "acknowledged"
    sent_before = len(notifier.sent)
    stats = tick(minutes=20)  # mgr's pending SMS and the next escalation are fenced off
    assert stats.processed == 0 and stats.stale >= 2
    assert len(notifier.sent) == sent_before

    r = client.post(
        "/v1/events",
        headers={"X-Routing-Key": team["key"]},
        json={"event_action": "resolve", "dedup_key": ev["dedup_key"]},
    )
    assert r.json()["status"] == "resolved"
    assert kinds(client, ev["incident_id"]) == [
        "triggered",
        "assigned",
        "notified",
        "notified",
        "escalated",
        "assigned",
        "notified",
        "acknowledged",
        "resolved",
    ]


def test_dedup_groups_repeats_and_reopens_after_resolve(client, team):
    a = trigger(client, team["key"], "Disk 91% full on 10.0.0.4")
    b = trigger(client, team["key"], "disk 97% full on 10.0.0.9")
    c = trigger(client, team["key"], "Disk 99% full on 10.0.0.1")
    assert [a["status"], b["status"], c["status"]] == ["created", "grouped", "grouped"]
    assert a["incident_id"] == b["incident_id"] == c["incident_id"]
    assert client.get(f"/v1/incidents/{a['incident_id']}").json()["alert_count"] == 3

    other = trigger(client, team["key"], "Disk 91% full", source="db-2")
    assert other["status"] == "created" and other["incident_id"] != a["incident_id"]
    assert other["incident_number"] == 2  # grouped alerts do not burn incident numbers

    client.post(f"/v1/incidents/{a['incident_id']}/resolve", json={})
    again = trigger(client, team["key"], "Disk 50% full on 10.0.0.4")
    assert again["status"] == "created" and again["incident_id"] != a["incident_id"]


def test_concurrent_triggers_create_exactly_one_incident(client, team, clock):
    n = 16
    barrier = threading.Barrier(n)
    errors: list[BaseException] = []

    def fire() -> None:
        try:
            with psycopg.connect(DB_URL, row_factory=dict_row, autocommit=True) as c:
                svc = service_by_routing_key(c, team["key"])
                ev = Event.model_validate(
                    {
                        "event_action": "trigger",
                        "dedup_key": "same",
                        "payload": {"summary": "boom", "source": "x", "severity": "critical"},
                    }
                )
                barrier.wait()
                inc_svc.ingest(c, svc, ev, clock.now())
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=fire) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    incidents = client.get("/v1/incidents").json()
    assert len(incidents) == 1 and incidents[0]["alert_count"] == n


def test_ack_before_first_tick_sends_nothing(client, team, tick, notifier):
    ev = trigger(client, team["key"])
    client.post(f"/v1/incidents/{ev['incident_id']}/acknowledge", json={})
    stats = tick(minutes=25)  # inside the 30-minute ack timeout
    assert notifier.sent == []
    assert stats.stale >= 3  # email, sms, escalate


def test_ack_timeout_retriggers(client, team, tick, notifier):
    ev = trigger(client, team["key"])
    tick()
    client.post(
        f"/v1/incidents/{ev['incident_id']}/acknowledge", json={"user_id": team["ada"]["id"]}
    )
    tick(minutes=29)
    assert client.get(f"/v1/incidents/{ev['incident_id']}").json()["status"] == "acknowledged"
    tick(minutes=1)
    inc = client.get(f"/v1/incidents/{ev['incident_id']}").json()
    assert inc["status"] == "triggered" and inc["acknowledged_at"] is None
    assert "ack_timeout" in kinds(client, ev["incident_id"])
    tick()
    assert sum(1 for s in notifier.sent if s[1] == "ada@example.com") == 2


def test_escalation_exhausts(client, tick):
    a = make_user(client, "solo", sms_delay=None)
    pol = client.post(
        "/v1/escalation-policies",
        json={
            "name": "p",
            "spec": {
                "levels": [{"delay_minutes": 1, "targets": [{"type": "user", "id": a["id"]}]}]
            },
        },
    ).json()
    svc = client.post("/v1/services", json={"name": "s", "escalation_policy_id": pol["id"]}).json()
    ev = trigger(client, svc["routing_key"])
    tick()
    tick(minutes=1)
    log = kinds(client, ev["incident_id"])
    assert log[-1] == "escalation_exhausted"
    assert tick(minutes=60).processed == 0


def test_failed_delivery_retries_with_backoff_then_dead_letters(client, tick):
    u = make_user(client, "flaky", sms_delay=None, email="fail@example.com")
    pol = client.post(
        "/v1/escalation-policies",
        json={
            "name": "p",
            "spec": {
                "levels": [{"delay_minutes": 600, "targets": [{"type": "user", "id": u["id"]}]}]
            },
        },
    ).json()
    svc = client.post("/v1/services", json={"name": "s", "escalation_policy_id": pol["id"]}).json()
    ev = trigger(client, svc["routing_key"])
    assert tick().retried == 1
    assert tick(seconds=29).retried == 0  # backoff 30s not yet elapsed
    assert tick(seconds=1).retried == 1
    assert tick(seconds=60).retried == 1
    assert tick(seconds=120).dead == 1
    inc = client.get(f"/v1/incidents/{ev['incident_id']}").json()
    assert [n["status"] for n in inc["notifications"]] == ["failed"] * 4
    assert inc["log"][-1]["kind"] == "notify_failed"


def test_maintenance_window_suppresses_triggers(client, team, clock):
    now = clock.now()
    r = client.post(
        f"/v1/services/{team['service']['id']}/maintenance",
        json={
            "starts_at": now.isoformat(),
            "ends_at": (now.replace(hour=now.hour + 1)).isoformat(),
            "reason": "db upgrade",
        },
    )
    assert r.status_code == 201
    assert trigger(client, team["key"])["status"] == "suppressed"
    assert client.get("/v1/incidents").json() == []
    clock.advance(hours=2)
    assert trigger(client, team["key"])["status"] == "created"


def test_low_urgency_pages_once_and_never_escalates(client, team, tick, notifier):
    ev = trigger(client, team["key"], "p99 latency high", severity="warning")
    tick(minutes=120)
    inc = client.get(f"/v1/incidents/{ev['incident_id']}").json()
    assert inc["urgency"] == "low" and inc["escalation_level"] == 0
    assert [s[0] for s in notifier.sent] == ["email"]  # SMS rule is high-urgency only


def test_override_redirects_the_page(client, team, clock):
    now = clock.now()
    client.post(
        f"/v1/schedules/{team['schedule']['id']}/overrides",
        json={
            "user_id": team["bob"]["id"],
            "starts_at": now.isoformat(),
            "ends_at": now.replace(hour=now.hour + 2).isoformat(),
        },
    )
    ev = trigger(client, team["key"])
    assert client.get(f"/v1/incidents/{ev['incident_id']}").json()["assigned_to"] == [
        team["bob"]["id"]
    ]


def test_gap_in_schedule_is_logged(client, team, clock):
    clock.set(clock.now().replace(year=2025))  # before the rotation starts
    ev = trigger(client, team["key"])
    log = kinds(client, ev["incident_id"])
    assert "no_oncall" in log


def test_parallel_workers_process_each_job_once(client, team, pool, clock, notifier):
    for i in range(10):
        trigger(client, team["key"], f"service {chr(97 + i)} down", dedup_key=f"k{i}")
    clock.advance(minutes=4)

    def work() -> None:
        with pool.connection() as c:
            run_due(c, notifier, clock.now())

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # each incident: one email + one sms for ada; nothing twice
    assert len(notifier.sent) == 20
    assert len({(s[0], s[2].incident_id) for s in notifier.sent}) == 20


def test_manual_escalation(client, team):
    ev = trigger(client, team["key"])
    r = client.post(f"/v1/incidents/{ev['incident_id']}/escalate")
    assert r.status_code == 200 and r.json()["assigned_to"] == [team["mgr"]["id"]]
    client.post(f"/v1/incidents/{ev['incident_id']}/acknowledge", json={})
    assert client.post(f"/v1/incidents/{ev['incident_id']}/escalate").status_code == 409
