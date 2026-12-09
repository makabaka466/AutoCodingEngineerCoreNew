"""图片证据的可持久化摘要；原始图片仍由受控附件路径提供。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from autocoding_agent.model.common import NonEmptyText
from autocoding_agent.model.investigation.assessment import TaskObservation


class ImageEvidence(BaseModel):
    """一张图片的宿主摘要、完整性指纹和尚未解决的视觉细节。"""

    attachment_id: NonEmptyText
    path: NonEmptyText
    name: NonEmptyText
    sha256: str = Field(default="", max_length=64)
    cycle_number: int = Field(default=1, ge=1)
    observations: list[TaskObservation] = Field(
        default_factory=list, max_length=6,
        description="模型对这张图片的公开观察；source 应为 image。",
    )
    unresolved: list[str] = Field(
        default_factory=list, max_length=6,
        description="仍无法从图片确认、可能需要重新读取原图的细节。",
    )
