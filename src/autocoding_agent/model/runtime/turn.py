"""运行模式、模型输入及用量。"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field

from autocoding_agent.model.conversation.message import ChatMessage


class AgentMode(StrEnum):
    INSPECT = "inspect"
    IMPLEMENT = "implement"
    VERIFY = "verify"


class AgentUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float | None = None
    duration_ms: int | None = None
    turns: int | None = None


class RuntimeTurn(BaseModel):
    session_id: str
    model_override: str | None = Field(
        default=None, description="本次子进程选用的模型。留空时沿用旧版单模型设置。",
    )
    vision_only: bool = Field(
        default=False, description="仅识别临时目录中本次授权的图片，不能续接调查会话。",
    )
    model_call_offset: int = Field(
        default=0, ge=0, description="本轮此前识图、推理及复核已消耗的模型调用次数。",
    )
    cost_offset_usd: float = Field(
        default=0, ge=0, allow_inf_nan=False, description="本轮此前已消耗的模型费用（美元）。",
    )
    runtime_session_id: str | None = None
    new_session_id: str | None = Field(
        default=None,
        description="不恢复旧会话时使用的新的 Runtime session ID；为空则沿用 session_id。",
    )
    workspace: str
    user_message: str
    history: list[ChatMessage] = Field(default_factory=list)
    mode: AgentMode
    system_prompt: str
    tools: list[str]
    allowed_tools: list[str]
    permission_mode: str = "dontAsk"
    capability_dir: str | None = None
    additional_dirs: list[str] = Field(default_factory=list, max_length=5)
    workspace_roots: list[str] = Field(
        default_factory=list,
        description="本任务可归属的项目根；workspace 为首个，其余按授权顺序。",
    )
    root_projects: dict[str, str] = Field(
        default_factory=dict, description="规范根目录到项目 ID 的映射，用于证据归属。",
    )
    attachment_paths: list[str] = Field(default_factory=list, max_length=5)
    environment: dict[str, str] = Field(
        default_factory=dict,
        description="本轮 Runtime 子进程的追加环境变量，只由宿主构造。",
    )
