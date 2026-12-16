"""待审阅的变更清单及授权范围。"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator

from autocoding_agent.model.common import (
    NonEmptyText,
    ProposalAreaText,
    ProposalBodyText,
    ProposalItemText,
    ProposalPreviewText,
    ProposalSummaryText,
)


class ApprovalScope(StrEnum):
    MODIFY = "modify"
    VERIFY = "verify"


class ProposedChange(BaseModel):
    """One concrete before/after item in a model-authored change proposal."""

    path: NonEmptyText | None = Field(
        default=None, description="修改审批必须提供确切的工作区相对文件路径，不能是目录或通配符。",
    )
    project_id: str | None = Field(
        default=None, description="区域任务中该改动所属项目 ID；单项目任务可为空。",
    )
    area: ProposalAreaText = Field(
        description="改动所属功能或页面的简短标题；建议约 20-60 字。",
    )
    current: ProposalBodyText = Field(
        description=(
            "当前行为。建议用短段落或 2-6 条要点说明关键现状，引用文件/符号即可；"
            "仅在精确签名或行为判断必须依赖具体代码时附必要短片段，不要粘贴整文件。"
        ),
    )
    proposed: ProposalBodyText = Field(
        description=(
            "修改后行为。建议分行列要点，保留兼容性、边界、数据与风险等关键信息；"
            "仅在必要时附短代码块。不要为了缩短而省略重要信息。"
        ),
    )


class ChangeProposal(BaseModel):
    """The plan a user reviews before granting repository edit permission."""

    summary: ProposalSummaryText = Field(
        description=(
            "1-2 句方案概述，说明目标、范围与关键取舍；"
            "修改项细节放在 changes 中，不必重复。"
        ),
    )
    changes: list[ProposedChange] = Field(min_length=1)
    expected_result: ProposalSummaryText = Field(
        description="可观察的目标效果与验收要点；简洁但完整，保留重要限制和风险。",
    )
    impact: list[ProposalItemText] = Field(
        default_factory=list,
        description="影响与边界，每项一条；保留兼容性、数据、项目范围等关键信息。",
    )
    validation: list[ProposalItemText] = Field(
        default_factory=list,
        description="验证计划，每项一条可执行检查；保留必要的验证范围和预期结果。",
    )
    preview_markdown: ProposalPreviewText | None = Field(
        default=None, description="可选预览；仅在实施前能提供可信预览时填写，否则留空。",
    )


class ApprovalRequest(BaseModel):
    scope: ApprovalScope
    reason: str
    proposed_actions: list[str] = Field(default_factory=list)
    proposal: ChangeProposal | None = Field(
        description=(
            "Required for modify scope: the complete plan shown before repository edits. "
            "Use null for verify scope."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_missing_proposal(cls, data: Any) -> Any:
        """Old saved approvals predate the required proposal key; load them as null."""

        if isinstance(data, dict) and "proposal" not in data:
            data = {**data, "proposal": None}
        return data
