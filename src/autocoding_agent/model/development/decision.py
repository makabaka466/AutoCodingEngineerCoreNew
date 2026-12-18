"""开发调查、实施或验证回合的结构化输出。"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from autocoding_agent.model.approval.proposal import ApprovalRequest
from autocoding_agent.model.audit.decision import RiskLevel
from autocoding_agent.model.common import DecisionMessageText, NonEmptyText
from autocoding_agent.model.database.query import DataQuery
from autocoding_agent.model.database.repair import DataRepairPlan
from autocoding_agent.model.investigation.assessment import CallSummary, WorkflowAssessment
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.investigation.image import ImageReview
from autocoding_agent.model.knowledge.hermes import HermesSkillRequest


class AgentStatus(StrEnum):
    NEEDS_INPUT = "needs_input"
    QUERY_REQUIRED = "query_required"
    HERMES_SKILL_REQUIRED = "hermes_skill_required"
    APPROVAL_REQUIRED = "approval_required"
    COMPLETED = "completed"
    FAILED = "failed"


class RequirementReview(BaseModel):
    """模型对单个审批需求项的落实结论及本轮读取证据。"""

    change_id: str = Field(min_length=1, description="审批方案中的稳定需求编号，如 R1。")
    status: Literal[
        "pending", "partial", "satisfied", "already_satisfied", "uncertain",
    ] = Field(description="该需求项当前落实状态；文件变化不等于需求已落实。")
    evidence_paths: list[NonEmptyText] = Field(
        default_factory=list, max_length=5,
        description="本轮实际 Read 过、用于支持该结论的文件相对路径；空列表不能声称已落实。",
    )
    remaining: NonEmptyText | None = Field(
        default=None, description="partial/uncertain 时尚未完成的具体内容。",
    )


class ImplementationReview(BaseModel):
    """实施或只读核对后逐需求项返回的落实状态清单。"""

    requirements: list[RequirementReview] = Field(default_factory=list, max_length=30)


class Evidence(BaseModel):
    """A concise, traceable fact supporting the model's conclusion."""

    path: str | None = None
    summary: str


class CapabilityDraft(BaseModel):
    """Reusable knowledge distilled by the model in the task's final turn."""

    title: str
    summary: str
    triggers: list[str] = Field(default_factory=list)
    method: list[str] = Field(default_factory=list)
    validation: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)


class AgentDecision(BaseModel):
    """The only machine-readable decision accepted from the model runtime."""

    data_repair: DataRepairPlan | None = Field(
        default=None, description="可选数据修复审阅模板；不是DataQuery，不授予写入权限。",
    )

    entry: InvestigationEntry | None = Field(
        default=None, description="当前调查入口；旧任务兼容为空。"
    )
    status: AgentStatus
    call_summary: CallSummary | None = None
    image_review: ImageReview | None = Field(
        default=None, description="仅限只读调查的 needs_input，按附件编号请求一次局部复核。",
    )
    assessment: WorkflowAssessment | None = Field(
        default=None, description="阶段推进依据、证据出处与本轮结果等级；None 兼容历史会话。"
    )
    message: DecisionMessageText = Field(
        description=(
            "面向用户的简洁结论或下一步，建议 2-4 条要点；不要重复 proposal、assessment "
            "或证据中已展示的细节，完整信息保留在结构化字段里。"
        ),
    )
    options: list[NonEmptyText] = Field(
        default_factory=list, max_length=3,
        description=(
            "仅在 needs_input 时使用：2-3 个可直接采纳的互斥答复，供用户点选；"
            "界面另提供自由输入框，不要把「其他」写进列表。"
        ),
    )
    reason: str | None = None
    alternatives: list[str] = Field(default_factory=list)
    confidence: float | None = Field(default=None, ge=0, le=1)
    risk_level: RiskLevel | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    next_actions: list[str] = Field(default_factory=list)
    approval: ApprovalRequest | None = None
    changed_files: list[str] = Field(default_factory=list)
    implementation_review: ImplementationReview | None = Field(
        default=None,
        description="实施/核对后每个审批需求的落实状态和读取证据；完成前必须逐项说明。",
    )
    test_summary: str | None = None
    capability: CapabilityDraft | None = None
    queries: list[DataQuery] = Field(default_factory=list, max_length=5)
    hermes_skill: HermesSkillRequest | None = None

    @model_validator(mode="after")
    def validate_status_payload(self) -> AgentDecision:
        if (any(query.query_kind == "menu_catalog" for query in self.queries)
                and len(self.queries) != 1):
            raise ValueError("每轮目录请求必须单独执行，不能批量混入其它查询")
        if self.status == AgentStatus.APPROVAL_REQUIRED and self.approval is None:
            raise ValueError("approval is required when status is approval_required")
        if self.status != AgentStatus.APPROVAL_REQUIRED and self.approval is not None:
            raise ValueError("approval is only valid when status is approval_required")
        if self.status != AgentStatus.NEEDS_INPUT and self.options:
            raise ValueError("options are only valid when status is needs_input")
        if self.status == AgentStatus.QUERY_REQUIRED and not self.queries:
            raise ValueError("queries are required when status is query_required")
        if self.status != AgentStatus.QUERY_REQUIRED and self.queries:
            raise ValueError("queries are only valid when status is query_required")
        if self.status == AgentStatus.HERMES_SKILL_REQUIRED and self.hermes_skill is None:
            raise ValueError(
                "hermes_skill is required when status is hermes_skill_required"
            )
        if self.status != AgentStatus.HERMES_SKILL_REQUIRED and self.hermes_skill is not None:
            raise ValueError(
                "hermes_skill is only valid when status is hermes_skill_required"
            )
        return self
