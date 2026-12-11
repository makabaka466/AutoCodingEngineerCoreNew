"""待审阅的变更清单及授权范围。"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator

from autocoding_agent.model.common import NonEmptyText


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
    area: NonEmptyText
    current: NonEmptyText = Field(description="当前行为，短段落或列表，一项只描述一个改动点。")
    proposed: NonEmptyText = Field(
        description="修改后行为，分行列要点；代码用围栏块，避免挤成大段。",
    )


class ChangeProposal(BaseModel):
    """The plan a user reviews before granting repository edit permission."""

    summary: NonEmptyText
    changes: list[ProposedChange] = Field(min_length=1)
    expected_result: NonEmptyText
    impact: list[NonEmptyText] = Field(default_factory=list)
    validation: list[NonEmptyText] = Field(default_factory=list)
    preview_markdown: NonEmptyText | None = None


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
