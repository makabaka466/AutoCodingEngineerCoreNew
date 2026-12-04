"""兼容旧导入路径，复用同一份实现与类型。"""

from autocoding_agent.model.task.recovery import RecoveryAction, RecoveryScanResult

__all__ = [
    "RecoveryAction",
    "RecoveryScanResult",
]
