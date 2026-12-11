"""多根路径边界与指纹，供用户路径、入口核验和证据绑定共用。"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from autocoding_agent.services.investigation.project_scope import ProjectScope

MAX_FINGERPRINT_BYTES = 4 * 1024 * 1024


def normalize_roots(value: str | Path | Sequence[str | Path]) -> list[str]:
    """规范化单个或多个授权根；保持顺序并去重。"""
    values = [value] if isinstance(value, (str, Path)) else list(value)
    roots: list[str] = []
    for item in values:
        if not item:
            continue
        root = str(Path(item).expanduser().resolve())
        if root not in roots:
            roots.append(root)
    return roots


def session_scope(session: Any) -> ProjectScope:
    return ProjectScope.from_session(session)


def session_roots(session: Any) -> list[str]:
    return list(session_scope(session).roots)


def resolve_under_roots(roots: Sequence[str | Path], value: str) -> Path | None:
    """绝对路径须位于任一授权根；相对路径按主根解析。越界或不存在时返回 None。"""
    normalized = normalize_roots(roots)
    if not normalized:
        return None
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = Path(normalized[0]) / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved if any(resolved.is_relative_to(Path(root)) for root in normalized) else None


def read_fingerprint(
    roots: str | Path | Sequence[str | Path], reference: str,
) -> str | None:
    """只计算授权根内小型普通文件的指纹；同名相对路径无法唯一归属时返回 None。"""
    normalized = normalize_roots(roots)
    if not normalized:
        return None
    candidate = Path(reference).expanduser()
    if candidate.is_absolute():
        target = resolve_under_roots(normalized, reference)
        return _fingerprint(target) if target is not None else None
    matches = []
    for root in normalized:
        target = resolve_under_roots([root], str(Path(root) / candidate))
        if target is not None and target.is_file():
            matches.append(target)
    if len(matches) != 1:
        return None
    return _fingerprint(matches[0])


def _fingerprint(target: Path) -> str | None:
    try:
        if not target.is_file() or target.stat().st_size > MAX_FINGERPRINT_BYTES:
            return None
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return None
