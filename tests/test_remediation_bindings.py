"""异常转开发只复用仍授权且与诊断证据一致的数据源。"""

import pytest
from test_agent_flows import ScriptedRuntime, _diagnosed_incident
from test_cross_area import make_access

from autocoding_agent.application import build_application
from autocoding_agent.config import Settings
from autocoding_agent.core.models import AgentDecision
from autocoding_agent.model.database.query import DataQuery, QueryObservation
from autocoding_agent.workspace_knowledge import MarkdownKnowledgeService


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    first, second = tmp_path / "mes", tmp_path / "backend"
    first.mkdir()
    second.mkdir()
    settings = Settings(data_dir=tmp_path / "state", rag_enabled=False, _env_file=None)
    calls = []
    access = make_access(tmp_path, calls)
    knowledge = MarkdownKnowledgeService(tmp_path)
    knowledge.ensure_project("ace-one")
    monkeypatch.setattr(
        "autocoding_agent.application.PROJECT_KNOWLEDGE_ROOT", knowledge.knowledge_root,
    )
    monkeypatch.setattr("autocoding_agent.application.DataSourceService", lambda _: access.service)
    incident = _diagnosed_incident(first)
    incident.project = "ace-one"
    incident.area_id = "mes"
    incident.candidate_project_ids = ["ace-one"]
    incident.project_roots = {"ace-one": str(first.resolve()), "ace-two": str(second.resolve())}
    incident.authorized_roots = list(incident.project_roots.values())
    access.bind(incident)
    # B 由诊断中的用户线索临时追加，始终不属于初始候选。
    incident.expanded_project_ids = ["ace-two"]
    access.bind_project(incident, "ace-two")
    incident.query_observations.append(QueryObservation(
        query_name="state", project_id="ace-two", datasource_id="ds-two", purpose="核对状态",
    ))
    return settings, incident.model_copy(deep=True), access, calls


def test_expanded_project_can_be_queried_after_handoff_and_reload(handoff):
    settings, incident, _, calls = handoff
    app = build_application(settings, runtime=ScriptedRuntime(
        AgentDecision(status="needs_input", message="请确认修改范围。"),
    ))
    outcome = app.start_incident_remediation(incident)
    assert app.get_session(outcome.session_id).project_bindings == incident.project_bindings

    restarted = build_application(settings, runtime=ScriptedRuntime(
        AgentDecision(status="query_required", message="复查 B。", queries=[
            DataQuery(name="recheck", project_id="ace-two", purpose="核对状态", sql="SELECT 1"),
        ]),
        AgentDecision(status="completed", message="已复查。"),
    ))
    restarted.send(outcome.session_id, "核对 B 库。")
    saved = restarted.get_session(outcome.session_id)
    assert saved.query_defaults == incident.query_defaults
    assert calls == [("ace-two", "ace-two", "ds-two")]


@pytest.mark.parametrize("drift", [
    "fingerprint", "environment", "default", "removed", "scope", "candidate", "missing-id",
])
def test_handoff_rejects_changed_diagnostic_source_before_creating_task(handoff, drift):
    settings, incident, _, calls = handoff
    previous = incident.project_bindings["ace-two"]
    if drift == "fingerprint":
        previous.fingerprints["ds-two"] = "prior-connection"
    elif drift == "environment":
        previous.sources["ds-two"].environment = "staging"
    elif drift == "default":
        incident.query_defaults["ace-two"]["business"] = "ds-old-default"
    elif drift == "removed":
        del incident.project_roots["ace-two"]
    elif drift == "candidate":
        incident.candidate_project_ids.append("ace-two")
        incident.expanded_project_ids.clear()
        del incident.project_roots["ace-two"]
    elif drift == "missing-id":
        previous.fingerprints.clear()
    else:
        incident.authorized_roots = [incident.workspace]

    runtime = ScriptedRuntime()
    app = build_application(settings, runtime=runtime)
    with pytest.raises(ValueError, match="ace-two.*ds-two.*重新核对"):
        app.start_incident_remediation(incident)
    assert not runtime.turns and not app.list_sessions() and not calls


def test_unavailable_unused_binding_does_not_block_code_handoff(handoff):
    settings, incident, _, _ = handoff
    incident.cycle_query_observation_start = 1
    incident.authorized_roots = [incident.workspace]
    app = build_application(settings, runtime=ScriptedRuntime(
        AgentDecision(status="needs_input", message="请确认修改范围。"),
    ))
    outcome = app.start_incident_remediation(incident)
    assert set(app.get_session(outcome.session_id).project_bindings) == {"ace-one"}


def test_legacy_handoff_without_binding_explains_how_to_recover(handoff):
    settings, incident, access, calls = handoff
    app = build_application(settings, runtime=ScriptedRuntime(
        AgentDecision(status="needs_input", message="请确认修改范围。"),
    ))
    session = app.get_session(app.start_incident_remediation(incident).session_id)
    session.project_bindings.clear()
    with pytest.raises(ValueError, match="ace-two.*数据源快照.*新一轮诊断"):
        access.execute(session, DataQuery(
            name="recheck", project_id="ace-two", purpose="复查旧任务", sql="SELECT 1",
        ))
    assert not calls
