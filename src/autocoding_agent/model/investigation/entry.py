"""模型提交的候选入口及宿主核验结果。"""

from typing import Literal

from pydantic import BaseModel, Field

from autocoding_agent.model.investigation.assessment import WorkflowEvidence


class InvestigationEntry(BaseModel):
    kind: Literal["page", "api", "background", "code", "data", "unknown"] = Field(
        description="调查对象：页面、接口、后台任务、独立源码/函数、数据对象或尚未识别。"
    )
    state: Literal["candidate", "confirmed", "excluded"] = Field(
        default="candidate", description="候选、已确认或已排除；宿主核验后可能降级。"
    )
    label: str = Field(
        min_length=1, max_length=240, description="入口名称或明确的接口/任务/对象标识。"
    )
    source_paths: list[str] = Field(
        default_factory=list, max_length=12, description="工作区相对源码路径；数据调查可为空。"
    )
    source_project_ids: list[str] = Field(
        default_factory=list, max_length=12, description="与 source_paths 对齐的项目 ID。"
    )
    data_source: str | None = Field(default=None, description="数据对象所属的项目绑定数据源 ID。")
    data_object: str | None = Field(
        default=None, description="用户线索对应的数据库对象，可包含 schema。"
    )
    reason: str = Field(
        min_length=1,
        max_length=1600,
        description="用户线索与入口之间的身份对应依据；排除时说明否认或冲突。",
    )
    evidence: list[WorkflowEvidence] = Field(
        default_factory=list, max_length=12, description="身份依据引用的实际读取或查询记录。"
    )
    excluded_event_count: int = Field(
        default=0, ge=0, description="宿主记录排除时事件边界，模型填写的值不予采信。"
    )
    reconsider_excluded: bool = Field(
        default=False, description="仅在新事实澄清原排除原因时显式重新核验；reason 解释新依据。"
    )
    conflicts: list[str] = Field(
        default_factory=list, max_length=6, description="未解决的身份冲突，不含一般因果证据缺口。"
    )
