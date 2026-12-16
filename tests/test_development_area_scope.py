"""区域诊断交接：开发只读预览携带项目范围，写入等待阶段 9。"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from test_agent_flows import ScriptedRuntime, _settings

from autocoding_agent.application import build_application
from autocoding_agent.core.models import AgentDecision, AgentStatus
from autocoding_agent.incident.models import (
    IncidentDecision,
    IncidentSession,
    IncidentStatus,
)
from autocoding_agent.model.approval.proposal import (
    ApprovalRequest,
    ApprovalScope,
    ChangeProposal,
    ProposedChange,
)
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.task.event import EventType
from autocoding_agent.model.task.state import TaskState
from autocoding_agent.services.approval.snapshot import snapshot_approval
from autocoding_agent.services.handoff.remediation import remediation_brief
from autocoding_agent.workspace_config import WorkspaceConfigStore


def test_remediation_brief_carries_area_scope_and_attribution(tmp_path):
    incident = IncidentSession(
        workspace=str(tmp_path / "one"),
        problem="包装时提示没有有效测试记录",
        area_id="ace-area-vehicle",
        project="ace-one",
        candidate_project_ids=["ace-one", "ace-two"],
        preferred_project_ids=["ace-one"],
        touched_project_ids=["ace-two"],
        expanded_project_ids=["ace-three"],
        project_roots={"ace-one": str(tmp_path / "one"), "ace-two": str(tmp_path / "two")},
        last_decision=IncidentDecision(
            status=IncidentStatus.COMPLETED,
            message="包装页读取有效测试记录，接口失效分支未写日志。",
            diagnosis="接口失效分支缺少日志，MES 读到失效记录。",
            recommended_actions=["在接口失效分支补充日志并修正状态写入。"],
        ),
    )

    brief = remediation_brief(incident, None)
    payload = json.loads(brief.rsplit("\n\n", 1)[-1])

    assert payload["area_id"] == "ace-area-vehicle"
    assert payload["candidate_project_ids"] == ["ace-one", "ace-two"]
    assert payload["touched_project_ids"] == ["ace-two"]
    assert payload["expanded_project_ids"] == ["ace-three"]
    assert payload["project_roots"]["ace-two"] == str(tmp_path / "two")
    assert "显式审批" in brief


def test_area_snapshot_plans_secondary_project_writes(tmp_path):
    first = tmp_path / "one"
    second = tmp_path / "two"
    (first / "src").mkdir(parents=True)
    (second / "src").mkdir(parents=True)
    (second / "src" / "Order.cs").write_text("class Order {}", encoding="utf-8")
    session = AgentSession(
        workspace=str(first), goal="区域开发",
        area_id="ace-area-vehicle",
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
    )
    proposal = ChangeProposal(
        summary="修改 MES 包装页。",
        changes=[ProposedChange(
            path="src/Order.cs", project_id="ace-two", area="MES 包装页",
            current="读取失效记录。", proposed="读取有效测试记录。",
        )],
        expected_result="包装失败提示消失。",
        impact=["仅 MES 项目"], validation=["包装流程回归"],
    )

    explicit = snapshot_approval(session, ApprovalRequest(
        scope=ApprovalScope.MODIFY, reason="需要修改", proposal=proposal,
    ))
    inferred = snapshot_approval(session, ApprovalRequest(
        scope=ApprovalScope.MODIFY, reason="需要修改",
        proposal=proposal.model_copy(update={"changes": [
            proposal.changes[0].model_copy(update={"project_id": None}),
        ]}),
    ))

    assert explicit.issues == ()
    assert explicit.planned_projects == ("ace-two",)
    assert [
        (item.project_id, item.path) for item in explicit.planned_changes
    ] == [("ace-two", "src/order.cs")]
    assert inferred.issues == ()
    assert [
        (item.project_id, item.path) for item in inferred.planned_changes
    ] == [("ace-two", "src/order.cs")]


def test_ambiguous_same_named_file_across_projects_is_rejected(tmp_path):
    first = tmp_path / "one"
    second = tmp_path / "two"
    for root in (first, second):
        (root / "src").mkdir(parents=True)
        (root / "src" / "Order.cs").write_text("class Order {}", encoding="utf-8")
    session = AgentSession(
        workspace=str(first), goal="区域开发",
        area_id="ace-area-vehicle",
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
    )
    proposal = ChangeProposal(
        summary="修改 Order.cs。",
        changes=[ProposedChange(
            path="src/Order.cs", project_id=None, area="MES 包装页",
            current="旧", proposed="新",
        )],
        expected_result="ok", impact=["仅 MES"], validation=["回归"],
    )
    snapshot = snapshot_approval(session, ApprovalRequest(
        scope=ApprovalScope.MODIFY, reason="需要修改", proposal=proposal,
    ))
    assert snapshot.planned_changes == ()
    assert any("多个项目" in issue for issue in snapshot.issues)


def test_area_development_start_resolves_area_without_explicit_roots(tmp_path):
    data_dir = tmp_path / "state"
    first = tmp_path / "one"
    second = tmp_path / "two"
    (first / "src").mkdir(parents=True)
    (second / "src").mkdir(parents=True)
    store = WorkspaceConfigStore(data_dir)
    p1 = store.save_project("接口项目", first)
    p2 = store.save_project("MES 客户端", second)
    area = store.save_area("车载", [p1.id, p2.id])

    runtime = ScriptedRuntime(AgentDecision(
        status=AgentStatus.NEEDS_INPUT, message="请确认。",
    ))
    app = build_application(settings=_settings(data_dir), runtime=runtime)

    app.start(
        first, "区域开发。", None,
        area_id=area.id, preferred_project_ids=[p1.id],
    )

    turn = runtime.turns[0]
    assert str(second.resolve()) in turn.additional_dirs
    assert turn.root_projects[str(second.resolve())] == p2.id
    assert "<project_scope>" in turn.system_prompt


def test_area_development_start_mounts_candidate_roots(tmp_path):
    first = tmp_path / "one"
    second = tmp_path / "two"
    (first / "src").mkdir(parents=True)
    (second / "src").mkdir(parents=True)
    runtime = ScriptedRuntime(AgentDecision(
        status=AgentStatus.NEEDS_INPUT, message="请确认是否继续。",
    ))
    app = build_application(settings=_settings(tmp_path / "state"), runtime=runtime)

    app.start(
        first, "只读核对包装流程。", None,
        area_id="ace-area-vehicle",
        candidate_project_ids=["ace-one", "ace-two"],
        preferred_project_ids=["ace-one"],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
        authorized_roots=[str(first), str(second)],
        touched_project_ids=["ace-two"],
    )

    turn = runtime.turns[0]
    assert str(second.resolve()) in turn.additional_dirs
    assert turn.workspace_roots == [str(first.resolve()), str(second.resolve())]
    assert turn.root_projects[str(second.resolve())] == "ace-two"
    assert "<project_scope>" in turn.system_prompt


def test_area_development_updates_preferred_projects_between_turns(tmp_path):
    data_dir = tmp_path / "state"
    first, second = tmp_path / "one", tmp_path / "two"
    for root in (first, second):
        (root / "src").mkdir(parents=True)
    store = WorkspaceConfigStore(data_dir)
    p1 = store.save_project("接口项目", first)
    p2 = store.save_project("MES 客户端", second)
    area = store.save_area("车载", [p1.id, p2.id])
    runtime = ScriptedRuntime(
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="请确认。"),
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="继续确认。"),
    )
    app = build_application(settings=_settings(data_dir), runtime=runtime)

    outcome = app.start(
        first, "区域开发。", None,
        area_id=area.id, preferred_project_ids=[p1.id],
    )
    session = app.get_session(outcome.session_id)
    snapshot = (
        session.workspace, session.project, session.authorized_roots,
        dict(session.project_roots), session.area_id,
    )

    app.update_project_scope(session.id, [p2.id])

    updated = app.get_session(session.id)
    assert updated.preferred_project_ids == [p2.id]
    assert (
        updated.workspace, updated.project, updated.authorized_roots,
        updated.project_roots, updated.area_id,
    ) == snapshot
    assert updated.events[-1].type == EventType.PROJECT_SCOPE_UPDATED

    app.send(session.id, "继续区域开发。")
    scope_prompt = runtime.turns[1].system_prompt.split("<project_scope>", 1)[1]
    p2_line = next(
        line for line in scope_prompt.splitlines() if line.startswith(f"- {p2.id} ")
    )
    assert "preferred" in p2_line


def test_area_scope_update_rejects_unknown_and_non_area(tmp_path):
    app = build_application(
        settings=_settings(tmp_path / "state"),
        runtime=ScriptedRuntime(),
    )
    area_session = AgentSession(
        id=str(uuid4()), workspace=str(tmp_path), goal="区域开发",
        area_id="ace-area", authorized_roots=[str(tmp_path)],
        project_roots={"ace-one": str(tmp_path)},
        candidate_project_ids=["ace-one"],
        status=AgentStatus.NEEDS_INPUT,
        last_decision=AgentDecision(status=AgentStatus.NEEDS_INPUT, message="等待。"),
    )
    plain_session = AgentSession(
        id=str(uuid4()), workspace=str(tmp_path), goal="单项目开发",
        status=AgentStatus.NEEDS_INPUT,
        last_decision=AgentDecision(status=AgentStatus.NEEDS_INPUT, message="等待。"),
    )
    app._engine.sessions.create(area_session)
    app._engine.sessions.create(plain_session)

    with pytest.raises(ValueError, match="不属于当前区域"):
        app.update_project_scope(area_session.id, ["ace-two"])
    with pytest.raises(ValueError, match="只有区域任务"):
        app.update_project_scope(plain_session.id, ["ace-one"])


def test_area_scope_change_invalidates_pending_approval(tmp_path):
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
        project="ace-one", area_id="ace-area",
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
        candidate_project_ids=["ace-one", "ace-two"],
        preferred_project_ids=["ace-one"],
        approved_write_project_ids=["ace-one"],
        task_state=TaskState.WAITING_MODIFY_APPROVAL,
        status=AgentStatus.APPROVAL_REQUIRED,
        last_decision=AgentDecision(
            status=AgentStatus.APPROVAL_REQUIRED, message="请审批",
            approval=approval,
        ),
    )
    session.pending_approval = approval
    session.pending_approval_snapshot = snapshot_approval(session, approval)
    app = build_application(
        settings=_settings(tmp_path / "state"), runtime=ScriptedRuntime(),
    )
    app._engine.sessions.create(session)

    app.update_project_scope(session.id, ["ace-two"])

    saved = app.get_session(session.id)
    assert saved.preferred_project_ids == ["ace-two"]
    assert saved.pending_approval is None
    assert saved.pending_approval_snapshot is None
    assert saved.task_state == TaskState.PAUSED
    assert saved.status == AgentStatus.FAILED
    assert "原待审方案已失效" in saved.last_decision.message
    assert saved.approved_write_project_ids == ["ace-one"]
