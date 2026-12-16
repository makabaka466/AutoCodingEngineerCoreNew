"""区域化稳定性回归：范围收缩、证据归属、跨项目报告与知识隔离。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from autocoding_agent.adapters.capability_store import sync_knowledge_documents
from autocoding_agent.datasource_models import (
    DataSourceDefinition,
    ProjectDataSources,
    TaskDataSources,
)
from autocoding_agent.incident.models import IncidentSession
from autocoding_agent.model.approval.proposal import (
    ApprovalRequest,
    ApprovalScope,
    ChangeProposal,
    ProposedChange,
)
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.investigation.assessment import WorkflowAssessment, WorkflowEvidence
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.progress import ProgressPhase
from autocoding_agent.services.approval.snapshot import snapshot_approval
from autocoding_agent.services.database.task_access import TaskDatabaseAccess
from autocoding_agent.services.incident.query_report import incident_query_evidence
from autocoding_agent.services.investigation.assessment import bind_assessment, read_fingerprint
from autocoding_agent.services.investigation.project_scope import (
    ProjectScope,
    ScopeRevoked,
    restrict_to_projects,
)
from autocoding_agent.workspace_config import AreaProjectBinding, WorkspaceConfigStore


def binding(project_id: str, source_id: str) -> TaskDataSources:
    source = DataSourceDefinition(
        datasource_id=source_id, name=source_id, environment="test",
    )
    return TaskDataSources(
        project=project_id,
        binding=ProjectDataSources(
            source_ids=[source_id], business_default=source_id, menu_default=source_id,
        ),
        sources={source_id: source}, fingerprints={source_id: "same"},
    )


def test_scope_does_not_readd_candidate_outside_authorized_roots(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    session = SimpleNamespace(
        workspace=str(first),
        authorized_roots=[str(first)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
        candidate_project_ids=["ace-one", "ace-two"],
    )

    scope = ProjectScope.from_session(session)

    assert scope.roots == (str(first.resolve()),)


def test_restrict_to_projects_prunes_dropped_roots_and_bindings(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    session = SimpleNamespace(
        workspace=str(first),
        project="ace-one",
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
        candidate_project_ids=["ace-one", "ace-two"],
        preferred_project_ids=["ace-two"],
        expanded_project_ids=["ace-two"],
        allowed_project_ids=["ace-one", "ace-two"],
        project_bindings={"ace-one": binding("ace-one", "ds-one"),
                          "ace-two": binding("ace-two", "ds-two")},
    )

    assert restrict_to_projects(session, ["ace-one"]) is True
    assert session.authorized_roots == [str(first)]
    assert session.project_roots == {"ace-one": str(first)}
    assert session.candidate_project_ids == ["ace-one"]
    assert list(session.project_bindings) == ["ace-one"]
    assert session.allowed_project_ids == ["ace-one"]

    with pytest.raises(ScopeRevoked):
        restrict_to_projects(session, ["ace-two"])


def test_area_default_source_override_is_frozen_and_used(tmp_path):
    data_dir = tmp_path / "state"
    store = WorkspaceConfigStore(data_dir)
    (tmp_path / "one").mkdir()
    project = store.save_project("ace-one", tmp_path / "one")
    area = store.save_area("车载", [project.id])
    store.save_area(
        "车载", [project.id], area_id=area.id,
        bindings=[AreaProjectBinding(
            project_id=project.id, default_business_source="ds-prod",
        )],
    )
    snapshot = TaskDataSources(
        project=project.id,
        binding=ProjectDataSources(
            source_ids=["ds-dev", "ds-prod"], business_default="ds-dev",
        ),
        sources={
            "ds-dev": DataSourceDefinition(
                datasource_id="ds-dev", name="dev", environment="dev",
            ),
            "ds-prod": DataSourceDefinition(
                datasource_id="ds-prod", name="prod", environment="prod",
            ),
        },
        fingerprints={"ds-dev": "a", "ds-prod": "b"},
    )
    calls = []

    class Service:
        settings = SimpleNamespace(data_dir=data_dir)

        def snapshot(self, _project):
            return snapshot

        def execute(self, snap, query, stage, *, stop_requested=None):
            calls.append((snap.project, query.datasource_id))
            return SimpleNamespace()

    session = SimpleNamespace(
        workspace=str(tmp_path / "one"), project=project.id,
        candidate_project_ids=[project.id],
        project_roots={project.id: str(tmp_path / "one")},
        area_id=area.id, database_binding=None, project_bindings={},
        query_defaults={},
    )
    access = TaskDatabaseAccess(Service(), None, None)
    access.bind(session)
    assert session.query_defaults[project.id]["business"] == "ds-prod"

    from autocoding_agent.model.database.query import DataQuery

    access.execute(session, DataQuery(
        name="order_state", purpose="核对", project_id=project.id, sql="SELECT 1",
    ), "business_data")
    assert calls == [(project.id, "ds-prod")]


def test_broken_project_binding_does_not_block_other_candidates(tmp_path):
    good = binding("ace-one", "ds-one")

    class Service:
        settings = SimpleNamespace(data_dir=tmp_path / "state")

        def snapshot(self, project):
            if project == "ace-two":
                raise ValueError("连接配置不存在")
            return good

    session = SimpleNamespace(
        workspace=str(tmp_path), project="ace-one",
        candidate_project_ids=["ace-one", "ace-two"],
        project_roots={"ace-one": str(tmp_path), "ace-two": str(tmp_path / "two")},
        area_id=None, database_binding=None, project_bindings={}, query_defaults={},
    )
    TaskDatabaseAccess(Service(), None, None).bind(session)

    assert set(session.project_bindings) == {"ace-one"}


def _query_event(project_id: str, datasource_id: str = "ds-one") -> AgentEvent:
    return AgentEvent(
        type=EventType.DATABASE_QUERIES_EXECUTED,
        actor="host",
        message="query",
        data={
            "query_stage": "business_data",
            "queries": [{
                "name": "order_state", "project_id": project_id,
                "datasource_id": datasource_id, "status": "succeeded",
                "sql_fingerprint": "hash", "catalog_info": None,
                "source": {"datasource_id": datasource_id, "environment": "test"},
                "returned_rows": 1, "truncated": False,
            }],
        },
    )


def test_query_evidence_cannot_be_claimed_by_another_project(tmp_path):
    session = AgentSession(
        workspace=str(tmp_path), goal="调查异常",
        project="ace-one", area_id="ace-area",
        authorized_roots=[str(tmp_path)],
        project_roots={"ace-one": str(tmp_path)},
    )
    session.events = [_query_event("ace-one")]
    decision = SimpleNamespace(
        status=SimpleNamespace(value="completed"), assessment=WorkflowAssessment(
            phase=ProgressPhase.DIAGNOSING_CAUSE, reason="核对",
            evidence=[WorkflowEvidence(kind="query", reference="order_state",
                                       project_id="ace-two")],
        ),
    )

    assessment = bind_assessment(session, decision, mode="inspect")

    assert assessment.evidence[0].verified is False
    assert assessment.evidence[0].project_id == "ace-two"


def test_query_reference_requires_unambiguous_project_and_source_across_turns(tmp_path):
    session = AgentSession(workspace=str(tmp_path), goal="对照两库订单状态")
    first = _query_event("ace-one", "ds-one")
    session.events = [first, _query_event("ace-two", "ds-two")]
    decision = SimpleNamespace(
        status=SimpleNamespace(value="needs_input"),
        assessment=WorkflowAssessment(
            phase=ProgressPhase.DIAGNOSING_CAUSE, reason="核对",
            evidence=[WorkflowEvidence(kind="query", reference="order_state")],
        ),
    )
    assert not bind_assessment(session, decision, mode="inspect").evidence[0].verified
    decision.assessment.evidence[0].project_id = "ace-one"
    assert bind_assessment(session, decision, mode="inspect").evidence[0].event_id == first.id
    session.events.append(_query_event("ace-one", "ds-three"))
    ambiguous = bind_assessment(session, decision, mode="inspect").evidence[0]
    assert not ambiguous.verified and ambiguous.event_id is None
    checked = bind_assessment(session, decision, mode="inspect", business_source="ds-one")
    assert checked.evidence[0].event_id == first.id


def test_code_evidence_resolves_same_name_by_declared_project(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    for root in (first, second):
        (root / "src").mkdir(parents=True)
        (root / "src" / "Order.cs").write_text("class Order {}", encoding="utf-8")
    session = AgentSession(
        workspace=str(first), goal="调查异常",
        area_id="ace-area",
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
    )
    session.events = [AgentEvent(
        type=EventType.TOOL_FINISHED, message="read",
        data={
            "tool_name": "Read", "project_id": "ace-two",
            "path": "src/Order.cs", "is_error": False,
            "content_sha256": read_fingerprint(str(second), "src/Order.cs"),
        },
    )]
    decision = SimpleNamespace(
        status=SimpleNamespace(value="completed"), assessment=WorkflowAssessment(
            phase=ProgressPhase.DIAGNOSING_CAUSE, reason="核对",
            evidence=[WorkflowEvidence(kind="code", reference="src/Order.cs",
                                       project_id="ace-two")],
        ),
    )

    assessment = bind_assessment(session, decision, mode="inspect")

    assert assessment.evidence[0].verified is True
    assert assessment.evidence[0].project_id == "ace-two"
    assert "ace-two" in session.touched_project_ids


def test_report_keeps_queries_from_every_bound_project(tmp_path):
    session = IncidentSession(
        workspace=str(tmp_path), problem="包装异常", project="ace-one",
        area_id="ace-area",
        authorized_roots=[str(tmp_path), str(tmp_path / "two")],
        project_roots={"ace-one": str(tmp_path), "ace-two": str(tmp_path / "two")},
        database_binding=binding("ace-one", "ds-one"),
        project_bindings={
            "ace-one": binding("ace-one", "ds-one"),
            "ace-two": binding("ace-two", "ds-two"),
        },
    )
    session.events = [
        _query_event("ace-one", "ds-one"),
        _query_event("ace-two", "ds-two"),
    ]

    records = incident_query_evidence(session)

    assert {item["project_id"] for item in records} == {"ace-one", "ace-two"}


def test_nested_project_inside_primary_cannot_be_written(tmp_path):
    parent = tmp_path / "mes"
    child = parent / "Interface"
    (child / "src").mkdir(parents=True)
    (child / "src" / "Order.cs").write_text("class Order {}", encoding="utf-8")
    session = AgentSession(
        workspace=str(parent), goal="区域开发", area_id="ace-area",
        authorized_roots=[str(parent), str(child)],
        project_roots={"ace-mes": str(parent), "ace-interface": str(child)},
    )
    proposal = ChangeProposal(
        summary="修改", changes=[ProposedChange(
            path="Interface/src/Order.cs", project_id="ace-mes", area="接口",
            current="旧", proposed="新",
        )], expected_result="通过", impact=[], validation=[],
    )

    snapshot = snapshot_approval(session, ApprovalRequest(
        scope=ApprovalScope.MODIFY, reason="修改", proposal=proposal,
    ))

    assert snapshot.planned_paths == ()
    assert any("其他项目" in item for item in snapshot.issues)


def test_knowledge_without_project_does_not_copy_other_projects(tmp_path):
    knowledge = tmp_path / "knowledge"
    for project in ("ace-one", "ace-two"):
        folder = knowledge / project
        folder.mkdir(parents=True)
        (folder / f"{project}.md").write_text(f"# {project}", encoding="utf-8")
    pinned = tmp_path / "pinned"

    sync_knowledge_documents(knowledge, pinned, None)

    assert not list(pinned.rglob("*.md"))


def test_ace_db_binding_omits_projects_without_bindings(tmp_path):
    session = IncidentSession(
        workspace=str(tmp_path), problem="x", project="ace-one",
        authorized_roots=[str(tmp_path)],
        project_roots={"ace-one": str(tmp_path)},
        project_bindings={"ace-one": binding("ace-one", "ds-one")},
        query_defaults={"ace-one": {"business": "ds-one", "menu": None}},
    )
    from autocoding_agent.services.database.db_toolkit import database_toolkit

    settings = SimpleNamespace(data_dir=tmp_path / "state")
    with database_toolkit(session, settings, max_queries=2) as toolkit:
        assert toolkit is not None
        payload = json.loads((Path(toolkit.environment["ACE_DB_BINDING"])).read_text(
            encoding="utf-8",
        ))
    assert set(payload["projects"]) == {"ace-one"}
    assert payload["query_defaults"]["ace-one"]["business"] == "ds-one"


def test_cross_project_read_does_not_invalidate_primary_approval(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    for root in (first, second):
        (root / "src").mkdir(parents=True)
        (root / "src" / "Order.cs").write_text("class Order {}", encoding="utf-8")
    session = AgentSession(
        workspace=str(first), goal="修改主项目", area_id="ace-area",
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
    )
    session.events = [
        AgentEvent(type=EventType.TOOL_FINISHED, message="read", data={
            "tool_name": "Read", "project_id": "ace-one", "path": "src/Order.cs",
            "is_error": False,
            "content_sha256": read_fingerprint(str(first), "src/Order.cs"),
        }),
        AgentEvent(type=EventType.TOOL_FINISHED, message="read", data={
            "tool_name": "Read", "project_id": "ace-two", "path": "src/Order.cs",
            "is_error": False,
            "content_sha256": read_fingerprint(str(second), "src/Order.cs"),
        }),
    ]
    proposal = ChangeProposal(
        summary="修改", changes=[ProposedChange(
            path="src/Order.cs", project_id="ace-one", area="主项目",
            current="旧", proposed="新",
        )], expected_result="通过", impact=[], validation=[],
    )

    snapshot = snapshot_approval(session, ApprovalRequest(
        scope=ApprovalScope.MODIFY, reason="修改", proposal=proposal,
    ))

    assert snapshot.issues == ()
    assert snapshot.planned_paths == ("src/order.cs",)
    assert snapshot.files[0].state == "present"


def test_ace_db_rejects_project_outside_frozen_catalog(tmp_path):
    from autocoding_agent.services.database.db_tool import _select_project, _ToolError

    with pytest.raises(_ToolError, match="授权范围"):
        _select_project(
            "ace-one", {"ace-one": binding("ace-one", "ds-one")}, "ace-two",
        )


def test_pending_audit_is_kept_until_session_is_saved(tmp_path, monkeypatch):
    import autocoding_agent.incident.flow as flow
    from autocoding_agent.adapters.json_incident_store import JsonIncidentStore
    from autocoding_agent.incident.engine import IncidentEngine

    data_dir = tmp_path / "state"
    audit_dir = data_dir / "runtime" / "db-audit"
    audit_dir.mkdir(parents=True)
    session = IncidentSession(workspace=str(tmp_path), problem="x")
    path = audit_dir / f"{session.id}-one.jsonl"
    path.write_text("", encoding="utf-8")
    engine = IncidentEngine(
        object(), JsonIncidentStore(tmp_path / "tasks"), None,
        database_access=SimpleNamespace(
            service=SimpleNamespace(settings=SimpleNamespace(data_dir=data_dir)),
        ),
    )

    def fail(*args, **kwargs):
        raise RuntimeError("replay failed")

    monkeypatch.setattr(flow, "ingest_db_tool_audit", fail)
    engine._ingest_pending_db_audits(session, "cmd")
    assert path.is_file()

    monkeypatch.setattr(flow, "ingest_db_tool_audit", lambda *args, **kwargs: 0)
    engine._ingest_pending_db_audits(session, "cmd")
    assert path.is_file()
    engine._cleanup_db_audits(session)
    assert not path.exists()


def test_worker_scope_never_readmits_changed_or_revoked_roots(tmp_path):
    from autocoding_api.worker import Worker

    first = tmp_path / "one"
    second = tmp_path / "two-new"
    for root in (first, second):
        root.mkdir()
    worker = object.__new__(Worker)
    worker.service = SimpleNamespace(config=SimpleNamespace(
        users={"alice": SimpleNamespace(projects=["ace-one", "ace-two"])},
        areas={"ace-area": ["ace-one", "ace-two"]},
        projects={
            "ace-one": SimpleNamespace(workspace=first),
            "ace-two": SimpleNamespace(workspace=second),
        },
    ))
    task = {"owner": "alice", "project_id": "ace-one"}
    payload = {
        "authorized_roots": [str(first), str(tmp_path / "two-old")],
        "candidate_project_ids": ["ace-one", "ace-two"],
    }

    roots, candidates, _, project_roots = worker._area_scope(task, payload, "ace-area")

    # 排队期间改过路径的项目不能凭旧授权获得新目录。
    assert roots == [str(first)]
    assert candidates == ["ace-one"]
    assert project_roots == {"ace-one": str(first)}

    worker.service.config.users["alice"].projects = ["ace-one"]
    roots, candidates, _, _ = worker._area_scope(task, payload, "ace-area")
    assert roots == [str(first)]
    assert candidates == ["ace-one"]


def test_ace_db_binding_excludes_revoked_project_even_if_cached(tmp_path):
    from autocoding_agent.services.database.db_toolkit import database_toolkit

    first = tmp_path / "one"
    second = tmp_path / "two"
    first.mkdir()
    second.mkdir()
    session = IncidentSession(
        workspace=str(first), problem="x", project="ace-one",
        authorized_roots=[str(first)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
        project_bindings={
            "ace-one": binding("ace-one", "ds-one"),
            "ace-two": binding("ace-two", "ds-two"),
        },
        query_defaults={
            "ace-one": {"business": "ds-one", "menu": None},
            "ace-two": {"business": "ds-two", "menu": None},
        },
    )
    settings = SimpleNamespace(data_dir=tmp_path / "state")

    with database_toolkit(session, settings, max_queries=2) as toolkit:
        assert toolkit is not None
        payload = json.loads(Path(toolkit.environment["ACE_DB_BINDING"]).read_text(
            encoding="utf-8",
        ))

    assert set(payload["projects"]) == {"ace-one"}
    assert set(payload["query_defaults"]) == {"ace-one"}


def test_write_scope_mounts_only_approved_projects(tmp_path):
    from autocoding_agent.services.investigation.project_scope import write_scope_mounts

    first, second, third = tmp_path / "one", tmp_path / "two", tmp_path / "three"
    for root in (first, second, third):
        root.mkdir()
    session = SimpleNamespace(
        workspace=str(first),
        authorized_roots=[str(first), str(second), str(third)],
        project_roots={
            "ace-one": str(first), "ace-two": str(second), "ace-three": str(third),
        },
        events=[],
    )
    scope = ProjectScope.from_session(session)

    additional, root_projects, mounted = write_scope_mounts(
        session, scope, ["ace-two"], [],
    )

    assert additional == [str(second.resolve())]
    assert root_projects[str(second.resolve())] == "ace-two"
    assert str(third.resolve()) not in mounted


def test_write_scope_mounts_keep_approved_projects_before_attachments(tmp_path):
    from autocoding_agent.services.investigation.project_scope import write_scope_mounts

    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    attachments = [tmp_path / f"attach-{index}" for index in range(5)]
    for folder in attachments:
        folder.mkdir()
    session = SimpleNamespace(
        workspace=str(first),
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
        events=[],
    )
    scope = ProjectScope.from_session(session)

    additional, root_projects, mounted = write_scope_mounts(
        session, scope, ["ace-two"], [str(folder) for folder in attachments],
    )

    assert str(second.resolve()) in additional
    assert str(second.resolve()) in mounted
    assert root_projects[str(second.resolve())] == "ace-two"
    assert len(additional) == 5
    assert all(str(folder.resolve()) in additional for folder in attachments[:4])
    assert not session.events


def test_multi_project_report_marks_partial_completion(tmp_path):
    from autocoding_agent.model.approval.proposal import (
        ApprovalRequest,
        ApprovalScope,
        ChangeProposal,
        ProposedChange,
    )
    from autocoding_agent.services.approval.snapshot import (
        audit_implementation,
        snapshot_approval,
    )

    first, second = tmp_path / "one", tmp_path / "two"
    (first / "src").mkdir(parents=True)
    (second / "src").mkdir(parents=True)
    (first / "src" / "A.cs").write_text("a", encoding="utf-8")
    (second / "src" / "B.cs").write_text("b", encoding="utf-8")
    session = AgentSession(
        workspace=str(first), goal="多项目修改", area_id="ace-area",
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
    )
    proposal = ChangeProposal(
        summary="修改", changes=[
            ProposedChange(path="src/A.cs", project_id="ace-one", area="A",
                           current="a", proposed="A"),
            ProposedChange(path="src/B.cs", project_id="ace-two", area="B",
                           current="b", proposed="B"),
        ], expected_result="通过", impact=[], validation=[],
    )
    snapshot = snapshot_approval(session, ApprovalRequest(
        scope=ApprovalScope.MODIFY, reason="修改", proposal=proposal,
    ))
    assert snapshot.issues == ()
    (first / "src" / "A.cs").write_text("A", encoding="utf-8")

    report = audit_implementation(session, snapshot, "implement")

    assert report.changed_paths == ("ace-one:src/a.cs",)
    assert report.partial is True
    assert report.project_changed_paths == {"ace-one": ("src/a.cs",)}


def test_scheduler_overlap_detects_multi_root_conflicts(tmp_path):
    from autocoding_agent.adapters.execution_scheduler import ExecutionScheduler

    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()

    assert ExecutionScheduler._overlaps([str(first), str(second)], [str(second)]) is True
    assert ExecutionScheduler._overlaps([str(first)], [str(second)]) is False


def test_area_approval_opens_only_planned_projects(tmp_path):
    from test_agent_flows import ScriptedRuntime, _settings

    from autocoding_agent.application import build_application
    from autocoding_agent.core.models import AgentDecision, AgentStatus
    from autocoding_agent.model.approval.proposal import (
        ApprovalRequest,
        ApprovalScope,
        ChangeProposal,
        ProposedChange,
    )

    first, second = tmp_path / "one", tmp_path / "two"
    (first / "src").mkdir(parents=True)
    (second / "src").mkdir(parents=True)
    (second / "src" / "Order.cs").write_text("class Order {}", encoding="utf-8")
    approval = ApprovalRequest(
        scope=ApprovalScope.MODIFY, reason="修改接口",
        proposal=ChangeProposal(
            summary="修改接口", changes=[ProposedChange(
                path="src/Order.cs", project_id="ace-two", area="接口",
                current="旧", proposed="新",
            )], expected_result="通过", impact=[], validation=[],
        ),
    )
    session = AgentSession(
        id=str(uuid4()), workspace=str(first), goal="区域开发",
        area_id="ace-area", authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
    )
    from autocoding_agent.model.task.state import TaskState
    from autocoding_agent.services.approval.snapshot import snapshot_approval

    session.task_state = TaskState.WAITING_MODIFY_APPROVAL

    session.pending_approval = approval
    session.pending_approval_snapshot = snapshot_approval(session, approval)
    runtime = ScriptedRuntime(AgentDecision(
        status=AgentStatus.NEEDS_INPUT, message="等待补充。",
    ))
    app = build_application(settings=_settings(tmp_path / "state"), runtime=runtime)
    app._engine.sessions.create(session)

    app.approve(session.id)

    saved = app.get_session(session.id)
    assert saved.approved_write_project_ids == ["ace-one", "ace-two"]


def test_area_publish_commits_each_project_with_reviewed_files(tmp_path):
    from contextlib import nullcontext

    from autocoding_agent.application import AgentApplication

    root = tmp_path / "project"
    root.mkdir()
    published = []

    class Service:
        def preview(self):
            return {
                "branch": "main", "remote": "origin", "files": ["src/A.cs"],
                "fingerprint": "fp-1", "pending_push": False,
            }

        def publish(self, summary, fingerprint, files=None):
            published.append((summary, fingerprint, tuple(files or ())))
            return {"commit": "abc123", "branch": "main", "remote": "origin"}

    class Scheduler:
        def acquire(self, *args, **kwargs):
            return nullcontext()

        def reserve(self, *args, **kwargs):
            return nullcontext()

    app = object.__new__(AgentApplication)
    app._engine = SimpleNamespace(scheduler=Scheduler())
    app.git = lambda _root: Service()
    session = SimpleNamespace(
        area_id="ace-area",
        approved_write_project_ids=["ace-one"],
        project_roots={"ace-one": str(root)},
        implementation_report=SimpleNamespace(
            project_changed_paths={"ace-one": ("src/a.cs",)},
        ),
        task_state=SimpleNamespace(value="completed"),
    )
    app.get_session = lambda _session_id: session

    preview = app.git_preview("task")
    result = app.git_publish("task", "修改接口", preview["fingerprint"])

    assert preview["files"] == ["ace-one:src/A.cs"]
    assert published == [("修改接口", "fp-1", ("src/A.cs",))]
    assert result["projects"] == [{
        "project_id": "ace-one", "commit": "abc123",
        "branch": "main", "remote": "origin",
    }]
    assert result["partial"] is False


def test_partial_implementation_pauses_instead_of_completing(tmp_path):
    from test_agent_flows import ScriptedRuntime, _settings

    from autocoding_agent.application import build_application
    from autocoding_agent.core.models import AgentDecision, AgentStatus
    from autocoding_agent.model.task.state import TaskState

    first, second = tmp_path / "one", tmp_path / "two"
    (first / "src").mkdir(parents=True)
    (second / "src").mkdir(parents=True)
    (first / "src" / "A.cs").write_text("a", encoding="utf-8")
    (second / "src" / "B.cs").write_text("b", encoding="utf-8")

    proposal = ChangeProposal(
        summary="修改 A、B", changes=[
            ProposedChange(path="src/A.cs", project_id="ace-one", area="A",
                           current="a", proposed="A"),
            ProposedChange(path="src/B.cs", project_id="ace-two", area="B",
                           current="b", proposed="B"),
        ], expected_result="通过", impact=[], validation=[],
    )
    runtime = ScriptedRuntime(
        AgentDecision(
            status=AgentStatus.APPROVAL_REQUIRED, message="需要批准。",
            approval=ApprovalRequest(scope=ApprovalScope.MODIFY, reason="修改",
                                     proposal=proposal),
        ),
        AgentDecision(status=AgentStatus.COMPLETED, message="完成。"),
    )
    app = build_application(settings=_settings(tmp_path / "state"), runtime=runtime)

    pending = app.start(
        first, "修改 A、B 两个项目。",
        area_id="ace-area",
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
    )

    # 模拟实现只改了 A，B 未改。
    (first / "src" / "A.cs").write_text("A", encoding="utf-8")

    outcome = app.approve(pending.session_id)

    assert outcome.task_state == TaskState.PAUSED
