"""Request bodies for the HTTP API."""

from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from ..domain.escalation import PolicySpec
from ..domain.events import Event
from ..domain.schedule import ScheduleSpec


class ContactIn(BaseModel):
    kind: Literal["email", "sms", "webhook"]
    address: str = Field(min_length=3, max_length=500)


class RuleIn(BaseModel):
    contact_index: int = Field(ge=0, description="Index into contact_methods")
    delay_minutes: int = Field(ge=0, le=1440)
    urgency: Literal["high", "low", "any"] = "any"


class UserIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)
    contact_methods: list[ContactIn] = Field(default_factory=list, max_length=10)
    notification_rules: list[RuleIn] = Field(default_factory=list, max_length=20)


class ScheduleIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    spec: ScheduleSpec


class OverrideIn(BaseModel):
    user_id: str
    starts_at: AwareDatetime
    ends_at: AwareDatetime


class PolicyIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    spec: PolicySpec


class ServiceIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    escalation_policy_id: str
    ack_timeout_minutes: int | None = Field(default=None, ge=1, le=1440)


class MaintenanceIn(BaseModel):
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    reason: str = Field(default="", max_length=500)


class EventIn(Event):
    routing_key: str | None = Field(default=None, description="Alternative to X-Routing-Key")


class ActorIn(BaseModel):
    user_id: str | None = None
