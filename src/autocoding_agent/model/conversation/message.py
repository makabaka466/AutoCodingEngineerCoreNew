"""用户消息、附件与消息角色。"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import uuid4

from pydantic import BaseModel, Field

from autocoding_agent.model.common import NonEmptyText, utc_now


class MessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class AttachmentKind(StrEnum):
    IMAGE = "image"
    FILE = "file"


class MessageAttachment(BaseModel):
    """A host-validated local file explicitly attached to one user message."""

    id: str = Field(default_factory=lambda: str(uuid4()))
    kind: AttachmentKind = AttachmentKind.IMAGE
    path: NonEmptyText
    name: NonEmptyText
    media_type: NonEmptyText
    size_bytes: int = Field(ge=1, le=10 * 1024 * 1024)


class ChatMessage(BaseModel):
    role: MessageRole
    content: str
    attachments: list[MessageAttachment] = Field(default_factory=list, max_length=5)
    created_at: datetime = Field(default_factory=utc_now)
