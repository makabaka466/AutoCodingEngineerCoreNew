"""通用值约束与 UTC 时间。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from pydantic import StringConstraints

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

# 以下上限只是防止异常 runaway 输出的安全兜底，不是建议长度。
# 正常输出以信息完整为先；提示词和字段描述里只给建议，不靠硬截断压缩内容。
DecisionMessageText = Annotated[
    str, StringConstraints(min_length=1, max_length=12000)
]
ProposalAreaText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]
ProposalSummaryText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)
]
ProposalBodyText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)
]
ProposalItemText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
]
ProposalPreviewText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16000)
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
