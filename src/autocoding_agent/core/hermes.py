"""兼容旧导入路径，复用同一份实现与类型。"""

from autocoding_agent.model.knowledge.hermes import (
    HermesSkillInvocationStatus,
    HermesSkillObservation,
    HermesSkillRequest,
    HermesSkillResult,
    HermesSkillSummary,
    PromptText,
    ShortText,
)
from autocoding_agent.services.knowledge.hermes_catalog import (
    format_hermes_skill_catalog,
    sanitize_external_text,
)

__all__ = [
    "HermesSkillInvocationStatus",
    "HermesSkillObservation",
    "HermesSkillRequest",
    "HermesSkillResult",
    "HermesSkillSummary",
    "PromptText",
    "ShortText",
    "format_hermes_skill_catalog",
    "sanitize_external_text",
]
