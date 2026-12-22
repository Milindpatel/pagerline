"""Notification delivery providers.

``MockNotifier`` is the default: it records deliveries in memory so tests and
the demo run fully offline. Any address containing ``fail`` raises, which makes
retry behaviour easy to exercise. ``LiveNotifier`` POSTs webhook contact
methods for real; email and SMS stay mocked until a provider is configured
(see the roadmap).
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Protocol

import httpx

log = logging.getLogger("pagerline.notifier")


class DeliveryError(Exception):
    pass


@dataclass(frozen=True)
class Message:
    incident_id: str
    incident_number: int
    title: str
    urgency: str
    service: str
    status: str

    def text(self) -> str:
        return f"[{self.urgency.upper()}] #{self.incident_number} {self.title} ({self.service})"


class Notifier(Protocol):
    def send(self, kind: str, address: str, message: Message) -> None: ...


@dataclass
class MockNotifier:
    sent: list[tuple[str, str, Message]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def send(self, kind: str, address: str, message: Message) -> None:
        if "fail" in address:
            raise DeliveryError(f"mock provider rejected {kind} to {address}")
        with self._lock:
            self.sent.append((kind, address, message))
        log.info("mock %s -> %s: %s", kind, address, message.text())


class LiveNotifier:
    def __init__(self, timeout: float = 5.0, fallback: Notifier | None = None) -> None:
        self._client = httpx.Client(timeout=timeout)
        self._fallback = fallback or MockNotifier()

    def send(self, kind: str, address: str, message: Message) -> None:
        if kind != "webhook":
            self._fallback.send(kind, address, message)
            return
        try:
            resp = self._client.post(
                address,
                json={
                    "incident_id": message.incident_id,
                    "number": message.incident_number,
                    "title": message.title,
                    "urgency": message.urgency,
                    "service": message.service,
                    "status": message.status,
                    "text": message.text(),
                },
            )
        except httpx.HTTPError as exc:
            raise DeliveryError(str(exc)) from exc
        if resp.status_code >= 300:
            raise DeliveryError(f"webhook returned HTTP {resp.status_code}")


def build_notifier(mode: str) -> Notifier:
    if mode == "live":
        return LiveNotifier()
    if mode == "mock":
        return MockNotifier()
    raise ValueError(f"unknown notifier mode {mode!r}")
