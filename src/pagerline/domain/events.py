"""Inbound event contract and alert fingerprinting."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

Severity = Literal["critical", "error", "warning", "info"]
Urgency = Literal["high", "low"]

_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")
_HEX = re.compile(r"\b(?:0x)?[0-9a-f]{8,}\b")
_NUM = re.compile(r"\d+(?:\.\d+)?")
_WS = re.compile(r"\s+")


class Payload(BaseModel):
    summary: str = Field(min_length=1, max_length=1024)
    source: str = Field(min_length=1, max_length=255)
    severity: Severity
    component: str | None = Field(default=None, max_length=255)
    custom_details: dict[str, Any] = Field(default_factory=dict)


class Event(BaseModel):
    event_action: Literal["trigger", "acknowledge", "resolve"]
    dedup_key: str | None = Field(default=None, min_length=1, max_length=255)
    payload: Payload | None = None


def normalize_summary(summary: str) -> str:
    """Strip the volatile parts of an alert message so repeats group together.

    ``"Disk 91% full on 10.0.0.4"`` and ``"disk 97% full on 10.0.0.9"`` both
    become ``"disk <n>% full on <ip>"``.
    """
    s = summary.lower()
    s = _UUID.sub("<uuid>", s)
    s = _IPV4.sub("<ip>", s)
    s = _HEX.sub("<hex>", s)
    s = _NUM.sub("<n>", s)
    return _WS.sub(" ", s).strip()


def fingerprint(payload: Payload) -> str:
    """Stable dedup key for a trigger that did not carry one."""
    parts = [
        payload.source.lower(),
        (payload.component or "").lower(),
        normalize_summary(payload.summary),
    ]
    return "fp_" + hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:20]


def urgency_for(severity: str) -> Urgency:
    return "high" if severity in ("critical", "error") else "low"
