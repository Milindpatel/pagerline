"""Long-running timer worker: ``python -m pagerline.worker``.

Run as many replicas as you like; SKIP LOCKED keeps them from colliding.
"""

from __future__ import annotations

import logging
import signal
import time

from .clock import SystemClock
from .config import Settings
from .db import connect, migrate
from .services.notifier import build_notifier
from .services.worker import run_due

log = logging.getLogger("pagerline.worker")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings.from_env()
    notifier = build_notifier(settings.notifier)
    clock = SystemClock()
    stopping = False

    def _stop(*_: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    conn = connect(settings.database_url)
    if settings.auto_migrate:
        migrate(conn)
    log.info("worker started (notifier=%s)", settings.notifier)
    while not stopping:
        try:
            stats = run_due(conn, notifier, clock.now())
            if stats.processed or stats.stale or stats.retried or stats.dead:
                log.info("tick %s", stats)
        except Exception:  # keep the loop alive across transient DB errors
            log.exception("tick failed; reconnecting")
            try:
                conn.close()
            finally:
                time.sleep(2)
                conn = connect(settings.database_url)
        time.sleep(settings.worker_interval_seconds)
    conn.close()
    log.info("worker stopped")


if __name__ == "__main__":
    main()
