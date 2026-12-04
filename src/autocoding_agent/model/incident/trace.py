"""异常直接原因和上游根因的公开证据记录；宿主只接受可核对的引用。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from autocoding_agent.model.investigation.assessment import WorkflowEvidence


class DirectAction(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    target: str = Field(
        min_length=1, max_length=240, description="直接原因已引用的文件或查询名称。"
    )
    action: str = Field(min_length=1, max_length=350, description="只处理该处已核实条件的方案。")
    expected: str = Field(min_length=1, max_length=240, description="可以通过复核的直接改善。")


class GapResolution(BaseModel):
    """由先前待查上游改判时，留下可复核的缺口、结论和证据定位。"""

    model_config = ConfigDict(str_strip_whitespace=True)
    gap: str = Field(min_length=1, max_length=400, description="原样引用上一轮未解决的 next_step。")
    reason: str = Field(min_length=1, max_length=400, description="证据如何回答原问题。")
    reference: str = Field(min_length=1, max_length=400, description="源码路径:行号或查询名。")
    column: str = Field(default="", max_length=128, description="数据入口用到的实际结果字段。")


class ClosingQueryReview(BaseModel):
    """结束调查时只解读新增查询。直接原因、处置范围及是否结案由宿主保留。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    relation: Literal["consistent", "inconclusive", "contradicts_direct_cause"] = Field(
        description="与已核验直接原因相符、仍不足以区分，或有数据直接反驳该原因。")
    finding: str = Field(min_length=1, max_length=400, description="样本能支持的具体观察和限制。")
    query_numbers: list[int] = Field(
        min_length=1, max_length=4, description="所引用的输入查询编号。")
    remaining: str = Field(
        min_length=1, max_length=240, description="当前尚未确定的因果或影响范围。")


class WriteLink(BaseModel):
    """历史写入归因只声明字段。实际业务键与流水值由宿主在已脱敏的样本中比较。"""

    model_config = ConfigDict(str_strip_whitespace=True)
    state_query: str = Field(min_length=1, description="目标行状态查询名。")
    state_key: str = Field(min_length=1, description="目标行的业务标识字段。")
    state_effect: str = Field(min_length=1, description="目标行体现写入效果或特征的原字段。")
    operation_query: str = Field(min_length=1, description="独立写入操作记录的查询名。")
    operation_key: str = Field(min_length=1, description="操作记录中对应的业务标识字段。")
    operation_fact: str = Field(min_length=1, description="操作侧佐证同一写入功能的原字段。")
    operation_effect: str | None = Field(default=None, min_length=1, description=(
        "操作日志明确记录写后值时填其原字段，与 state_effect 比对；日志没有写后值时留空。"
    ))
    state_time: str | None = Field(default=None, description="目标行实际生成或测试时间字段。")
    operation_time: str | None = Field(default=None, description="日志实际执行写入的时间字段。")
    state_row_id: str | None = Field(default=None, description="目标表的行标识，区别于共用业务键。")
    operation_row_id: str | None = Field(default=None, description="操作记录指向目标行的标识字段。")
    batch_write_ref: str | None = Field(default=None, description=(
        "整批修改多行时引用已读源码的路径:行号，指向实际按该业务键 UPDATE 的语句。"
    ))
    state_event: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, description="要断言具体某次执行时，目标行指向那次变更的流水 ID 字段。")
    operation_event: Annotated[str, Field(min_length=1)] | None = Field(
        default=None, description="与目标行相对应的唯一变更流水 ID 字段。")


class IncidentTrace(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    cause_status: Literal["local_confirmed", "needs_upstream", "upstream_confirmed"] | None = Field(
        default=None, description="本次触发条件已解释完整、需查影响结论的来源，或来源已核实。"
    )
    direct_basis: Literal["reported_symptom", "database_state", "historical_write"] = Field(
        default="reported_symptom",
        description=(
            "解释用户已报告现象与源码分支可用 reported_symptom；"
            "断言当前库中数据状态用 database_state；调查已有记录由谁写入用 historical_write。"
        ),
    )
    write_link: WriteLink | None = Field(default=None, description=(
        "历史写入归因完成时关联两侧证据。仅确认写入功能时不填流水字段。"
    ))
    direct_actions: list[DirectAction] = Field(
        default_factory=list, max_length=3, description="可独立于上游假设审阅的局部处置。"
    )
    direct_cause: str = Field(
        min_length=1, max_length=600, description="本次实际触发的条件与后果；不要仅复述现象。"
    )
    evidence: list[WorkflowEvidence] = Field(
        min_length=1, max_length=6, description="直接原因的代码和必要的业务查询引用。"
    )
    next_step: str = Field(
        max_length=400, description="仍可改变结论的具体待查事实，原因已明时留空。"
    )
    gap_resolution: GapResolution | None = Field(
        default=None, description="已需上游调查而改判本地、或复用旧证据消解上游缺口时填写。"
    )
    field_question: str | None = Field(
        default=None, min_length=1, max_length=320,
        description="已用完当前可得材料后，只有用户能补充的一个上游操作或现场现象问题。"
    )
    root_cause: str | None = Field(
        default=None,
        min_length=1,
        max_length=600,
        description="已解释本次异常的原因。本地原因可沿用 direct_cause。",
    )
    root_evidence: list[WorkflowEvidence] = Field(
        default_factory=list, max_length=6, description="本地原因可沿用直接证据；上游需独立依据。"
    )
