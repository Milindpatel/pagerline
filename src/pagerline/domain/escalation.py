"""Escalation policies: who gets paged, and when the page moves on.

A policy is an ordered list of levels. Level *i* is paged, and if nobody has
acknowledged after ``delay_minutes`` the incident moves to level *i+1*. After
the last level the policy loops back to level 0 up to ``repeat`` more times,
then stops ("escalation exhausted").
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class Target(BaseModel):
    type: Literal["user", "schedule"]
    id: str = Field(min_length=1)


class Level(BaseModel):
    delay_minutes: int = Field(ge=1, le=24 * 60)
    targets: list[Target] = Field(min_length=1, max_length=20)


class PolicySpec(BaseModel):
    levels: list[Level] = Field(min_length=1, max_length=20)
    repeat: int = Field(default=0, ge=0, le=9)


def next_position(policy: PolicySpec, level: int, loop: int) -> tuple[int, int] | None:
    """The (level, loop) to escalate to from ``(level, loop)``, or None if exhausted."""
    if not 0 <= level < len(policy.levels):
        raise ValueError(f"level {level} outside policy")
    if level + 1 < len(policy.levels):
        return level + 1, loop
    if loop < policy.repeat:
        return 0, loop + 1
    return None


def total_steps(policy: PolicySpec) -> int:
    """How many levels get paged before the policy gives up."""
    return len(policy.levels) * (policy.repeat + 1)
