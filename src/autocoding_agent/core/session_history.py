"""桌面历史和概览共用的只读摘要，打开任务后再加载完整快照。"""

from dataclasses import dataclass
from datetime import datetime

from autocoding_agent.core.state_machine.models import TaskState


@dataclass(frozen=True)
class SessionSummary:
    id: str
    title: str
    task_state: TaskState
    status: str | None
    created_at: datetime

    @classmethod
    def from_session(cls, session):
        title = session.goal if hasattr(session, "goal") else session.problem
        return cls(session.id, title, session.task_state, session.status, session.created_at)


def project_summaries(store, project):
    """SQLite 仅投影列表字段。旧的 JSON 或注入式存储可继续使用完整会话接口。"""
    query = getattr(store, "list_project_history", None)
    if query is not None:
        return query(project)
    return [SessionSummary.from_session(s) for s in store.list()
            if project.owns(s.project, s.workspace)]
