"""Safe contracts for consulting an optional Hermes engineering skill."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, Field, StringConstraints

from autocoding_agent.model.common import utc_now

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
PromptText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=3000),
]


class HermesSkillSummary(BaseModel):
    """One host-discovered skill that Claude may explicitly request."""

    name: ShortText
    category: ShortText
    description: ShortText


class HermesSkillRequest(BaseModel):
    """A bounded, model-authored request for reusable engineering guidance."""

    skill: ShortText
    question: PromptText
    reason: ShortText


class HermesSkillResult(BaseModel):
    """Sanitized output returned by the external Hermes CLI."""

    invocation_id: str = Field(default_factory=lambda: str(uuid4()))
    skill: ShortText
    category: ShortText
    question: PromptText
    output: str = Field(min_length=1, max_length=16000)
    duration_ms: int = Field(ge=0)
    input_redacted: bool = False
    output_redacted: bool = False
    output_truncated: bool = False
    provider: str = "hermes-cli"


class HermesSkillInvocationStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"


class HermesSkillObservation(BaseModel):
    """Durable, sanitized audit observation for one consultation attempt."""

    invocation_id: str = Field(default_factory=lambda: str(uuid4()))
    skill: ShortText
    status: HermesSkillInvocationStatus
    category: str | None = None
    output: str | None = Field(default=None, max_length=16000)
    error: str | None = Field(default=None, max_length=1000)
    duration_ms: int | None = Field(default=None, ge=0)
    artifact_id: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
