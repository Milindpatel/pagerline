from __future__ import annotations

from fastapi.testclient import TestClient

from .conftest import make_user, trigger


def test_health_and_dashboard(client):
    assert client.get("/healthz").json()["ok"] is True
    r = client.get("/")
    assert r.status_code == 200 and "pagerline" in r.text


def test_admin_endpoints_require_token(client):
    anon = TestClient(client.app)
    assert anon.get("/v1/incidents").status_code == 401
    assert anon.get("/v1/incidents", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_events_require_valid_routing_key(client, team):
    body = {
        "event_action": "trigger",
        "payload": {"summary": "x", "source": "y", "severity": "info"},
    }
    assert client.post("/v1/events", json=body).status_code == 401
    assert (
        client.post("/v1/events", json=body, headers={"X-Routing-Key": "rk_bad"}).status_code == 401
    )
    ok = client.post("/v1/events", json={**body, "routing_key": team["key"]})
    assert ok.status_code == 202


def test_event_validation(client, team):
    hdr = {"X-Routing-Key": team["key"]}
    assert (
        client.post("/v1/events", json={"event_action": "trigger"}, headers=hdr).status_code == 422
    )
    assert (
        client.post("/v1/events", json={"event_action": "resolve"}, headers=hdr).status_code == 422
    )
    bad_sev = {
        "event_action": "trigger",
        "payload": {"summary": "x", "source": "y", "severity": "meh"},
    }
    assert client.post("/v1/events", json=bad_sev, headers=hdr).status_code == 422
    r = client.post(
        "/v1/events", json={"event_action": "resolve", "dedup_key": "unknown"}, headers=hdr
    )
    assert r.status_code == 202 and r.json()["status"] == "ignored"


def test_duplicate_email_conflicts(client):
    make_user(client, "dup")
    r = client.post("/v1/users", json={"name": "Dup", "email": "DUP@example.com"})
    assert r.status_code == 409


def test_rule_must_reference_existing_contact(client):
    r = client.post(
        "/v1/users",
        json={
            "name": "x",
            "email": "x@example.com",
            "notification_rules": [{"contact_index": 0, "delay_minutes": 0}],
        },
    )
    assert r.status_code == 422


def test_schedule_validation(client):
    u = make_user(client, "val")
    layer = {
        "name": "l",
        "start": "2026-01-05T09:00:00-05:00",
        "rotation": "weekly",
        "participants": [u["id"]],
    }
    bad_tz = client.post(
        "/v1/schedules", json={"name": "s", "spec": {"timezone": "Nope/Nope", "layers": [layer]}}
    )
    assert bad_tz.status_code == 422
    unknown = client.post(
        "/v1/schedules",
        json={
            "name": "s",
            "spec": {"timezone": "UTC", "layers": [{**layer, "participants": ["usr_missing"]}]},
        },
    )
    assert unknown.status_code == 422 and "usr_missing" in unknown.json()["detail"]


def test_shifts_endpoint_renders_overrides_and_gaps(client, team):
    sid = team["schedule"]["id"]
    client.post(
        f"/v1/schedules/{sid}/overrides",
        json={
            "user_id": team["mgr"]["id"],
            "starts_at": "2026-01-07T12:00:00Z",
            "ends_at": "2026-01-07T18:00:00Z",
        },
    )
    r = client.get(
        f"/v1/schedules/{sid}/shifts",
        params={"since": "2026-01-07T00:00:00Z", "until": "2026-01-14T00:00:00Z"},
    )
    assert r.status_code == 200, r.text
    users = [s["user_id"] for s in r.json()["shifts"]]
    assert users == [team["ada"]["id"], team["mgr"]["id"], team["ada"]["id"], team["bob"]["id"]]
    assert r.json()["gaps"] == []
    early = client.get(
        f"/v1/schedules/{sid}/shifts",
        params={"since": "2026-01-01T00:00:00Z", "until": "2026-01-06T00:00:00Z"},
    ).json()
    assert early["gaps"][0]["start"].startswith("2026-01-01")
    naive = client.get(
        f"/v1/schedules/{sid}/shifts",
        params={"since": "2026-01-01T00:00:00", "until": "2026-01-02T00:00:00"},
    )
    assert naive.status_code == 422


def test_oncall_endpoint_and_listing(client, team):
    sid = team["schedule"]["id"]
    assert client.get(f"/v1/schedules/{sid}/oncall").json()["user_id"] == team["ada"]["id"]
    r = client.get(f"/v1/schedules/{sid}/oncall", params={"at": "2026-01-13T12:00:00-05:00"})
    assert r.json()["user_id"] == team["bob"]["id"]
    listing = client.get("/v1/schedules").json()
    assert listing[0]["oncall_now"] == team["ada"]["id"]


def test_policy_rejects_unknown_targets(client):
    r = client.post(
        "/v1/escalation-policies",
        json={
            "name": "p",
            "spec": {
                "levels": [
                    {"delay_minutes": 5, "targets": [{"type": "schedule", "id": "sch_missing"}]}
                ]
            },
        },
    )
    assert r.status_code == 422


def test_incident_filters_and_404(client, team):
    a = trigger(client, team["key"], dedup_key="a")
    trigger(client, team["key"], dedup_key="b")
    client.post(f"/v1/incidents/{a['incident_id']}/resolve", json={})
    assert len(client.get("/v1/incidents", params={"status": "open"}).json()) == 1
    assert len(client.get("/v1/incidents", params={"status": "resolved"}).json()) == 1
    assert client.get("/v1/incidents", params={"status": "bogus"}).status_code == 422
    assert client.get("/v1/incidents/inc_missing").status_code == 404
    assert client.post(f"/v1/incidents/{a['incident_id']}/acknowledge", json={}).status_code == 409


def test_analytics(client, team, clock):
    ev = trigger(client, team["key"])
    trigger(client, team["key"])  # grouped
    clock.advance(minutes=4)
    client.post(f"/v1/incidents/{ev['incident_id']}/acknowledge", json={})
    clock.advance(minutes=6)
    client.post(f"/v1/incidents/{ev['incident_id']}/resolve", json={})
    stats = client.get("/v1/analytics").json()
    svc = stats["services"][0]
    assert svc["incidents"] == 1 and svc["alerts"] == 2
    assert svc["mtta_seconds"] == 240.0 and svc["mttr_seconds"] == 600.0
    assert stats["dedup_ratio"] == 2.0
    assert stats["noisiest"][0]["alerts"] == 2
