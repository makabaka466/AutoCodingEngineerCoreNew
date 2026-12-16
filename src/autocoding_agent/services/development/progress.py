"""开发任务的证据进展判据，用于判断预算耗尽后是否值得自动延长。"""

from __future__ import annotations

from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.task.event import EventType


def evidence_progress(session: AgentSession) -> frozenset[tuple[str, str]]:
    """按取回的证据区分进展：重复读到同一内容、重复执行同一 SQL 都不算前进。"""

    progress: set[tuple[str, str]] = set()
    for event in session.events:
        data = event.data
        if (
            event.type == EventType.TOOL_FINISHED
            and data.get("content_sha256")
            and not data.get("is_error", True)
        ):
            progress.add(
                (str(data.get("path", "")).casefold(), str(data["content_sha256"]))
            )
        elif event.type == EventType.DATABASE_QUERIES_EXECUTED:
            for row in data.get("queries", []):
                if row.get("status", "succeeded") != "succeeded":
                    continue
                source = (row.get("source") or {}).get("datasource_id") or row.get(
                    "datasource_id"
                )
                progress.add((f"db:{source}", str(row.get("sql_fingerprint"))))
        elif event.type == EventType.DECISION_RECORDED:
            assessment = data.get("assessment")
            if not isinstance(assessment, dict):
                continue
            for item in assessment.get("evidence", []) or []:
                if not isinstance(item, dict) or not item.get("verified"):
                    continue
                progress.add((
                    "evidence",
                    f"{item.get('kind')}:{item.get('project_id')}:"
                    f"{item.get('reference')}:{item.get('event_id')}",
                ))
            for item in assessment.get("confirmed", []) or []:
                if isinstance(item, str) and item.strip():
                    progress.add(("finding", item.strip()[:120]))
    entry = getattr(session, "investigation_entry", None)
    if entry is not None and getattr(entry, "state", "") == "confirmed":
        progress.add((
            "entry",
            f"{getattr(entry, 'kind', '')}:{getattr(entry, 'label', '')}:"
            + "|".join(getattr(entry, "source_paths", []) or []),
        ))
    return frozenset(progress)
