"""开发模型调用结果及可恢复的运行身份。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from autocoding_agent.model.development.decision import AgentDecision
from autocoding_agent.model.runtime.turn import AgentUsage


class RuntimeResult(BaseModel):
    decision: AgentDecision
    runtime_session_id: str
    usage: AgentUsage = Field(default_factory=AgentUsage)
