"""任务进度、阶段名称和对用户显示的有界说明。"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from autocoding_agent.model.common import utc_now


class ProgressWorkflow(StrEnum):
    DEVELOPMENT = "development"
    INCIDENT = "incident"


class ProgressPhase(StrEnum):
    QUEUED = "queued"
    PREPARING_CONTEXT = "preparing_context"
    RETRIEVING_KNOWLEDGE = "retrieving_knowledge"
    CONSULTING_ENGINEERING_EXPERIENCE = "consulting_engineering_experience"
    ANALYZING_REQUEST = "analyzing_request"
    ANALYZING_IMAGE = "analyzing_image"
    LOCATING_PAGE = "locating_page"
    VERIFYING_PAGE = "verifying_page"
    INSPECTING_CODE = "inspecting_code"
    QUERYING_DATABASE = "querying_database"
    DIAGNOSING_CAUSE = "diagnosing_cause"
    PLANNING_CHANGE = "planning_change"
    MODIFYING_CODE = "modifying_code"
    VERIFYING_CHANGE = "verifying_change"
    SAVING_CAPABILITY = "saving_capability"
    RECOVERING = "recovering"
    WAITING_INPUT = "waiting_input"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"


PROGRESS_LABELS: dict[ProgressPhase, str] = {
    ProgressPhase.QUEUED: "任务排队中",
    ProgressPhase.PREPARING_CONTEXT: "正在准备任务上下文",
    ProgressPhase.RETRIEVING_KNOWLEDGE: "正在检索项目知识",
    ProgressPhase.CONSULTING_ENGINEERING_EXPERIENCE: "正在咨询工程经验",
    ProgressPhase.ANALYZING_REQUEST: "正在分析任务需求",
    ProgressPhase.ANALYZING_IMAGE: "正在分析异常截图",
    ProgressPhase.LOCATING_PAGE: "正在定位异常页面",
    ProgressPhase.VERIFYING_PAGE: "正在核对页面线索",
    ProgressPhase.INSPECTING_CODE: "正在阅读相关代码",
    ProgressPhase.QUERYING_DATABASE: "正在查询业务数据",
    ProgressPhase.DIAGNOSING_CAUSE: "正在分析异常原因",
    ProgressPhase.PLANNING_CHANGE: "正在制定修改方案",
    ProgressPhase.MODIFYING_CODE: "正在修改代码",
    ProgressPhase.VERIFYING_CHANGE: "正在验证修改结果",
    ProgressPhase.SAVING_CAPABILITY: "正在沉淀本轮能力",
    ProgressPhase.RECOVERING: "正在恢复任务上下文",
    ProgressPhase.WAITING_INPUT: "等待补充关键信息",
    ProgressPhase.WAITING_APPROVAL: "等待确认修改方案",
    ProgressPhase.COMPLETED: "本轮任务已完成",
    ProgressPhase.FAILED: "本轮处理未完成",
}


class ProgressEvent(BaseModel):
    """A curated status update; never a model chain-of-thought transcript."""

    task_id: str | None = None
    workflow: ProgressWorkflow
    phase: ProgressPhase
    label: str
    detail: str | None = None
    assessment_summary: str | None = Field(
        default=None, description="关键阶段的公开推进依据和证据缺口，不含思维链。"
    )
    trace_cycle: int | None = Field(
        default=None, ge=1, description="已保存且可结束上游追查的异常调查轮次。"
    )
    trace_invalidated: bool = Field(default=False, description="当前异常调查的直接原因已撤销。")
    active: bool = True
    created_at: datetime = Field(default_factory=utc_now)

    @classmethod
    def for_phase(
        cls,
        workflow: ProgressWorkflow,
        phase: ProgressPhase,
        *,
        task_id: str | None = None,
        detail: str | None = None,
        active: bool = True,
        assessment_summary: str | None = None,
        trace_cycle: int | None = None,
        trace_invalidated: bool = False,
    ) -> ProgressEvent:
        return cls(
            task_id=task_id,
            workflow=workflow,
            phase=phase,
            label=PROGRESS_LABELS[phase],
            detail=progress_detail(detail),
            active=active,
            assessment_summary=assessment_summary,
            trace_cycle=trace_cycle,
            trace_invalidated=trace_invalidated,
        )


def progress_detail(value: str | None) -> str | None:
    compact = " ".join((value or "").split())[:120]
    return compact or None
