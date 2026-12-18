"""宿主审批与执行核对快照；不进入模型返回协议。"""

from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


class FileFingerprint(BaseModel):
    """一份有界文件观测；missing 明确表示审批时计划新增文件。"""

    model_config = ConfigDict(frozen=True)

    path: str = Field(description="项目内规范化的相对文件路径。")
    project_id: str | None = Field(default=None, description="文件所属项目；旧任务可为空。")
    state: Literal["present", "missing", "unverified"] = Field(
        description="可读取文件、不存在文件或无法核实的文件。")
    sha256: str | None = Field(default=None, description="普通文件当前内容的宿主指纹。")


class ApprovedChange(BaseModel):
    """一项获批的多项目文件改动；项目与相对路径共同构成唯一写入范围。"""

    model_config = ConfigDict(frozen=True)

    project_id: str | None = None
    path: str = Field(description="项目内规范化的相对文件路径。")
    change_id: str = Field(default="", description="审批项内的稳定需求编号，如 R1。")
    area: str = Field(default="", description="改动所属功能或页面的简短标题。")
    current: str = Field(default="", description="修改前行为摘要。")
    proposed: str = Field(default="", description="修改后行为摘要。")


class ApprovalSnapshot(BaseModel):
    """不可变审批副本，防止后续方案对象原地修改后沿用授权。"""

    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: str(uuid4()), description="独立审批快照编号。")
    approval_json: str = Field(description="规范 JSON 编码的完整用户待审方案与动作。")
    approval_sha256: str = Field(description="完整审批内容指纹。")
    context_sha256: str = Field(description="任务、周期、用户输入及当前调查上下文指纹。")
    cycle_number: int = Field(description="生成方案所属的任务周期。")
    planned_paths: tuple[str, ...] = Field(description="方案明确列出的可写文件范围。")
    planned_changes: tuple[ApprovedChange, ...] = Field(
        default=(), description="按项目区分的获批写入范围；旧快照为空。",
    )
    planned_projects: tuple[str, ...] = Field(
        default=(), description="本方案涉及的实际写入项目。",
    )
    files: tuple[FileFingerprint, ...] = Field(description="计划文件与当前读取依据的指纹。")
    issues: tuple[str, ...] = Field(default=(), description="需重新分析后才能批准的问题。")


class FileVerification(BaseModel):
    """单个计划文件在执行或只读恢复中的可核对状态及证据。"""

    model_config = ConfigDict(frozen=True)

    project_id: str | None = None
    path: str
    status: Literal[
        "unchanged", "written", "unknown", "external_change", "out_of_scope",
    ] = "unknown"
    observed_sha256: str | None = None
    write_sha256: str | None = None
    evidence_event_ids: tuple[str, ...] = ()
    reason: str = ""


RequirementStatus = Literal[
    "pending", "partial", "satisfied", "already_satisfied", "uncertain",
]


class RequirementOutcome(BaseModel):
    """审批项的需求落实状态；由模型声明，宿主核对读取证据和文件状态后确认。"""

    model_config = ConfigDict(frozen=True)

    change_id: str
    project_id: str | None = None
    path: str
    status: RequirementStatus = "uncertain"
    evidence_paths: tuple[str, ...] = ()
    evidence_event_ids: tuple[str, ...] = ()
    remaining: str = ""
    reason: str = ""


class ImplementationReport(BaseModel):
    """文件级核对结果，不将模型自报改动当作完成或功能正确的证据。"""

    model_config = ConfigDict(frozen=True)

    snapshot_id: str = Field(description="本次执行获批的方案快照编号。")
    command_id: str = Field(description="本次实施命令编号，用于隔离其他轮次工具事件。")
    changed_paths: tuple[str, ...] = Field(default=(), description="计划内已观测到内容变化的文件。")
    unchanged_paths: tuple[str, ...] = Field(
        default=(), description="计划内当前未发生内容变化的文件。")
    out_of_scope_paths: tuple[str, ...] = Field(
        default=(), description="范围外写尝试或依据文件变化。")
    unverified_paths: tuple[str, ...] = Field(
        default=(), description="无法核对或写结果不确定的文件。")
    unattributed_paths: tuple[str, ...] = Field(
        default=(), description="计划文件发生变化但没有可归属的宿主写入证据。",
    )
    blocked_write_paths: tuple[str, ...] = Field(
        default=(), description="本轮尝试写入但被可写范围拒绝、内容未发生变化的文件。",
    )
    reported_only_paths: tuple[str, ...] = Field(
        default=(), description="仅模型报告改动但未获宿主证明的文件。")
    interrupted: bool = Field(default=False, description="实施是否被中断，不能视为整体成功。")
    write_fingerprints: dict[str, str] = Field(
        default_factory=dict,
        description="计划内已完成写入且当前内容仍匹配的写后指纹，键为项目标签路径。",
    )
    verification: tuple[FileVerification, ...] = Field(
        default=(), description="逐计划文件的核对状态与证据摘要。",
    )
    requirements: tuple[RequirementOutcome, ...] = Field(
        default=(), description="逐审批需求项的落实状态与核对证据。",
    )
    project_changed_paths: dict[str, tuple[str, ...]] = Field(
        default_factory=dict, description="按项目汇总的已观察变化；用于多项目部分完成。",
    )
    partial: bool = Field(
        default=False, description="多项目任务只完成部分项目，不能视为整体成功。",
    )
    limitations: tuple[str, ...] = Field(default=(), description="观测范围、归属及功能验证限制。")
