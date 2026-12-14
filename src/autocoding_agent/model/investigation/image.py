"""图片证据的可持久化摘要；原始图片仍由受控附件路径提供。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from autocoding_agent.model.common import NonEmptyText
from autocoding_agent.model.investigation.assessment import AnalysisText, TaskObservation


class ImageReview(BaseModel):
    """只有可定位到附件的具体视觉疑点才允许触发定向复核。"""

    attachment_id: NonEmptyText = Field(description="已有图证的附件编号。")
    focus: str = Field(min_length=1, max_length=180, description="需复核的图中位置与字段。")


class ImageReading(BaseModel):
    """识图模型的单张图片结果。图号和附件编号须同时与宿主记录相符。"""

    number: int = Field(ge=1, le=5, description="原消息中的图号。")
    attachment_id: NonEmptyText = Field(description="宿主指定的附件编号。")
    observations: list[AnalysisText] = Field(
        max_length=6, description="带位置的可见原文和事实，长报错可拆成多项。",
    )
    unresolved: list[AnalysisText] = Field(
        max_length=6, description="未读清的位置、字符及歧义，全部看清时为空列表。",
    )


class ImageReadings(BaseModel):
    images: list[ImageReading] = Field(max_length=5, description="逐张独立的识图结果。")


class ImageEvidence(BaseModel):
    """一张图片的宿主摘要、完整性指纹和尚未解决的视觉细节。"""

    attachment_id: NonEmptyText
    path: NonEmptyText
    name: NonEmptyText
    sha256: str = Field(default="", max_length=64)
    cycle_number: int = Field(default=1, ge=1)
    number: int | None = Field(default=None, description="本条用户消息中的原始图号。")
    model: str = Field(default="", description="独立识图模型名，旧版图证为空。")
    prompt_version: int = Field(default=0, description="识图提取规则版本，变更后不沿用旧缓存。")
    focus: str = Field(default="", description="定向复核目标，初次整图识别时为空。")
    read_event_id: str | None = Field(default=None, description="实际返回图片的工具事件编号。")
    observations: list[TaskObservation] = Field(
        default_factory=list, max_length=6,
        description="模型对这张图片的公开观察；source 应为 image。",
    )
    unresolved: list[str] = Field(
        default_factory=list, max_length=6,
        description="仍无法从图片确认、可能需要重新读取原图的细节。",
    )
