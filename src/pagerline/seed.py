"""Populate a running pagerline with a demo team and fire some alerts.

pagerline-seed --url http://localhost:8000 --token dev-admin-token
"""

from __future__ import annotations

import argparse
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx


def seed(client: httpx.Client) -> dict[str, Any]:
    def post(path: str, body: dict[str, Any], **kw: Any) -> dict[str, Any]:
        r = client.post(path, json=body, **kw)
        r.raise_for_status()
        return r.json()

    stamp = datetime.now(UTC).strftime("%H%M%S")
    people = [
        ("Ada Lovelace", "ada"),
        ("Grace Hopper", "grace"),
        ("Linus Pauling", "linus"),
        ("Edsger Dijkstra", "edsger"),
    ]
    users = []
    for name, handle in people:
        users.append(
            post(
                "/v1/users",
                {
                    "name": name,
                    "email": f"{handle}+{stamp}@example.com",
                    "contact_methods": [
                        {"kind": "email", "address": f"{handle}@example.com"},
                        {"kind": "sms", "address": "+15555550100"},
                    ],
                    "notification_rules": [
                        {"contact_index": 0, "delay_minutes": 0},
                        {"contact_index": 1, "delay_minutes": 3, "urgency": "high"},
                    ],
                },
            )
        )
    ids = [u["id"] for u in users]
    monday = (datetime.now(UTC) - timedelta(days=datetime.now(UTC).weekday())).replace(
        hour=14, minute=0, second=0, microsecond=0
    )
    primary = post(
        "/v1/schedules",
        {
            "name": f"Platform primary {stamp}",
            "spec": {
                "timezone": "America/Toronto",
                "layers": [
                    {
                        "name": "Weekly rotation",
                        "start": monday.isoformat(),
                        "rotation": "weekly",
                        "participants": ids[:3],
                    },
                    {
                        "name": "Business-hours day shift",
                        "start": monday.isoformat(),
                        "rotation": "daily",
                        "participants": [ids[3], ids[0]],
                        "restrictions": [
                            {"kind": "daily", "start_time": "09:00", "duration_minutes": 480}
                        ],
                    },
                ],
            },
        },
    )
    policy = post(
        "/v1/escalation-policies",
        {
            "name": f"Platform {stamp}",
            "spec": {
                "repeat": 1,
                "levels": [
                    {"delay_minutes": 5, "targets": [{"type": "schedule", "id": primary["id"]}]},
                    {"delay_minutes": 10, "targets": [{"type": "user", "id": ids[3]}]},
                ],
            },
        },
    )
    service = post(
        "/v1/services",
        {
            "name": f"checkout-api {stamp}",
            "escalation_policy_id": policy["id"],
            "ack_timeout_minutes": 30,
        },
    )
    hdr = {"X-Routing-Key": service["routing_key"]}
    results = []
    for pct in (91, 93, 97):
        results.append(
            post(
                "/v1/events",
                {
                    "event_action": "trigger",
                    "payload": {
                        "summary": f"Disk {pct}% full on 10.0.0.{pct % 10}",
                        "source": "db-1",
                        "severity": "critical",
                    },
                },
                headers=hdr,
            )
        )
    results.append(
        post(
            "/v1/events",
            {
                "event_action": "trigger",
                "payload": {
                    "summary": "p99 latency above 800ms",
                    "source": "lb-2",
                    "severity": "warning",
                },
            },
            headers=hdr,
        )
    )
    return {"service": service, "schedule": primary, "policy": policy, "events": results}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default=os.environ.get("PAGERLINE_URL", "http://localhost:8000"))
    ap.add_argument("--token", default=os.environ.get("PAGERLINE_ADMIN_TOKEN", "dev-admin-token"))
    args = ap.parse_args()
    with httpx.Client(base_url=args.url, headers={"Authorization": f"Bearer {args.token}"}) as c:
        out = seed(c)
    print(f"service      {out['service']['name']}")
    print(f"routing key  {out['service']['routing_key']}")
    for e in out["events"]:
        print(f"event        {e['status']:<9} incident #{e['incident_number']}  {e['dedup_key']}")
    print(f"dashboard    {args.url}/")


if __name__ == "__main__":
    main()
