"""跨流程复用的图片附件读取；只返回路径与指纹，不复制图片正文。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from autocoding_agent.model.conversation.message import AttachmentKind, MessageAttachment

_READ_CHUNK = 1024 * 1024


def image_attachments(session: Any, *, limit: int = 5) -> list[MessageAttachment]:
    """按最近消息优先返回去重后的图片附件。"""

    seen: set[str] = set()
    result: list[MessageAttachment] = []
    for message in reversed(session.messages):
        for attachment in reversed(message.attachments):
            if attachment.kind != AttachmentKind.IMAGE or attachment.path in seen:
                continue
            seen.add(attachment.path)
            result.append(attachment)
            if len(result) >= limit:
                return result
    return result


def image_paths(session: Any, *, limit: int = 5) -> tuple[str, ...]:
    return tuple(item.path for item in image_attachments(session, limit=limit))


def image_dirs(session: Any, *, limit: int = 5) -> tuple[str, ...]:
    directories: list[str] = []
    for attachment in image_attachments(session, limit=limit):
        parent = str(Path(attachment.path).parent)
        if parent not in directories:
            directories.append(parent)
    return tuple(directories[:limit])


def file_sha256(path: str | Path) -> str:
    """图片完整性指纹；读取失败时返回空串，不阻断调查。"""

    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(_READ_CHUNK), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()
