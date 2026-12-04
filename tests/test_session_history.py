import pytest

from autocoding_agent.adapters.sqlite_incident_store import SQLiteIncidentStore
from autocoding_agent.adapters.sqlite_task_store import SQLiteTaskStore
from autocoding_agent.core.models import AgentSession
from autocoding_agent.core.session_history import SessionSummary, project_summaries
from autocoding_agent.incident.models import IncidentSession
from autocoding_agent.workspace_config import WorkspaceProject


@pytest.mark.parametrize(("store_type", "session_type", "title_key"), [
    (SQLiteTaskStore, AgentSession, "goal"),
    (SQLiteIncidentStore, IncidentSession, "problem"),
])
def test_project_history_preserves_legacy_ownership_without_loading_snapshots(
    tmp_path, monkeypatch, store_type, session_type, title_key,
):
    project = WorkspaceProject(id="ace-main", name="当前项目", path=str(tmp_path / "new"),
                               previous_paths=[str(tmp_path / "old")])
    store = store_type(tmp_path, migrate_legacy_json=False)
    for key, path in [("ace-main", "new"), ("ace-other", "new"), (None, "old"), (None, "other")]:
        store.create(session_type(project=key, workspace=str(tmp_path / path),
                                  **{title_key: f"{key}/{path}"}))
    expected = [SessionSummary.from_session(s) for s in store.list()
                if project.owns(s.project, s.workspace)]
    assert len(expected) == 2
    monkeypatch.setattr(store, "list", lambda: pytest.fail("history loaded all snapshots"))
    monkeypatch.setattr(session_type, "model_validate_json",
                        lambda *_: pytest.fail("history parsed a complete session"))
    assert project_summaries(store, project) == expected
