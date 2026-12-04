"""通用值约束与 UTC 时间。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from pydantic import StringConstraints

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
