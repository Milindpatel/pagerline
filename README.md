# pagerline

[![CI](https://github.com/Milindpatel/pagerline/actions/workflows/ci.yml/badge.svg)](https://github.com/Milindpatel/pagerline/actions/workflows/ci.yml)

**pagerline** is a self-hostable on-call and incident escalation engine — the core of a PagerDuty/Opsgenie-style system — written in Python on FastAPI and PostgreSQL. Monitoring tools post alerts to an Events API; pagerline deduplicates them into incidents, works out who is on call from layered rotation schedules (correctly across daylight-saving changes), pages them through their personal notification rules, and escalates on durable timers until someone acknowledges. The interesting part is that every timer is just a row in Postgres guarded by an *assignment generation* fence, so acks, escalations and worker crashes can race freely without anyone getting paged twice or paged after the incident was handled.

## Features

- **Events API** (`trigger` / `acknowledge` / `resolve`) authenticated per service by routing key, PagerDuty-v2-shaped.
- **Alert deduplication** — explicit `dedup_key`, or an automatic fingerprint that normalises volatile tokens (`"Disk 91% full on 10.0.0.4"` ≡ `"disk 97% full on 10.0.0.9"`). A partial unique index guarantees at most one open incident per key, even under concurrent triggers.
- **Schedule engine** — stacked rotation layers (daily / weekly / fixed-hours), weekly or daily restriction windows ("business hours", "weekends"), and overrides. Daily/weekly hand-offs keep their **local wall-clock time across DST** (a weekly turn may be 167h or 169h long); hours-based rotations deliberately don't. Gap detection reports uncovered time.
- **Escalation policies** — ordered levels targeting users or schedules, per-level delays, and policy repeats; manual "escalate now".
- **Personal notification rules** — e.g. email immediately, SMS after 3 minutes for high-urgency only. Low-urgency incidents page once and never escalate.
- **Acknowledgement timeout** — an ack that sits too long without a resolve re-triggers the incident.
- **Maintenance windows** suppress triggers (alerts are still recorded).
- **Durable timer worker** — `FOR UPDATE SKIP LOCKED` job claiming, retries with exponential backoff, dead-lettering, horizontally scalable.
- **Audit timeline** per incident and **analytics**: MTTA, MTTR, escalation counts, alerts-per-incident and noisiest alert sources.
- **Dashboard** — open incidents with ack/escalate/resolve, who's on call now, and incident timelines.
- **Offline by default** — a mock notifier records deliveries so tests and demos need no external accounts; `PAGERLINE_NOTIFIER=live` POSTs real webhooks.

## Architecture

```mermaid
flowchart LR
    M[Monitoring tools] -- "POST /v1/events<br/>X-Routing-Key" --> API
    U[Responders / dashboard] -- "ack · resolve · escalate" --> API
    subgraph pagerline
        API[FastAPI app] --> ING[Ingest + dedup]
        ING --> SM[Incident state machine]
        SM --> ESC[Escalation planner]
        ESC --> SCH[Schedule engine<br/>layers · restrictions · overrides]
        SM -- "jobs(generation, run_at)" --> PG[(PostgreSQL)]
        W1[Worker 1] & W2[Worker N] -- "SKIP LOCKED claim" --> PG
        W1 & W2 --> SM
        W1 & W2 --> N[Notifier<br/>mock · webhook]
    end
    N --> P[Email / SMS / Webhook]
```

```
src/pagerline/
  domain/        pure logic, no I/O — easy to unit-test
    schedule.py    rotation layers, DST-aware hand-offs, restrictions, render/oncall_at/gaps
    intervals.py   half-open interval algebra (paint, subtract, intersect, merge)
    escalation.py  policy model and next_position()
    events.py      Events API contract, summary normalisation, fingerprinting
  services/      transactional application logic on psycopg 3
    incidents.py   ingest, state machine, generation fencing, paging
    worker.py      durable timer processing, retries, dead letters
    directory.py   users, schedules, overrides, policies, services, maintenance
    analytics.py   MTTA / MTTR / noise
    notifier.py    delivery providers
  api/           FastAPI routes + request schemas
  migrations/    plain SQL, applied under an advisory lock
  static/        single-file dashboard
```

### The generation fence

Every incident row has an integer `generation`. Anything that changes who should be paged — escalation, acknowledgement, resolution, ack timeout — increments it in the same transaction. Every timer job records the generation it was scheduled under. When a worker claims a job it locks the incident row and compares: a mismatch means the job is stale and it is deleted without effect.

That makes the hard races boring:

| Race | Outcome |
| --- | --- |
| Responder acks while the "escalate to level 2" timer is firing | Whichever commits first wins the row lock; the other sees a new generation and does nothing. |
| Incident escalates while level 1's "SMS after 3 min" reminder is pending | The reminder is fenced off; only level 2 gets paged. |
| Worker crashes mid-job | The transaction rolls back, the row lock is released, another worker retries the job. |
| Two workers poll at once | `SKIP LOCKED` hands them different jobs. |

No timer ever has to be found and cancelled.

## Tech stack

Python 3.13 · FastAPI · Pydantic v2 · psycopg 3 (+ pool) · PostgreSQL 16/17 · `zoneinfo` · vanilla JS dashboard · pytest · Ruff · Docker Compose · GitHub Actions.

## Quick start

With Docker (API on :8000, two workers, Postgres):

```bash
docker compose up --build
# in another shell
pip install -e .            # for the seed CLI
pagerline-seed              # creates a demo team, schedule, policy, service and fires alerts
open http://localhost:8000  # admin token: dev-admin-token
```

Without Docker (needs a local PostgreSQL):

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env && export $(grep -v '^#' .env | xargs)
createdb pagerline
pagerline-api &             # migrations run automatically
pagerline-worker &
pagerline-seed
```

Send your own alert:

```bash
curl -X POST localhost:8000/v1/events \
  -H "X-Routing-Key: <routing key printed by pagerline-seed>" \
  -H "Content-Type: application/json" \
  -d '{"event_action":"trigger","payload":{"summary":"Disk 95% full on 10.0.0.4","source":"db-1","severity":"critical"}}'
```

Interactive API docs live at `http://localhost:8000/docs`.

### API overview

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/v1/events` | Trigger / acknowledge / resolve (routing-key auth) |
| POST/GET | `/v1/users` | Users with contact methods and notification rules |
| POST/GET | `/v1/schedules` | Schedules (list includes `oncall_now`) |
| GET | `/v1/schedules/{id}/oncall?at=` | Who is on call at an instant |
| GET | `/v1/schedules/{id}/shifts?since=&until=` | Rendered roster plus coverage gaps |
| POST | `/v1/schedules/{id}/overrides` | Temporary override |
| POST | `/v1/escalation-policies` | Escalation policy |
| POST/GET | `/v1/services` | Services (returns `routing_key`) |
| POST | `/v1/services/{id}/maintenance` | Maintenance window |
| GET | `/v1/incidents?status=open` | Incident list |
| GET | `/v1/incidents/{id}` | Incident with timeline and delivery log |
| POST | `/v1/incidents/{id}/acknowledge` · `/resolve` · `/escalate` | Responder actions |
| GET | `/v1/analytics?days=7` | MTTA, MTTR, noise |

Admin endpoints take `Authorization: Bearer $PAGERLINE_ADMIN_TOKEN`.

## Testing

```bash
ruff check . && ruff format --check .
createdb pagerline_test     # once
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/pagerline_test pytest
```

57 tests:

- **Unit (32)** — schedule engine (round-robin, layer priority, restrictions that wrap weekends, overrides, spring-forward/fall-back hand-offs, hand-offs that land inside the DST gap, ambiguous times, a seeded randomised consistency check across five time zones), interval algebra, escalation walking, fingerprinting.
- **Integration (25)** against real PostgreSQL through the HTTP API with a frozen clock — the full trigger → notify → escalate → ack → resolve path, dedup grouping and re-open, **16 concurrent triggers producing exactly one incident**, **4 parallel workers delivering each notification exactly once**, ack fencing, ack timeout, policy exhaustion, retry/backoff/dead-letter, maintenance suppression, low urgency, overrides, schedule gaps, auth and validation, analytics.

Integration tests skip when no database is reachable; CI sets `PAGERLINE_REQUIRE_DB=1` so they fail instead.

## Design decisions & trade-offs

- **Postgres as the queue.** Timers need to be transactional with the incident state they depend on; putting them in the same database means "ack + cancel future pages" is one commit. The cost is polling latency (configurable, 1s default) and a ceiling far beyond what an on-call system needs.
- **Fence, don't cancel.** Deleting outstanding jobs on every state change is error-prone and races with in-flight workers. A monotonically increasing generation turns cancellation into a cheap comparison.
- **At-least-once delivery.** A provider call that succeeds right before a crash can be repeated. For paging, a duplicate SMS is far better than a missed one; the delivery log makes repeats visible.
- **Wall-clock hand-offs.** People think of "Monday 09:00 hand-off", not "every 168 hours". Daily/weekly rotations are computed in local time and converted per boundary; the `hours` rotation exists for follow-the-sun shifts where absolute length matters.
- **Gap-free incident numbers.** Repeated triggers take an `UPDATE` fast path; only genuinely racing first triggers fall through to `INSERT … ON CONFLICT`, so sequence values are rarely burned.
- **Pure domain layer.** Scheduling and escalation logic has no I/O, which is why the DST and randomised tests run in milliseconds.
- **Plain SQL over an ORM.** The concurrency guarantees depend on specific statements (`ON CONFLICT … WHERE`, `FOR UPDATE SKIP LOCKED`, `xmax = 0`); keeping them visible was worth more than the abstraction.

## Roadmap

- Real email (SMTP) and SMS (Twilio) providers behind the notifier interface
- Slack / Teams interactive acknowledgements
- Shift-coverage alerts when a schedule has upcoming gaps
- Event-driven alert grouping windows and flapping suppression
- Role-based access control and per-user API tokens
- iCal export of personal on-call shifts
- Postmortem templates generated from the incident timeline

## License

MIT — see [LICENSE](LICENSE).
