"""多根路径归属、校验、指纹与运行时挂载。"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from autocoding_agent.adapters.claude_code import _safe_path_hint
from autocoding_agent.core.search_policy import BoundedSearchGuard
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.investigation.assessment import WorkflowAssessment, WorkflowEvidence
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.progress import ProgressPhase
from autocoding_agent.services.incident.model_turn import _scope_mounts
from autocoding_agent.services.investigation.assessment import bind_assessment
from autocoding_agent.services.investigation.entry_verification import accept_entry
from autocoding_agent.services.investigation.path_resolution import validate_user_source_paths
from autocoding_agent.services.investigation.project_paths import read_fingerprint
from autocoding_agent.services.investigation.project_scope import (
    AmbiguousProjectPath,
    ProjectScope,
)


def make_session(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    (first / "src").mkdir(parents=True)
    (second / "src").mkdir(parents=True)
    (first / "src" / "Order.cs").write_text("class InterfaceOrder", encoding="utf-8")
    (second / "src" / "Order.cs").write_text("class MesOrder", encoding="utf-8")
    session = IncidentSession(
        workspace=str(first),
        problem="包装时提示没有有效测试记录",
        authorized_roots=[str(first), str(second)],
        candidate_project_ids=["ace-interface", "ace-mes"],
        project_roots={"ace-interface": str(first), "ace-mes": str(second)},
    )
    return session, first, second


def test_scope_attributes_absolute_paths_to_the_longest_root(tmp_path):
    session, _, second = make_session(tmp_path)
    scope = ProjectScope.from_session(session)

    located = scope.locate(str(second / "src" / "Order.cs"))

    assert located is not None
    assert located.entry.project_id == "ace-mes"
    assert located.relative == "src/Order.cs"


def test_scope_refuses_ambiguous_relative_paths(tmp_path):
    session, _, _ = make_session(tmp_path)
    scope = ProjectScope.from_session(session)

    with pytest.raises(AmbiguousProjectPath):
        scope.locate("src/Order.cs")


def test_user_paths_accept_every_authorized_root_and_reject_outside(tmp_path):
    session, first, second = make_session(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Leak.cs").write_text("class Leak", encoding="utf-8")

    validate_user_source_paths(
        [str(first), str(second)], f"请检查 {second / 'src' / 'Order.cs'}",
    )
    with pytest.raises(ValueError, match="不一致"):
        validate_user_source_paths(
            [str(first), str(second)], f"请检查 {outside / 'Leak.cs'}",
        )


def test_fingerprint_requires_a_unique_relative_path(tmp_path):
    session, first, second = make_session(tmp_path)

    assert read_fingerprint([str(first), str(second)], "src/Order.cs") is None
    second_sha = hashlib.sha256((second / "src" / "Order.cs").read_bytes()).hexdigest()
    assert read_fingerprint(
        [str(first), str(second)], str(second / "src" / "Order.cs"),
    ) == second_sha


def test_entry_accepts_second_project_and_records_project_id(tmp_path):
    session, _, second = make_session(tmp_path)
    entry = InvestigationEntry(
        kind="code",
        state="candidate",
        label="MES 包装页保存逻辑",
        source_paths=[str(second / "src" / "Order.cs")],
        reason="用户描述与 MES 页面行为一致。",
    )

    checked = accept_entry(session, entry)

    assert checked.source_paths == ["src/Order.cs"]
    assert checked.source_project_ids == ["ace-mes"]


def test_entry_rejects_paths_outside_authorized_roots(tmp_path):
    session, _, _ = make_session(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Leak.cs").write_text("class Leak", encoding="utf-8")
    entry = InvestigationEntry(
        kind="code",
        state="confirmed",
        label="越界文件",
        source_paths=[str(outside / "Leak.cs")],
        reason="测试越界。",
    )

    checked = accept_entry(session, entry)

    assert checked.state == "candidate"
    assert any("授权项目" in value for value in checked.conflicts)


def test_bind_assessment_verifies_second_project_read(tmp_path):
    session, _, second = make_session(tmp_path)
    target = second / "src" / "Order.cs"
    session.events.append(AgentEvent(
        type=EventType.TOOL_FINISHED,
        message="Read",
        data={
            "tool_name": "Read",
            "path": "src/Order.cs",
            "project_id": "ace-mes",
            "is_error": False,
            "content_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        },
    ))
    decision = SimpleNamespace(
        assessment=WorkflowAssessment(
            phase=ProgressPhase.ANALYZING_REQUEST,
            reason="核对 MES 写入。",
            evidence=[WorkflowEvidence(kind="code", reference=str(target))],
        ),
        status=SimpleNamespace(value="failed"),
    )

    checked = bind_assessment(session, decision, mode="inspect")

    assert checked.evidence[0].verified
    assert checked.evidence[0].project_id == "ace-mes"


def test_tool_paths_and_search_allow_only_mounted_roots(tmp_path):
    session, first, second = make_session(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Leak.cs").write_text("class Leak", encoding="utf-8")
    roots = [str(first.resolve()), str(second.resolve())]
    projects = {roots[0]: "ace-interface", roots[1]: "ace-mes"}

    hint, project_id = _safe_path_hint(
        str(second / "src" / "Order.cs"), roots[0], roots, projects,
    )
    assert hint == "src/Order.cs" and project_id == "ace-mes"
    blocked, project = _safe_path_hint(str(outside / "Leak.cs"), roots[0], roots, projects)
    assert blocked == "<OUTSIDE_WORKSPACE>" and project is None

    guard = BoundedSearchGuard(roots[0], roots)
    assert guard.inspect("glob", {"pattern": "**/*.cs", "path": roots[1]}) is None
    violation = guard.inspect("glob", {"pattern": "**/*.cs", "path": str(outside)})
    assert violation is not None


def test_scope_mounts_include_second_root_and_reserve_attachments(tmp_path):
    session, first, second = make_session(tmp_path)

    additional, root_projects, mounted = _scope_mounts(
        session, ProjectScope.from_session(session), [], [],
    )
    assert additional == [str(second.resolve())]
    assert mounted == [str(first.resolve()), str(second.resolve())]
    assert root_projects == {
        str(first.resolve()): "ace-interface",
        str(second.resolve()): "ace-mes",
    }

    additional, _, mounted = _scope_mounts(
        session, ProjectScope.from_session(session), [str(tmp_path / "attachments")], [],
    )
    assert additional == [str(second.resolve()), str(tmp_path / "attachments")]
    assert mounted == [str(first.resolve()), str(second.resolve())]


def test_scope_mounts_truncate_large_area_with_preferred_first(tmp_path):
    roots = []
    project_roots = {}
    candidates = []
    for index in range(6):
        root = tmp_path / f"project-{index}"
        root.mkdir()
        roots.append(str(root))
        project_roots[f"ace-p{index}"] = str(root)
        candidates.append(f"ace-p{index}")
    session = IncidentSession(
        workspace=roots[0],
        problem="大区域",
        authorized_roots=roots,
        candidate_project_ids=candidates,
        project_roots=project_roots,
        preferred_project_ids=["ace-p5"],
    )

    additional, _, mounted = _scope_mounts(
        session, ProjectScope.from_session(session),
        [str(tmp_path / "attach-a"), str(tmp_path / "attach-b")], [],
    )

    # 附件优先保留 2 个，区域只剩 3 个名额；优先项目必须排在前面。
    assert additional[:3] == [roots[5], roots[1], roots[2]]
    assert additional[3:] == [str(tmp_path / "attach-a"), str(tmp_path / "attach-b")]
    assert roots[0] in mounted
    assert roots[5] in mounted
    event = session.events[-1]
    assert event.type == EventType.PROJECT_SCOPE_MOUNTED
    assert "ace-p3" in event.data["omitted_project_ids"]
