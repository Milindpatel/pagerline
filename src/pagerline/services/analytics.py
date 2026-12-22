"""Operational metrics: MTTA, MTTR, noise."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import psycopg


def summary(conn: psycopg.Connection, since: datetime, until: datetime) -> dict[str, Any]:
    services = conn.execute(
        """
        SELECT s.id AS service_id, s.name AS service_name,
               count(i.id)                                            AS incidents,
               count(i.id) FILTER (WHERE i.status <> 'resolved')      AS open,
               coalesce(sum(i.alert_count), 0)                        AS alerts,
               avg(extract(epoch FROM i.acknowledged_at - i.created_at))  AS mtta_seconds,
               avg(extract(epoch FROM i.resolved_at - i.created_at))      AS mttr_seconds,
               count(i.id) FILTER (WHERE i.escalation_level > 0 OR i.escalation_loop > 0)
                                                                      AS escalated
        FROM services s
        LEFT JOIN incidents i ON i.service_id = s.id AND i.created_at >= %(since)s
                                 AND i.created_at < %(until)s
        GROUP BY s.id, s.name
        ORDER BY incidents DESC, s.name
        """,
        {"since": since, "until": until},
    ).fetchall()
    for s in services:
        for k in ("mtta_seconds", "mttr_seconds"):
            s[k] = round(float(s[k]), 1) if s[k] is not None else None
    noisy = conn.execute(
        """
        SELECT a.dedup_key, s.name AS service_name, count(*) AS alerts,
               count(DISTINCT a.incident_id) AS incidents, max(a.summary) AS sample_summary
        FROM alerts a JOIN services s ON s.id = a.service_id
        WHERE a.action = 'trigger' AND a.received_at >= %(since)s AND a.received_at < %(until)s
        GROUP BY a.dedup_key, s.name
        ORDER BY alerts DESC LIMIT 10
        """,
        {"since": since, "until": until},
    ).fetchall()
    suppressed = conn.execute(
        "SELECT count(*) AS n FROM alerts WHERE suppressed AND received_at >= %s AND received_at < %s",
        (since, until),
    ).fetchone()["n"]
    total_alerts = sum(int(s["alerts"]) for s in services)
    total_incidents = sum(int(s["incidents"]) for s in services)
    return {
        "since": since,
        "until": until,
        "services": services,
        "noisiest": noisy,
        "suppressed_alerts": suppressed,
        "dedup_ratio": round(total_alerts / total_incidents, 2) if total_incidents else None,
    }
