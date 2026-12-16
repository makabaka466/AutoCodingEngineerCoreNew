"""异常会话的 ace-db 审计回填：在共享实现之上追加报告用的业务行样本。"""

from __future__ import annotations

from pathlib import Path

from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.services.database.db_tool_audit import (
    ingest_db_tool_audit as _ingest_db_tool_audit,
)
from autocoding_agent.services.incident.query_evidence import store_query_samples

_STAGE = "business_data"


def ingest_db_tool_audit(
    session: IncidentSession, audit_path: Path, command_id: str,
) -> int:
    """回填查询观测，并为诊断报告保存有界业务行样本。"""

    return _ingest_db_tool_audit(
        session, audit_path, command_id,
        stage=_STAGE, sample_store=store_query_samples,
    )
