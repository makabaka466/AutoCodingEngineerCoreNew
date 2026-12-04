"""历史导入入口，沿用同一组类型和实现。"""

from autocoding_agent.services.investigation.path_resolution import (
    NavigationPathResolution,
    PathMappingRule,
    resolve_navigation_path,
)

__all__ = [
    "NavigationPathResolution",
    "PathMappingRule",
    "resolve_navigation_path",
]
