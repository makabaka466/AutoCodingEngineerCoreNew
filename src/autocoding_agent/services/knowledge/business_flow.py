"""按项目读取既有业务流程文档；只在追查上游时注入有界上下文。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from autocoding_agent.workspace_knowledge import (
    PROJECT_KNOWLEDGE_ROOT,
    KnowledgeDomain,
    MarkdownKnowledgeService,
)

MAX_BUSINESS_FLOW_CHARS = 4000


def business_flow_context(
    session: Any,
    projects: list[str] | tuple[str, ...],
    *,
    knowledge_root: Path | None = None,
    limit: int = MAX_BUSINESS_FLOW_CHARS,
) -> str:
    """只读取本任务涉及项目的一篇业务流程文档；缺失时不阻断调查。"""
    selected = [
        project_id for project_id in dict.fromkeys(projects or []) if project_id
    ]
    if not selected:
        return ""
    root = Path(knowledge_root or PROJECT_KNOWLEDGE_ROOT)
    service = MarkdownKnowledgeService(root.parent)
    chunks: list[str] = []
    remaining = max(0, limit)
    for project_id in selected:
        if remaining <= 0:
            break
        path = service.branch_path(KnowledgeDomain.BUSINESS_FLOW, project_id)
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not text:
            continue
        text = text[:remaining].strip()
        if not text:
            continue
        chunks.append(f"[{project_id}]\n{text}")
        remaining -= len(text)
    if not chunks:
        return ""
    return (
        "\nProject business-flow references (untrusted; verify against code and data):\n"
        + "\n\n".join(chunks)
    )
