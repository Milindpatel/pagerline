"""HTTP API and dashboard."""

import logging
import secrets
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
from importlib import resources
from typing import Annotated, Any

import psycopg
from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from psycopg_pool import ConnectionPool

from .. import __version__
from ..clock import Clock, SystemClock
from ..config import Settings
from ..db import make_pool, migrate
from ..errors import Invalid, PagerlineError, Unauthorized
from ..services import analytics, directory
from ..services import incidents as inc_svc
from ..services.notifier import Notifier, build_notifier
from . import schemas

log = logging.getLogger("pagerline.api")


def create_app(
    settings: Settings | None = None,
    *,
    pool: ConnectionPool | None = None,
    clock: Clock | None = None,
    notifier: Notifier | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    owns_pool = pool is None

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        if app.state.pool is None:
            app.state.pool = make_pool(settings.database_url)
        if settings.auto_migrate:
            with app.state.pool.connection() as conn:
                migrate(conn)
        yield
        if owns_pool:
            app.state.pool.close()

    app = FastAPI(title="pagerline", version=__version__, lifespan=lifespan)
    app.state.pool = pool
    app.state.clock = clock or SystemClock()
    app.state.notifier = notifier or build_notifier(settings.notifier)
    app.state.settings = settings

    @app.exception_handler(PagerlineError)
    async def _domain_error(_: Request, exc: PagerlineError) -> JSONResponse:
        return JSONResponse({"error": exc.code, "detail": str(exc)}, status_code=exc.status_code)

    def conn_dep(request: Request) -> Iterator[psycopg.Connection]:
        with request.app.state.pool.connection() as conn:
            yield conn

    def now_dep(request: Request) -> datetime:
        return request.app.state.clock.now()

    def admin(authorization: Annotated[str | None, Header()] = None) -> None:
        expected = f"Bearer {settings.admin_token}"
        if not authorization or not secrets.compare_digest(authorization, expected):
            raise Unauthorized("missing or invalid admin token")

    Conn = Annotated[psycopg.Connection, Depends(conn_dep)]
    Now = Annotated[datetime, Depends(now_dep)]
    Admin = [Depends(admin)]

    # --- health & dashboard -------------------------------------------------

    @app.get("/healthz")
    def healthz(conn: Conn) -> dict[str, Any]:
        conn.execute("SELECT 1")
        return {"ok": True, "version": __version__}

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard() -> str:
        return resources.files("pagerline.static").joinpath("index.html").read_text()

    # --- events (routing-key auth) -------------------------------------------

    @app.post("/v1/events", status_code=202)
    def post_event(
        body: schemas.EventIn,
        conn: Conn,
        now: Now,
        x_routing_key: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        key = x_routing_key or body.routing_key
        if not key:
            raise Unauthorized("routing key required (X-Routing-Key header or routing_key field)")
        service = directory.service_by_routing_key(conn, key)
        if service is None:
            raise Unauthorized("unknown routing key")
        return asdict(inc_svc.ingest(conn, service, body, now))

    # --- users ------------------------------------------------------------------

    @app.post("/v1/users", status_code=201, dependencies=Admin)
    def create_user(body: schemas.UserIn, conn: Conn) -> dict[str, Any]:
        return directory.create_user(
            conn,
            body.name,
            body.email,
            [directory.ContactInput(c.kind, c.address) for c in body.contact_methods],
            [
                directory.RuleInput(r.contact_index, r.delay_minutes, r.urgency)
                for r in body.notification_rules
            ],
        )

    @app.get("/v1/users", dependencies=Admin)
    def list_users(conn: Conn) -> list[dict[str, Any]]:
        return directory.list_users(conn)

    @app.get("/v1/users/{user_id}", dependencies=Admin)
    def get_user(user_id: str, conn: Conn) -> dict[str, Any]:
        return directory.get_user(conn, user_id)

    # --- schedules ----------------------------------------------------------------

    @app.post("/v1/schedules", status_code=201, dependencies=Admin)
    def create_schedule(body: schemas.ScheduleIn, conn: Conn) -> dict[str, Any]:
        return directory.create_schedule(conn, body.name, body.spec)

    @app.get("/v1/schedules", dependencies=Admin)
    def list_schedules(conn: Conn, now: Now) -> list[dict[str, Any]]:
        out = []
        for s in directory.list_schedules(conn):
            out.append({**s, "oncall_now": directory.oncall(conn, s["id"], now)})
        return out

    @app.get("/v1/schedules/{schedule_id}", dependencies=Admin)
    def get_schedule(schedule_id: str, conn: Conn) -> dict[str, Any]:
        return directory.get_schedule(conn, schedule_id)

    @app.get("/v1/schedules/{schedule_id}/oncall", dependencies=Admin)
    def get_oncall(
        schedule_id: str, conn: Conn, now: Now, at: datetime | None = None
    ) -> dict[str, Any]:
        at = at or now
        if at.tzinfo is None:
            raise Invalid("`at` needs a UTC offset")
        return {"at": at, "user_id": directory.oncall(conn, schedule_id, at)}

    @app.get("/v1/schedules/{schedule_id}/shifts", dependencies=Admin)
    def get_shifts(
        schedule_id: str,
        conn: Conn,
        since: datetime,
        until: datetime,
    ) -> dict[str, Any]:
        if since.tzinfo is None or until.tzinfo is None:
            raise Invalid("since/until need a UTC offset, e.g. 2026-03-01T00:00:00Z")
        rendered = directory.render_schedule(conn, schedule_id, since, until)
        return {
            "shifts": [asdict(s) for s in rendered["shifts"]],
            "gaps": [{"start": a, "end": b} for a, b in rendered["gaps"]],
        }

    @app.post("/v1/schedules/{schedule_id}/overrides", status_code=201, dependencies=Admin)
    def create_override(schedule_id: str, body: schemas.OverrideIn, conn: Conn) -> dict[str, Any]:
        return directory.add_override(conn, schedule_id, body.user_id, body.starts_at, body.ends_at)

    # --- policies & services ----------------------------------------------------------

    @app.post("/v1/escalation-policies", status_code=201, dependencies=Admin)
    def create_policy(body: schemas.PolicyIn, conn: Conn) -> dict[str, Any]:
        return directory.create_policy(conn, body.name, body.spec)

    @app.post("/v1/services", status_code=201, dependencies=Admin)
    def create_service(body: schemas.ServiceIn, conn: Conn) -> dict[str, Any]:
        return directory.create_service(
            conn, body.name, body.escalation_policy_id, body.ack_timeout_minutes
        )

    @app.get("/v1/services", dependencies=Admin)
    def list_services(conn: Conn) -> list[dict[str, Any]]:
        return directory.list_services(conn)

    @app.post("/v1/services/{service_id}/maintenance", status_code=201, dependencies=Admin)
    def create_maintenance(
        service_id: str, body: schemas.MaintenanceIn, conn: Conn
    ) -> dict[str, Any]:
        return directory.add_maintenance(
            conn, service_id, body.starts_at, body.ends_at, body.reason
        )

    # --- incidents ----------------------------------------------------------------------

    @app.get("/v1/incidents", dependencies=Admin)
    def list_incidents(
        conn: Conn,
        status: Annotated[
            str | None, Query(pattern="^(open|triggered|acknowledged|resolved)$")
        ] = None,
        service_id: str | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
    ) -> list[dict[str, Any]]:
        return inc_svc.list_incidents(conn, status, service_id, limit)

    @app.get("/v1/incidents/{incident_id}", dependencies=Admin)
    def get_incident(incident_id: str, conn: Conn) -> dict[str, Any]:
        return inc_svc.get_incident(conn, incident_id)

    @app.post("/v1/incidents/{incident_id}/acknowledge", dependencies=Admin)
    def ack(incident_id: str, body: schemas.ActorIn, conn: Conn, now: Now) -> dict[str, Any]:
        return inc_svc.acknowledge(conn, incident_id, body.user_id, now)

    @app.post("/v1/incidents/{incident_id}/resolve", dependencies=Admin)
    def resolve(incident_id: str, body: schemas.ActorIn, conn: Conn, now: Now) -> dict[str, Any]:
        return inc_svc.resolve(conn, incident_id, body.user_id, now)

    @app.post("/v1/incidents/{incident_id}/escalate", dependencies=Admin)
    def escalate(incident_id: str, conn: Conn, now: Now) -> dict[str, Any]:
        return inc_svc.escalate_now(conn, incident_id, now)

    # --- analytics -------------------------------------------------------------------------

    @app.get("/v1/analytics", dependencies=Admin)
    def get_analytics(
        conn: Conn, now: Now, days: Annotated[int, Query(ge=1, le=365)] = 7
    ) -> dict[str, Any]:
        return analytics.summary(conn, now - timedelta(days=days), now)

    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    uvicorn.run(create_app(), host="0.0.0.0", port=8000)
