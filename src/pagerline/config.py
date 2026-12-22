"""Environment-driven settings."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    admin_token: str
    notifier: str  # "mock" (offline, default) or "live" (real webhooks)
    worker_interval_seconds: float
    auto_migrate: bool

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            database_url=os.environ.get(
                "DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/pagerline"
            ),
            admin_token=os.environ.get("PAGERLINE_ADMIN_TOKEN", "dev-admin-token"),
            notifier=os.environ.get("PAGERLINE_NOTIFIER", "mock"),
            worker_interval_seconds=float(os.environ.get("PAGERLINE_WORKER_INTERVAL", "1.0")),
            auto_migrate=os.environ.get("PAGERLINE_AUTO_MIGRATE", "1") == "1",
        )
