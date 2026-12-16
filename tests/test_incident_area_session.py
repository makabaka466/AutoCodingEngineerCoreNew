"""异常会话记录区域授权快照；旧单项目启动保持兼容。"""

from pathlib import Path

import pytest

from autocoding_agent.adapters.json_incident_store import JsonIncidentStore
from autocoding_agent.core.models import AgentUsage
from autocoding_agent.incident.application import IncidentApplication
from autocoding_agent.incident.engine import IncidentEngine
from autocoding_agent.incident.models import IncidentDecision, IncidentStatus
from autocoding_agent.ports.structured_runtime import StructuredRuntimeResult
from autocoding_agent.workspace_config import WorkspaceConfigError, WorkspaceConfigStore


class OneShotRuntime:
    def __init__(self) -> None:
        self.turns = []

    def run_structured(self, turn, response_model):
        self.turns.append(turn)
        return StructuredRuntimeResult(
            output=IncidentDecision(
                status=IncidentStatus.NEEDS_INPUT,
                message="需要页面标题后才能定位源码。",
                question="页面标题是什么？",
            ),
            runtime_session_id=turn.session_id,
            usage=AgentUsage(),
        )


class CapturingEngine:
    scheduler = None

    def __init__(self) -> None:
        self.calls = []

    def start(self, workspace, problem, page_hint=None, **kwargs):
        self.calls.append(
            {"workspace": str(workspace), "problem": problem, "page_hint": page_hint, **kwargs}
        )
        return "started"


def make_area(tmp_path):
    store = WorkspaceConfigStore(tmp_path / "data")
    interface = tmp_path / "interface"
    mes = tmp_path / "mes"
    interface.mkdir()
    mes.mkdir()
    first = store.save_project("接口项目", interface)
    second = store.save_project("MES 客户端", mes)
    area = store.save_area("车载", [first.id, second.id])
    area.bindings[0].priority = 1
    area.bindings[1].priority = 9
    store._save_areas([area])
    return store, first, second, area


def test_engine_persists_area_scope_snapshot(tmp_path):
    primary = tmp_path / "primary"
    secondary = tmp_path / "secondary"
    primary.mkdir()
    secondary.mkdir()
    engine = IncidentEngine(OneShotRuntime(), JsonIncidentStore(tmp_path / "state"), None)

    engine.start(
        primary,
        "订单页面异常。",
        area_id="ace-area-vehicle",
        preferred_project_ids=["ace-mes"],
        candidate_project_ids=["ace-mes", "ace-interface"],
        authorized_roots=[str(secondary), str(primary)],
    )

    session = engine.list_sessions()[0]
    assert session.area_id == "ace-area-vehicle"
    assert session.preferred_project_ids == ["ace-mes"]
    assert session.candidate_project_ids == ["ace-mes", "ace-interface"]
    assert session.expanded_project_ids == []
    assert session.approved_write_project_ids == []
    assert session.authorized_roots == [str(secondary.resolve()), str(primary.resolve())]
    assert session.project_roots == {
        "ace-mes": str(secondary.resolve()),
        "ace-interface": str(primary.resolve()),
    }


def test_engine_updates_preferred_projects_without_changing_roots(tmp_path):
    primary = tmp_path / "primary"
    secondary = tmp_path / "secondary"
    primary.mkdir()
    secondary.mkdir()
    engine = IncidentEngine(OneShotRuntime(), JsonIncidentStore(tmp_path / "state"), None)
    outcome = engine.start(
        primary,
        "订单页面异常。",
        area_id="ace-area-vehicle",
        preferred_project_ids=["ace-mes"],
        candidate_project_ids=["ace-mes", "ace-interface"],
        authorized_roots=[str(primary), str(secondary)],
        project_roots={
            "ace-interface": str(primary), "ace-mes": str(secondary),
        },
    )
    session = engine.get_session(outcome.session_id)
    roots = (list(session.authorized_roots), dict(session.project_roots))

    engine.update_project_scope(session.id, ["ace-interface"])

    updated = engine.get_session(session.id)
    assert updated.preferred_project_ids == ["ace-interface"]
    assert (updated.authorized_roots, updated.project_roots) == roots
    assert updated.events[-1].type.value == "project_scope_updated"


def test_legacy_start_keeps_single_root_snapshot(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    engine = IncidentEngine(OneShotRuntime(), JsonIncidentStore(tmp_path / "state"), None)

    engine.start(workspace, "页面异常。")

    session = engine.list_sessions()[0]
    assert session.area_id is None
    assert session.preferred_project_ids == []
    assert session.candidate_project_ids == []
    assert session.authorized_roots == [str(workspace.resolve())]


def test_engine_rejects_area_workspace_outside_authorized_roots(tmp_path):
    primary = tmp_path / "primary"
    outside = tmp_path / "outside"
    primary.mkdir()
    outside.mkdir()
    engine = IncidentEngine(OneShotRuntime(), JsonIncidentStore(tmp_path / "state"), None)

    with pytest.raises(ValueError, match="授权根"):
        engine.start(
            primary, "页面异常。", area_id="ace-area-vehicle",
            authorized_roots=[str(outside)],
        )


def test_application_resolves_area_roots_and_priority_primary(tmp_path):
    _, first, second, area = make_area(tmp_path)
    engine = CapturingEngine()
    application = IncidentApplication(engine, data_dir=tmp_path / "data")

    result = application.start(
        second.path, "数据不对。", area_id=area.id, preferred_project_ids=[first.id],
    )

    assert result == "started"
    call = engine.calls[0]
    assert call["workspace"] == str(Path(second.path).resolve())
    assert call["area_id"] == area.id
    assert call["preferred_project_ids"] == [first.id]
    assert call["candidate_project_ids"] == [second.id, first.id]
    assert call["authorized_roots"] == [
        str(Path(second.path).resolve()), str(Path(first.path).resolve()),
    ]
    assert call["project_roots"] == {
        second.id: str(Path(second.path).resolve()),
        first.id: str(Path(first.path).resolve()),
    }


def test_application_rejects_preferred_projects_outside_area(tmp_path):
    _, _, second, area = make_area(tmp_path)
    application = IncidentApplication(CapturingEngine(), data_dir=tmp_path / "data")

    with pytest.raises(WorkspaceConfigError, match="不属于该区域"):
        application.start(
            second.path, "数据不对。", area_id=area.id,
            preferred_project_ids=["ace-missing"],
        )


def test_application_keeps_explicit_authorized_primary(tmp_path):
    """HTTP 层已按用户权限过滤根；应用不重新用区域顺序覆盖主项目。"""
    _, first, second, area = make_area(tmp_path)
    engine = CapturingEngine()
    application = IncidentApplication(engine, data_dir=tmp_path / "data")

    application.start(
        first.path, "数据不对。", area_id=area.id,
        preferred_project_ids=[second.id],
        candidate_project_ids=[first.id, second.id],
        authorized_roots=[second.path, first.path],
    )

    call = engine.calls[0]
    assert call["workspace"] == str(Path(first.path).resolve())
    assert call["candidate_project_ids"] == [first.id, second.id]
    assert call["authorized_roots"] == [
        str(Path(second.path).resolve()), str(Path(first.path).resolve()),
    ]
