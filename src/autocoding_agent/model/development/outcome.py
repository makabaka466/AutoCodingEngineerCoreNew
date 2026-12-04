"""应用向用户入口返回的开发结果。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from autocoding_agent.model.approval.proposal import ApprovalRequest
from autocoding_agent.model.database.query import QueryObservation
from autocoding_agent.model.development.decision import AgentStatus, Evidence
from autocoding_agent.model.investigation.assessment import WorkflowAssessment
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.knowledge.hermes import HermesSkillObservation
from autocoding_agent.model.runtime.turn import AgentUsage
from autocoding_agent.model.task.event import AgentEvent
from autocoding_agent.model.task.state import TaskState


class AgentOutcome(BaseModel):
    version: int = Field(
        default=0, ge=0, description="本结果对应的任务版本，供审批防止旧方案误批。",
    )
    entry: InvestigationEntry | None = None
    session_id: str
    workspace: str
    status: AgentStatus
    assessment: WorkflowAssessment | None = Field(
        default=None, description="宿主核对证据引用后的阶段评估与本轮交付等级。"
    )
    task_state: TaskState = TaskState.CREATED
    cycle_number: int = Field(default=1, ge=1)
    message: str
    evidence: list[Evidence] = Field(default_factory=list)
    next_actions: list[str] = Field(default_factory=list)
    approval: ApprovalRequest | None = None
    changed_files: list[str] = Field(default_factory=list)
    test_summary: str | None = None
    capability_document: str | None = None
    query_observations: list[QueryObservation] = Field(default_factory=list)
    hermes_skill_observations: list[HermesSkillObservation] = Field(default_factory=list)
    usage: AgentUsage = Field(default_factory=AgentUsage)
    events: list[AgentEvent] = Field(default_factory=list)
