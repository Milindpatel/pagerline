-- pagerline schema v1

CREATE TABLE users (
    id          text PRIMARY KEY,
    name        text NOT NULL,
    email       text NOT NULL UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE contact_methods (
    id       text PRIMARY KEY,
    user_id  text NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind     text NOT NULL CHECK (kind IN ('email', 'sms', 'webhook')),
    address  text NOT NULL
);

CREATE TABLE notification_rules (
    id                 text PRIMARY KEY,
    user_id            text NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    contact_method_id  text NOT NULL REFERENCES contact_methods(id) ON DELETE CASCADE,
    delay_minutes      integer NOT NULL CHECK (delay_minutes BETWEEN 0 AND 1440),
    urgency            text NOT NULL DEFAULT 'any' CHECK (urgency IN ('high', 'low', 'any'))
);
CREATE INDEX notification_rules_user ON notification_rules (user_id);

CREATE TABLE schedules (
    id          text PRIMARY KEY,
    name        text NOT NULL,
    spec        jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE schedule_overrides (
    id           text PRIMARY KEY,
    schedule_id  text NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    user_id      text NOT NULL REFERENCES users(id),
    starts_at    timestamptz NOT NULL,
    ends_at      timestamptz NOT NULL,
    CHECK (ends_at > starts_at)
);
CREATE INDEX schedule_overrides_range ON schedule_overrides (schedule_id, starts_at, ends_at);

CREATE TABLE escalation_policies (
    id    text PRIMARY KEY,
    name  text NOT NULL,
    spec  jsonb NOT NULL
);

CREATE TABLE services (
    id                    text PRIMARY KEY,
    name                  text NOT NULL UNIQUE,
    routing_key           text NOT NULL UNIQUE,
    escalation_policy_id  text NOT NULL REFERENCES escalation_policies(id),
    ack_timeout_minutes   integer CHECK (ack_timeout_minutes BETWEEN 1 AND 1440),
    created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE maintenance_windows (
    id          text PRIMARY KEY,
    service_id  text NOT NULL REFERENCES services(id) ON DELETE CASCADE,
    starts_at   timestamptz NOT NULL,
    ends_at     timestamptz NOT NULL,
    reason      text NOT NULL DEFAULT '',
    CHECK (ends_at > starts_at)
);
CREATE INDEX maintenance_windows_service ON maintenance_windows (service_id, starts_at, ends_at);

CREATE TABLE incidents (
    id                text PRIMARY KEY,
    number            bigserial UNIQUE,
    service_id        text NOT NULL REFERENCES services(id),
    dedup_key         text NOT NULL,
    status            text NOT NULL CHECK (status IN ('triggered', 'acknowledged', 'resolved')),
    urgency           text NOT NULL CHECK (urgency IN ('high', 'low')),
    severity          text NOT NULL,
    title             text NOT NULL,
    alert_count       integer NOT NULL DEFAULT 1,
    escalation_level  integer NOT NULL DEFAULT 0,
    escalation_loop   integer NOT NULL DEFAULT 0,
    -- assignment epoch: bumped on every escalation/ack/resolve so stale timers are ignored
    generation        integer NOT NULL DEFAULT 0,
    assigned_to       text[] NOT NULL DEFAULT '{}',
    acknowledged_by   text REFERENCES users(id),
    created_at        timestamptz NOT NULL,
    last_alert_at     timestamptz NOT NULL,
    acknowledged_at   timestamptz,
    resolved_at       timestamptz
);
-- at most one open incident per (service, dedup_key): the dedup guarantee
CREATE UNIQUE INDEX incidents_open_dedup ON incidents (service_id, dedup_key)
    WHERE status <> 'resolved';
CREATE INDEX incidents_status ON incidents (status, created_at DESC);

CREATE TABLE alerts (
    id           bigserial PRIMARY KEY,
    service_id   text NOT NULL REFERENCES services(id),
    incident_id  text REFERENCES incidents(id),
    action       text NOT NULL,
    dedup_key    text NOT NULL,
    severity     text,
    summary      text,
    source       text,
    payload      jsonb NOT NULL DEFAULT '{}',
    suppressed   boolean NOT NULL DEFAULT false,
    received_at  timestamptz NOT NULL
);
CREATE INDEX alerts_incident ON alerts (incident_id);

CREATE TABLE incident_log (
    id           bigserial PRIMARY KEY,
    incident_id  text NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    at           timestamptz NOT NULL,
    kind         text NOT NULL,
    message      text NOT NULL,
    data         jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX incident_log_incident ON incident_log (incident_id, id);

CREATE TABLE jobs (
    id           bigserial PRIMARY KEY,
    kind         text NOT NULL CHECK (kind IN ('escalate', 'ack_timeout', 'notify')),
    incident_id  text NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    generation   integer NOT NULL,
    run_at       timestamptz NOT NULL,
    payload      jsonb NOT NULL DEFAULT '{}',
    attempts     integer NOT NULL DEFAULT 0,
    last_error   text,
    dead         boolean NOT NULL DEFAULT false
);
CREATE INDEX jobs_due ON jobs (run_at) WHERE NOT dead;

CREATE TABLE notifications (
    id                 bigserial PRIMARY KEY,
    incident_id        text NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    user_id            text NOT NULL REFERENCES users(id),
    contact_method_id  text REFERENCES contact_methods(id) ON DELETE SET NULL,
    kind               text NOT NULL,
    address            text NOT NULL,
    status             text NOT NULL CHECK (status IN ('sent', 'failed')),
    attempt            integer NOT NULL,
    error              text,
    created_at         timestamptz NOT NULL
);
CREATE INDEX notifications_incident ON notifications (incident_id);
