"""本轮诊断与完成后续问的结构化决策。"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from autocoding_agent.model.common import DecisionMessageText, NonEmptyText
from autocoding_agent.model.database.query import DataQuery
from autocoding_agent.model.database.repair import DataRepairPlan
from autocoding_agent.model.incident.findings import IncidentFinding, LocatedPage, ScreenshotClue
from autocoding_agent.model.incident.trace import IncidentTrace
from autocoding_agent.model.investigation.assessment import CallSummary, WorkflowAssessment
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.investigation.image import ImageReview
from autocoding_agent.model.knowledge.hermes import HermesSkillRequest


class IncidentStatus(StrEnum):
    NEEDS_INPUT = "needs_input"
    QUERY_REQUIRED = "query_required"
    HERMES_SKILL_REQUIRED = "hermes_skill_required"
    COMPLETED = "completed"
    FAILED = "failed"


class IncidentQueryStage(StrEnum):
    """Model-selected database purpose used only for deterministic host budgets."""

    PAGE_LOOKUP = "page_lookup"
    BUSINESS_DATA = "business_data"


class IncidentCompletionKind(StrEnum):
    """本轮完成的调查深度，由模型根据用户真实目标选择。"""

    PAGE_LOCATION = "page_location"
    DIAGNOSIS = "diagnosis"


class IncidentContinuationStatus(StrEnum):
    """Model-owned routing for a message sent after a completed incident cycle."""

    ANSWER = "answer"
    INVESTIGATE = "investigate"


class IncidentContinuationDecision(BaseModel):
    """Compact follow-up answer or escalation without replaying the full workflow prompt."""

    status: IncidentContinuationStatus
    call_summary: CallSummary | None = None
    assessment: WorkflowAssessment | None = Field(
        default=None, description="依据已有证据回答或升级调查的阶段评估，不得提升历史结论等级。"
    )
    reuse_verified_page: bool = Field(
        default=False,
        description=(
            "True only when the latest message still concerns the previously verified page. "
            "False for a different, denied, or uncertain page; then request investigation."
        ),
    )
    completion_kind: IncidentCompletionKind = IncidentCompletionKind.DIAGNOSIS
    message: DecisionMessageText
    diagnosis: NonEmptyText | None = None
    recommended_actions: list[NonEmptyText] = Field(default_factory=list)
    confidence: float | None = Field(default=None, ge=0, le=1)

    @model_validator(mode="after")
    def validate_answer(self) -> IncidentContinuationDecision:
        if (
            self.status == IncidentContinuationStatus.ANSWER
            and self.completion_kind == IncidentCompletionKind.DIAGNOSIS
            and self.diagnosis is None
        ):
            raise ValueError("diagnosis is required for a completed continuation answer")
        return self


class IncidentDecision(BaseModel):
    write_claim: Literal["function", "execution"] | None = Field(
        default=None, description="任何对用户可见的摘要、提问或结论若把本案已有记录归因于写入功能，"
        "填 function；指认某次变更或询问该次操作动机，填 execution。描述当前行值、"
        "源码如何写入/读取以及键不匹配时留空，在 trace 中列出相应语句和查询。"
    )
    trace: IncidentTrace | None = Field(default=None, description=(
        "原因调查专用。已查明直接原因时填写；根因还未知时保留 next_step，root_cause 为空。"
        "若上游根因与直接原因属于不同环节，root_evidence 应覆盖数据生产方或上游分支。"
        "只定位页面时留空。"
    ))
    data_repair: DataRepairPlan | None = Field(
        default=None, description="可选SQL修复草案，只供审阅，不能在诊断中执行。",
    )
    """One model decision in the incident investigation state machine."""

    entry: InvestigationEntry | None = Field(
        default=None, description="当前调查入口；旧任务兼容为空。"
    )
    status: IncidentStatus
    call_summary: CallSummary | None = None
    image_review: ImageReview | None = Field(
        default=None, description="仅限只读调查的 needs_input，按附件编号请求一次局部复核。",
    )
    assessment: WorkflowAssessment | None = Field(
        default=None, description="阶段推进依据、证据出处与本轮交付等级；None 兼容历史会话。"
    )
    reuse_verified_page: bool = Field(
        default=False,
        description=(
            "Explicitly confirm the previously verified page is still relevant to the latest "
            "user message. Only then may the host restore an omitted page. False for a denied, "
            "different, or uncertain page. A new verified page must be supplied in page. "
            "Tool reads alone do not bind it: the first business-data decision must include page."
        ),
    )
    completion_kind: IncidentCompletionKind = Field(
        default=IncidentCompletionKind.DIAGNOSIS,
        description=(
            "Use page_location when the user only asks to locate or verify a page and its code. "
            "Use diagnosis when the user asks why an incident happened or how to solve it."
        ),
    )
    message: DecisionMessageText = Field(
        description=(
            "Concise user-facing summary. For completed diagnosis decisions, state the final "
            "conclusion in one sentence and put the causal explanation in diagnosis. For "
            "page_location, summarize only the verified page and source location. Do not repeat "
            "structured details already shown separately; keep essential risks and limits."
        )
    )
    question: NonEmptyText | None = None
    clarification_kind: Literal[
        "database_fact", "source_fact", "environment", "business_choice", "other"
    ] | None = Field(
        default=None, description="追问原因。可从绑定库核实的表数据或结构用 database_fact，"
        "缺少目标环境用 environment，业务意图或规则选择用 business_choice。",
    )
    page: LocatedPage | None = Field(
        default=None,
        description=(
            "Page display and legacy compatibility. For non-page investigations use entry; "
            "never invent a page or source path for an API, background job or data object."
        ),
    )
    query_stage: IncidentQueryStage | None = Field(
        default=None,
        description=(
            "Required when status is query_required. Use page_lookup while resolving the "
            "page/menu mapping; use business_data for evidence about the identified entry/object."
        ),
    )
    queries: list[DataQuery] = Field(default_factory=list, max_length=5)
    options: list[NonEmptyText] = Field(
        default_factory=list, max_length=3,
        description=(
            "仅在 needs_input 时使用：2-3 个可直接采纳的互斥答复，供用户点选；"
            "界面另提供自由输入框，不要把「其他」写进列表。"
        ),
    )
    diagnosis: NonEmptyText | None = Field(
        default=None,
        description=(
            "Brief causal explanation in 1-3 sentences; do not repeat message, tool logs, SQL, "
            "or the full investigation process. Include the evidence-backed causal chain and an "
            "explicit certainty level when the root cause is not fully proven."
        ),
    )
    screenshot_clues: list[ScreenshotClue] = Field(default_factory=list, max_length=5)
    impact: str | None = Field(default=None, max_length=360, description="建议的影响范围。")
    findings: list[IncidentFinding] = Field(default_factory=list)
    recommended_actions: list[NonEmptyText] = Field(
        default_factory=list,
        description=(
            "A concise actionable solution list, normally 1-3 items; avoid generic advice and "
            "repeated evidence. Concrete solutions or safe verification steps are required for a "
            "completed diagnosis; page_location may leave this empty."
        ),
    )
    confidence: float | None = Field(default=None, ge=0, le=1)
    automation_candidate: bool = False
    hermes_skill: HermesSkillRequest | None = None

    @model_validator(mode="after")
    def validate_status_payload(self) -> IncidentDecision:
        if (any(query.query_kind == "menu_catalog" for query in self.queries)
                and len(self.queries) != 1):
            raise ValueError("每轮目录请求必须单独执行，不能批量混入其它查询")
        if self.status == IncidentStatus.NEEDS_INPUT and self.question is None:
            raise ValueError("question is required when status is needs_input")
        if self.status != IncidentStatus.NEEDS_INPUT and self.options:
            raise ValueError("options are only valid when status is needs_input")
        if self.status == IncidentStatus.QUERY_REQUIRED:
            if not self.queries:
                raise ValueError("queries are required when status is query_required")
            if self.query_stage is None:
                raise ValueError("query_stage is required when status is query_required")
        elif self.queries:
            raise ValueError("queries are only valid when status is query_required")
        elif self.query_stage is not None:
            raise ValueError("query_stage is only valid when status is query_required")
        if self.status == IncidentStatus.HERMES_SKILL_REQUIRED and self.hermes_skill is None:
            raise ValueError(
                "hermes_skill is required when status is hermes_skill_required"
            )
        if self.status != IncidentStatus.HERMES_SKILL_REQUIRED and self.hermes_skill is not None:
            raise ValueError(
                "hermes_skill is only valid when status is hermes_skill_required"
            )
        if (
            self.status == IncidentStatus.COMPLETED
            and self.completion_kind == IncidentCompletionKind.DIAGNOSIS
            and self.diagnosis is None
        ):
            raise ValueError("diagnosis is required when incident investigation is completed")
        return self
