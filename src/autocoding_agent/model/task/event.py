"""跨工作流的任务事件与审计信息。"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from autocoding_agent.model.audit.decision import RiskLevel
from autocoding_agent.model.common import utc_now


class EventType(StrEnum):
    TASK_CREATED = "task_created"
    STATE_TRANSITIONED = "state_transitioned"
    TURN_STARTED = "turn_started"
    RUNTIME_FINISHED = "runtime_finished"
    RUNTIME_STARTED = "runtime_started"
    RUNTIME_ACTIVITY = "runtime_activity"
    TOOL_STARTED = "tool_started"
    TOOL_FINISHED = "tool_finished"
    CODE_MODIFIED = "code_modified"
    IMPLEMENTATION_RECONCILED = "implementation_reconciled"
    TEST_EXECUTED = "test_executed"
    VERIFICATION_FAILED = "verification_failed"
    RUNTIME_COMPLETED = "runtime_completed"
    RUNTIME_FAILED = "runtime_failed"
    RUNTIME_INTERRUPTED = "runtime_interrupted"
    RECOVERY_REQUIRED = "recovery_required"
    AUTO_RECOVERY_STARTED = "auto_recovery_started"
    DECISION_RECORDED = "decision_recorded"
    DECISION_REPAIRED = "decision_repaired"
    POLICY_REPAIR_REQUESTED = "policy_repair_requested"
    ARTIFACT_RECORDED = "artifact_recorded"
    ARTIFACT_FAILED = "artifact_failed"
    INPUT_REQUIRED = "input_required"
    APPROVAL_REQUIRED = "approval_required"
    TASK_COMPLETED = "task_completed"
    TASK_FAILED = "task_failed"
    CAPABILITY_SAVED = "capability_saved"
    CAPABILITY_FAILED = "capability_failed"
    DATABASE_QUERIES_EXECUTED = "database_queries_executed"
    DATABASE_QUERY_FAILED = "database_query_failed"
    KNOWLEDGE_RETRIEVED = "knowledge_retrieved"
    KNOWLEDGE_RETRIEVAL_FAILED = "knowledge_retrieval_failed"
    PROJECT_SCOPE_MOUNTED = "project_scope_mounted"
    PROJECT_SCOPE_UPDATED = "project_scope_updated"
    PROJECT_PROBE = "project_probe"
    PROJECT_ATTRIBUTED = "project_attributed"
    PROJECT_SCOPE_EXPANDED = "project_scope_expanded"
    CROSS_AREA_READ = "cross_area_read"
    HERMES_SKILL_REQUESTED = "hermes_skill_requested"
    HERMES_SKILL_COMPLETED = "hermes_skill_completed"
    HERMES_SKILL_FAILED = "hermes_skill_failed"
    TASK_REOPENED = "task_reopened"


class AgentEvent(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    sequence: int | None = Field(default=None, ge=1)
    schema_version: int = Field(default=1, ge=1)
    type: EventType
    message: str
    reason: str | None = None
    alternatives: list[str] = Field(default_factory=list)
    confidence: float | None = Field(default=None, ge=0, le=1)
    risk_level: RiskLevel | None = None
    actor: str = "host"
    correlation_id: str | None = None
    causation_id: str | None = None
    command_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
