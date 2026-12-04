"""ACE 的公共入口；单独导入领域模型不会初始化执行器和桌面端。"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from autocoding_agent.application import AgentApplication, build_application
    from autocoding_agent.core.models import AgentOutcome, AgentStatus

__all__ = ["AgentApplication", "AgentOutcome", "AgentStatus", "build_application"]


def __getattr__(name: str):
    if name in {"AgentApplication", "build_application"}:
        from autocoding_agent import application

        return getattr(application, name)
    if name in {"AgentOutcome", "AgentStatus"}:
        from autocoding_agent.core import models

        return getattr(models, name)
    raise AttributeError(name)
