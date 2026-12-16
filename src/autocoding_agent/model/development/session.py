"""可持久化开发会话；保留历史快照加载规则。"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

from autocoding_agent.model.approval.proposal import ApprovalRequest, ApprovalScope
from autocoding_agent.model.approval.snapshot import ApprovalSnapshot, ImplementationReport
from autocoding_agent.model.audit.artifact import ArtifactRecord
from autocoding_agent.model.audit.decision import DecisionRecord
from autocoding_agent.model.common import utc_now
from autocoding_agent.model.conversation.message import ChatMessage
from autocoding_agent.model.database.datasource import TaskDataSources
from autocoding_agent.model.database.query import QueryObservation
from autocoding_agent.model.development.decision import AgentDecision, AgentStatus
from autocoding_agent.model.investigation.assessment import TaskAnalysis
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.investigation.image import ImageEvidence
from autocoding_agent.model.knowledge.hermes import HermesSkillObservation
from autocoding_agent.model.runtime.activity import RuntimeRunRecord
from autocoding_agent.model.runtime.turn import AgentUsage
from autocoding_agent.model.task.event import AgentEvent
from autocoding_agent.model.task.state import CommandReceipt, TaskState


class AgentSession(BaseModel):
    """Persistent state for one user task and its clarification/approval turns."""

    investigation_entry: InvestigationEntry | None = Field(
        default=None, description="当前入口及宿主核验状态。"
    )
    entry_history: list[InvestigationEntry] = Field(
        default_factory=list, description="已替换或撤销的入口历史。"
    )
    id: str = Field(default_factory=lambda: str(uuid4()))
    workspace: str
    goal: str
    project: str | None = None
    area_id: str | None = None
    candidate_project_ids: list[str] = Field(default_factory=list)
    preferred_project_ids: list[str] = Field(default_factory=list)
    project_roots: dict[str, str] = Field(default_factory=dict)
    authorized_roots: list[str] = Field(default_factory=list)
    touched_project_ids: list[str] = Field(default_factory=list)
    expanded_project_ids: list[str] = Field(default_factory=list)
    approved_write_project_ids: list[str] = Field(default_factory=list)
    query_defaults: dict[str, dict[str, str | None]] = Field(
        default_factory=dict,
        description="按项目冻结的有效默认源；区域默认优先于项目默认。",
    )
    project_labels: dict[str, dict[str, str | None]] = Field(
        default_factory=dict, description="区域中的项目别名与业务角色。",
    )
    source_incident_revision: int | None = Field(
        default=None, description="入口契约交接时的诊断快照版本；变更后禁止继续原审批。")
    source_incident_key: str | None = Field(
        default=None, description="手动进入异常处理时关联的诊断会话 ID 和轮次；历史开发任务为空。"
    )
    source_solution_number: int | None = Field(
        default=None, ge=1, description="交接时用户明确选择的解决方案序号。"
    )
    task_state: TaskState = TaskState.CREATED
    version: int = Field(default=0, ge=0)
    revision: int = Field(default=0, ge=0)
    runtime_session_id: str | None = None
    reasoning_model: str = Field(default="", description="创建任务时选用的主模型。")
    vision_model: str = Field(default="", description="独立识图模型，空值复用原单模型流程。")
    image_evidence: list[ImageEvidence] = Field(
        default_factory=list, description="开发任务识别或由诊断交接的逐图证据。",
    )
    status: AgentStatus | None = None
    pending_approval: ApprovalRequest | None = None
    pending_approval_snapshot: ApprovalSnapshot | None = Field(
        default=None, description="宿主保存的待审批方案与文件依据；旧会话为空时必须重新审阅。",
    )
    approved_execution: ApprovalSnapshot | None = Field(
        default=None, description="当前实施获批的不可变快照；恢复不自动复用其写权限。",
    )
    implementation_report: ImplementationReport | None = Field(
        default=None, description="最近一次实施的宿主文件核对结果，不代表业务功能验证通过。",
    )
    last_decision: AgentDecision | None = None
    last_usage: AgentUsage = Field(default_factory=AgentUsage)
    capability_document: str | None = None
    database_binding: TaskDataSources | None = None
    project_bindings: dict[str, TaskDataSources] = Field(
        default_factory=dict, description="候选项目各自冻结的数据源绑定；跨项目开发按项目选择。"
    )
    database_reference: str | None = None
    query_observations: list[QueryObservation] = Field(default_factory=list)
    hermes_skill_observations: list[HermesSkillObservation] = Field(default_factory=list)
    query_rounds: int = 0
    query_repair_rounds: int = Field(
        default=0, ge=0,
        description="本条命令内只读查询失败后自动纠正的次数；历史会话为空视为 0。",
    )
    db_tool_query_calls: int = Field(
        default=0, ge=0,
        description="本会话通过 ace-db 只读工具执行的成功查询数；用于限制工具查询总量。",
    )
    budget_extensions: dict[str, int] = Field(
        default_factory=dict,
        description="按预算类型持久化的自动延长期次；重启或恢复会话后不重置。",
    )
    replan_rounds: int = 0
    cycle_number: int = Field(default=1, ge=1)
    cycle_objective: str | None = None
    task_analysis: TaskAnalysis | None = Field(
        default=None, description="本周期任务理解与调查计划；随快照保存，不作为审批依据。"
    )
    requirements_confirmed: bool = Field(
        default=False, description="用户是否已回复需求拆分确认；新工作周期重置。",
    )
    awaiting_requirement_confirmation: bool = Field(
        default=False, description="当前是否等待用户确认或修改需求拆分。",
    )
    cycle_query_observation_start: int = Field(default=0, ge=0)
    cycle_hermes_observation_start: int = Field(default=0, ge=0)
    messages: list[ChatMessage] = Field(default_factory=list)
    events: list[AgentEvent] = Field(default_factory=list)
    decision_records: list[DecisionRecord] = Field(default_factory=list)
    artifacts: list[ArtifactRecord] = Field(default_factory=list)
    runs: list[RuntimeRunRecord] = Field(default_factory=list)
    command_receipts: list[CommandReceipt] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="before")
    @classmethod
    def infer_task_state_for_legacy_sessions(cls, data: Any) -> Any:
        """Load pre-state-machine JSON without rewriting the original session file."""

        if not isinstance(data, dict) or "task_state" in data:
            return data
        restored = {**data}
        status = str(restored.get("status") or "")
        approval = restored.get("pending_approval")
        if status == AgentStatus.NEEDS_INPUT.value:
            task_state = TaskState.WAITING_INPUT
        elif status == AgentStatus.QUERY_REQUIRED.value:
            task_state = TaskState.QUERYING_DATA
        elif status == AgentStatus.APPROVAL_REQUIRED.value:
            scope = (
                approval.scope.value
                if isinstance(approval, ApprovalRequest)
                else str((approval or {}).get("scope") or "")
            )
            task_state = (
                TaskState.WAITING_VERIFY_APPROVAL
                if scope == ApprovalScope.VERIFY.value
                else TaskState.WAITING_MODIFY_APPROVAL
            )
        elif status == AgentStatus.COMPLETED.value:
            task_state = TaskState.COMPLETED
        elif status == AgentStatus.FAILED.value:
            task_state = TaskState.FAILED
        else:
            task_state = TaskState.CREATED
        restored["task_state"] = task_state
        restored.setdefault("version", 0)
        restored.setdefault("revision", 0)
        return restored

    @model_validator(mode="after")
    def validate_cycle_observation_offset(self) -> AgentSession:
        if self.cycle_query_observation_start > len(self.query_observations):
            raise ValueError("cycle query observation offset exceeds stored observations")
        if self.cycle_hermes_observation_start > len(self.hermes_skill_observations):
            raise ValueError("cycle Hermes observation offset exceeds stored observations")
        return self
