"""应用向用户入口返回的异常诊断结果。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from autocoding_agent.model.audit.artifact import ArtifactRecord
from autocoding_agent.model.database.query import QueryObservation
from autocoding_agent.model.incident.decision import IncidentCompletionKind, IncidentStatus
from autocoding_agent.model.incident.findings import IncidentFinding, LocatedPage
from autocoding_agent.model.incident.trace import IncidentTrace
from autocoding_agent.model.investigation.assessment import WorkflowAssessment
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.knowledge.hermes import HermesSkillObservation
from autocoding_agent.model.runtime.turn import AgentUsage
from autocoding_agent.model.task.event import AgentEvent
from autocoding_agent.model.task.state import TaskState


class IncidentOutcome(BaseModel):
    trace: IncidentTrace | None = None
    trace_budget_exhausted: bool = False
    can_finish_trace: bool = False
    entry: InvestigationEntry | None = None
    session_id: str
    workspace: str
    status: IncidentStatus
    assessment: WorkflowAssessment | None = Field(
        default=None, description="核对证据出处后的阶段评估；诊断结束不表示修复已执行。"
    )
    completion_kind: IncidentCompletionKind = IncidentCompletionKind.DIAGNOSIS
    task_state: TaskState = TaskState.CREATED
    cycle_number: int = Field(default=1, ge=1)
    message: str
    question: str | None = None
    page: LocatedPage | None = None
    diagnosis: str | None = None
    findings: list[IncidentFinding] = Field(default_factory=list)
    recommended_actions: list[str] = Field(default_factory=list)
    confidence: float | None = None
    automation_candidate: bool = False
    query_observations: list[QueryObservation] = Field(default_factory=list)
    query_evidence: list[dict[str, object]] = Field(
        default_factory=list, description="本周期成功业务查询及脱敏样本，cited 标明结论引用。",
    )
    hermes_skill_observations: list[HermesSkillObservation] = Field(default_factory=list)
    capability_document: str | None = None
    usage: AgentUsage = Field(default_factory=AgentUsage)
    events: list[AgentEvent] = Field(default_factory=list)
    artifacts: list[ArtifactRecord] = Field(default_factory=list)
