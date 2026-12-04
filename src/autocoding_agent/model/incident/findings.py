"""异常入口定位、截图线索及诊断发现。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from autocoding_agent.model.common import NonEmptyText


class LocatedPage(BaseModel):
    """The page and related code located by the model."""

    name: NonEmptyText
    route: NonEmptyText | None = None
    source_paths: list[NonEmptyText] = Field(default_factory=list)
    related_paths: list[NonEmptyText] = Field(default_factory=list)
    matched_evidence: list[NonEmptyText] = Field(
        min_length=1,
        max_length=6,
        description=(
            "Independent current evidence that connects the user's page clue to this exact "
            "candidate, such as menu identity plus matching source title or route."
        ),
    )
    unresolved_conflicts: list[NonEmptyText] = Field(
        default_factory=list,
        max_length=4,
        description=(
            "Only unresolved PAGE IDENTITY mismatches between user title, screenshot, menu "
            "mapping and source page. Missing production logs/schema or uncertain causes are "
            "diagnostic gaps, not page conflicts; put them in diagnosis/findings/question. "
            "A completed decision cannot retain any page identity conflict."
        ),
    )
    explanation: NonEmptyText


class ScreenshotClue(BaseModel):
    """单张图在本次调查的作用。可见线索和待核对的代码位置分别记录。"""

    number: int = Field(ge=1, le=5)
    role: Literal["primary", "related", "unclear"]
    clue: str = Field(min_length=1, max_length=240, description="可见标题、操作或步骤。")
    source_path: str | None = Field(default=None, max_length=500)


class IncidentFinding(BaseModel):
    summary: NonEmptyText
    evidence: list[NonEmptyText] = Field(default_factory=list)
