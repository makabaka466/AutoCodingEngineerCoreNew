"""开发流程自主恢复能力回归：阶段 1-6 的关键行为与文档真实案例。"""

from __future__ import annotations

from pathlib import Path

from autocoding_agent.application import build_application
from autocoding_agent.config import Settings
from autocoding_agent.core.models import (
    AgentDecision,
    AgentEvent,
    AgentMode,
    AgentStatus,
    ApprovalRequest,
    ApprovalScope,
    ChangeProposal,
    EventType,
    ProposedChange,
    RuntimeResult,
)
from autocoding_agent.core.policies import ExecutionPolicy
from autocoding_agent.core.runtime.models import RuntimeActivity, RuntimeEventKind
from autocoding_agent.core.state_machine.models import TaskState
from autocoding_agent.core.workflow import ResultKind, WorkflowAssessment, read_fingerprint
from autocoding_agent.model.database.query import DataQuery
from autocoding_agent.model.development.decision import (
    ImplementationReview,
    RequirementReview,
)
from autocoding_agent.ports.runtime import RuntimeInterruptedError, RuntimePolicyBlockedError
from autocoding_agent.services.approval.authorization import permission_path
from autocoding_agent.services.approval.snapshot import audit_implementation, snapshot_approval
from autocoding_agent.services.development.decisions import close_query_budget
from autocoding_agent.services.development.progress import evidence_progress


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        claude_command="test-claude", claude_model="test-model",
        data_dir=tmp_path / "state",
    )


def _write_rule(tool: str, path: Path | str) -> str:
    target = Path(path)
    if not target.is_absolute():
        target = Path.cwd() / target
    return f"{tool}({permission_path(target)})"


def _review(entries: dict[str, tuple[str, list[str], str | None]]) -> ImplementationReview:
    return ImplementationReview(requirements=[
        RequirementReview(
            change_id=change_id,
            status=status,
            evidence_paths=paths,
            remaining=remaining,
        )
        for change_id, (status, paths, remaining) in entries.items()
    ])


def _review_decision(
    *,
    entries: dict[str, tuple[str, list[str], str | None]],
    status: AgentStatus = AgentStatus.COMPLETED,
    message: str = "已完成逐需求核对。",
    changed_files: list[str] | None = None,
) -> AgentDecision:
    return AgentDecision(
        status=status,
        message=message,
        changed_files=changed_files or [],
        implementation_review=_review(entries),
    )


def _approval(paths: list[str], *, text: str = "") -> AgentDecision:
    changes = [
        ProposedChange(
            path=path, area=path, current="旧内容",
            proposed=("新内容 " + text).strip(),
        )
        for path in paths
    ]
    return AgentDecision(
        status=AgentStatus.APPROVAL_REQUIRED, message="请审阅修改方案。",
        approval=ApprovalRequest(
            scope=ApprovalScope.MODIFY, reason="按方案修改。",
            proposal=ChangeProposal(
                summary="修改指定文件。", changes=changes,
                expected_result="目标行为生效。",
            ),
        ),
    )


def _write_event(sink, run_id: str, path: str, tool_id: str) -> None:
    for kind in (RuntimeEventKind.TOOL_STARTED, RuntimeEventKind.TOOL_FINISHED):
        sink(RuntimeActivity(
            run_id=run_id, kind=kind, summary="写文件", tool_name="Edit",
            tool_use_id=tool_id, data={"path": path, "is_error": False},
        ))


class _Runtime:
    """按脚本执行 inspect/implement；记录每轮实际收到的工具与输入。"""

    def __init__(self, handler):
        self.turns = []
        self.handler = handler

    def run(self, turn):
        self.turns.append(turn)
        return self.handler(turn, len(self.turns))

    def run_observed(self, turn, run_id, event_sink):
        result = self.run(turn)
        if callable(result):
            result = result(run_id, event_sink)
        return result


def test_implement_mode_keeps_controlled_read_only_tools_and_scope(tmp_path: Path) -> None:
    policy = ExecutionPolicy().profile(AgentMode.IMPLEMENT)
    assert "Bash" in policy.tools
    assert "Bash(git diff:*)" in policy.allowed_tools
    assert "Bash(head:*)" in policy.allowed_tools
    assert "Bash(ace-db:*)" not in policy.allowed_tools

    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "service.py").write_text("value=1\n", encoding="utf-8")
    def handler(turn, n):
        if n == 1:
            return RuntimeResult(decision=_approval(["service.py"]), runtime_session_id="rt")
        def write(run_id, sink):
            (workspace / "service.py").write_text("value=2\n", encoding="utf-8")
            _write_event(sink, run_id, "service.py", "write-1")
            return RuntimeResult(
                decision=AgentDecision(
                    status=AgentStatus.COMPLETED, message="修改完成。",
                    changed_files=["service.py"],
                ),
                runtime_session_id="rt",
            )
        return write

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "把值改为 2")
    assert pending.status == AgentStatus.APPROVAL_REQUIRED
    app.approve(pending.session_id)
    implement_turn = runtime.turns[1]
    assert "No database queries or command execution." not in implement_turn.system_prompt
    assert "Implementation self-check tools" in implement_turn.system_prompt
    assert "git diff" in implement_turn.system_prompt
    assert _write_rule("Edit", workspace / "service.py") in implement_turn.allowed_tools
    assert "Edit" not in implement_turn.allowed_tools


def test_tail_block_before_any_write_auto_corrects_without_user_continue(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "service.py").write_text("value=1\n", encoding="utf-8")

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(decision=_approval(["service.py"]), runtime_session_id="rt")
        if n == 2:
            raise RuntimePolicyBlockedError(
                "ACE 拦截了一条不在只读白名单内的 Bash 命令。",
                policy="bounded_command", operation="Bash",
                reason="该命令不在本轮只读白名单内。", retryable=True,
                operation_detail="tail -n 40 service.py",
            )
        def success(run_id, sink):
            (workspace / "service.py").write_text("value=2\n", encoding="utf-8")
            _write_event(sink, run_id, "service.py", "write-1")
            _absolute_read_event(sink, run_id, "service.py")
            return RuntimeResult(
                decision=_review_decision(
                    entries={"R1": ("satisfied", ["service.py"], None)},
                    changed_files=["service.py"],
                ),
                runtime_session_id="rt",
            )
        return success

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "把值改为 2")
    outcome = app.approve(pending.session_id)
    session = app.get_session(pending.session_id)

    assert outcome.status == AgentStatus.COMPLETED
    assert session.task_state == TaskState.COMPLETED
    assert (workspace / "service.py").read_text(encoding="utf-8") == "value=2\n"
    assert len(runtime.turns) == 3
    implement_turn = runtime.turns[1]
    assert implement_turn.mode == AgentMode.IMPLEMENT
    assert _write_rule("Edit", workspace / "service.py") in implement_turn.allowed_tools
    assert _write_rule("Write", workspace / "service.py") in implement_turn.allowed_tools
    assert "Edit" not in implement_turn.allowed_tools
    assert "Write" not in implement_turn.allowed_tools
    assert any(
        event.type == EventType.AUTO_RECOVERY_STARTED
        and event.data.get("action") == "auto_correct"
        for event in session.events
    )
    assert not any(
        event.type == EventType.RECOVERY_REQUIRED for event in session.events
    )


def test_git_diff_block_after_all_edits_reconciles_read_only_and_completes(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "service.py").write_text("value=1\n", encoding="utf-8")

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(decision=_approval(["service.py"]), runtime_session_id="rt")
        if n == 2:
            def edited(run_id, sink):
                (workspace / "service.py").write_text("value=2\n", encoding="utf-8")
                _write_event(sink, run_id, "service.py", "write-1")
                raise RuntimePolicyBlockedError(
                    "ACE 拦截了一条不在只读白名单内的 Bash 命令。",
                    policy="bounded_command", operation="Bash",
                    reason="git diff 不在白名单内。", retryable=True,
                    operation_detail="git diff -- service.py",
                )
            return edited
        assert turn.mode == AgentMode.IMPLEMENT
        assert "Edit" not in turn.tools and "Write" not in turn.tools
        assert "只读核对" in turn.user_message
        def verify(run_id, sink):
            for kind in (RuntimeEventKind.TOOL_STARTED, RuntimeEventKind.TOOL_FINISHED):
                sink(RuntimeActivity(
                    run_id=run_id, kind=kind, summary="只读核对",
                    tool_name="Read", tool_use_id="read-1",
                    data={"path": "service.py", "is_error": False},
                ))
            return RuntimeResult(
                decision=_review_decision(
                    entries={"R1": ("satisfied", ["service.py"], None)},
                    message="已只读核对，修改完成。",
                    changed_files=["service.py"],
                ),
                runtime_session_id="rt",
            )
        return verify

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "把值改为 2")
    outcome = app.approve(pending.session_id)
    session = app.get_session(pending.session_id)

    assert outcome.status == AgentStatus.COMPLETED
    assert session.task_state == TaskState.COMPLETED
    assert len(runtime.turns) == 3
    assert session.implementation_report.changed_paths == ("service.py",)
    assert session.implementation_report.unverified_paths == ()
    assert any(
        event.type == EventType.AUTO_RECOVERY_STARTED
        and event.data.get("action") == "reconcile"
        for event in session.events
    )
    # 只读核对轮没有再次调用编辑工具。
    assert (workspace / "service.py").read_text(encoding="utf-8") == "value=2\n"


def test_partial_implementation_continues_remaining_files_in_original_approval(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "a.py").write_text("a=1\n", encoding="utf-8")
    (workspace / "b.py").write_text("b=1\n", encoding="utf-8")
    writes = {"a.py": 0, "b.py": 0}

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(
                decision=_approval(["a.py", "b.py"]), runtime_session_id="rt",
            )
        if n == 2:
            def first(run_id, sink):
                writes["a.py"] += 1
                (workspace / "a.py").write_text("a=2\n", encoding="utf-8")
                _write_event(sink, run_id, "a.py", "write-a")
                raise RuntimePolicyBlockedError(
                    "ACE 拦截了一条不在只读白名单内的 Bash 命令。",
                    policy="bounded_command", operation="Bash",
                    reason="git diff 不在白名单内。", retryable=True,
                )
            return first
        if n == 3:
            assert "只读核对" in turn.user_message
            assert "Edit" not in turn.tools and "Write" not in turn.tools
            def reconcile(run_id, sink):
                _absolute_read_event(sink, run_id, "a.py")
                return RuntimeResult(
                    decision=_review_decision(
                        entries={
                            "R1": ("satisfied", ["a.py"], None),
                            "R2": ("pending", [], "b.py 尚未修改"),
                        },
                        message="A 已落实，B 尚未开始。",
                    ),
                    runtime_session_id="rt",
                )
            return reconcile
        assert "尚未完成的需求项" in turn.user_message
        assert "b.py" in turn.user_message
        assert "不得重复修改已确认满足的需求" in turn.user_message
        assert _write_rule("Edit", workspace / "b.py") in turn.allowed_tools
        assert _write_rule("Edit", workspace / "a.py") not in turn.allowed_tools

        def second(run_id, sink):
            writes["b.py"] += 1
            (workspace / "b.py").write_text("b=2\n", encoding="utf-8")
            _write_event(sink, run_id, "b.py", "write-b")
            _absolute_read_event(sink, run_id, "a.py")
            _absolute_read_event(sink, run_id, "b.py")
            return RuntimeResult(
                decision=_review_decision(
                    entries={
                        "R1": ("satisfied", ["a.py"], None),
                        "R2": ("satisfied", ["b.py"], None),
                    },
                    message="两个文件都已完成。",
                    changed_files=["a.py", "b.py"],
                ),
                runtime_session_id="rt",
            )
        return second

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "同时修改两个文件")
    outcome = app.approve(pending.session_id)
    session = app.get_session(pending.session_id)

    assert outcome.status == AgentStatus.COMPLETED
    assert (workspace / "a.py").read_text(encoding="utf-8") == "a=2\n"
    assert (workspace / "b.py").read_text(encoding="utf-8") == "b=2\n"
    assert writes == {"a.py": 1, "b.py": 1}
    assert session.implementation_report.changed_paths == ("a.py", "b.py")
    assert session.implementation_report.partial is False
    assert session.pending_approval is None


def test_proposal_completeness_flags_missing_companion_files(tmp_path: Path) -> None:
    from autocoding_agent.model.development.session import AgentSession

    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "NewForm.cs").write_text("class NewForm {}", encoding="utf-8")
    (workspace / "NewForm.Designer.cs").write_text("class Designer {}", encoding="utf-8")
    session = AgentSession(workspace=str(workspace), goal="新增大箱号页面")

    incomplete = ApprovalRequest(
        scope=ApprovalScope.MODIFY, reason="新增页面",
        proposal=ChangeProposal(
            summary="新增大箱号页面",
            changes=[ProposedChange(
                path="NewForm.cs", area="窗体", current="不存在",
                proposed="新增窗体逻辑，并配套提交 NewForm.resx 资源文件。",
            )],
            expected_result="页面可用。",
        ),
    )
    issues = snapshot_approval(session, incomplete).issues
    assert any("NewForm.Designer.cs" in item for item in issues)
    assert any("NewForm.resx" in item for item in issues)

    complete = ApprovalRequest(
        scope=ApprovalScope.MODIFY, reason="新增页面",
        proposal=ChangeProposal(
            summary="新增大箱号页面",
            changes=[
                ProposedChange(path="NewForm.cs", area="窗体", current="不存在",
                               proposed="新增窗体逻辑。"),
                ProposedChange(path="NewForm.Designer.cs", area="布局", current="不存在",
                               proposed="新增控件布局。"),
                ProposedChange(path="NewForm.resx", area="资源", current="不存在",
                               proposed="新增窗体资源。"),
            ],
            expected_result="页面可用。",
        ),
    )
    assert snapshot_approval(session, complete).issues == ()


def test_incremental_approval_only_shows_new_scope_and_keeps_completed_work(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "old.py").write_text("old=1\n", encoding="utf-8")

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(
                decision=_approval(["old.py"]), runtime_session_id="rt",
            )
        if n == 2:
            def edit_old(run_id, sink):
                (workspace / "old.py").write_text("old=2\n", encoding="utf-8")
                _write_event(sink, run_id, "old.py", "write-old")
                return RuntimeResult(
                    decision=AgentDecision(
                        status=AgentStatus.APPROVAL_REQUIRED,
                        message="还需要新增 extra.py。",
                        changed_files=["old.py"],
                        approval=ApprovalRequest(
                            scope=ApprovalScope.MODIFY, reason="补充新增文件。",
                            proposal=ChangeProposal(
                                summary="继续完成方案",
                                changes=[
                                    ProposedChange(path="old.py", area="旧文件",
                                                   current="已修改", proposed="保持"),
                                    ProposedChange(path="extra.py", area="新文件",
                                                   current="不存在", proposed="新增"),
                                ],
                                expected_result="全部完成。",
                            ),
                        ),
                    ),
                    runtime_session_id="rt",
                )
            return edit_old
        assert _write_rule("Edit", workspace / "extra.py") in turn.allowed_tools
        assert _write_rule("Edit", workspace / "old.py") not in turn.allowed_tools
        def finish(run_id, sink):
            (workspace / "extra.py").write_text("extra=1\n", encoding="utf-8")
            _write_event(sink, run_id, "extra.py", "write-extra")
            _absolute_read_event(sink, run_id, "extra.py")
            return RuntimeResult(
                decision=_review_decision(
                    entries={"R1": ("satisfied", ["extra.py"], None)},
                    message="增量修改完成。",
                    changed_files=["extra.py"],
                ),
                runtime_session_id="rt",
            )
        return finish

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "确认旧文件修改")
    incremental = app.approve(pending.session_id)
    assert incremental.status == AgentStatus.APPROVAL_REQUIRED
    assert incremental.approval is not None
    assert [item.path for item in incremental.approval.proposal.changes] == ["extra.py"]
    assert "仅包含新增或变化的修改范围" in incremental.message

    # 为第二轮实施补齐真实工具事件：直接手工触发一次带事件的旧文件修改结果。
    final = app.approve(incremental.session_id)
    assert final.status == AgentStatus.COMPLETED
    assert (workspace / "old.py").read_text(encoding="utf-8") == "old=2\n"
    assert (workspace / "extra.py").read_text(encoding="utf-8") == "extra=1\n"


def test_technical_gap_is_self_repaired_but_business_question_remains(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()

    technical = AgentDecision(
        status=AgentStatus.NEEDS_INPUT, message="需要现场日志才能继续。",
        assessment=WorkflowAssessment(
            phase="waiting_input", reason="缺少现场日志。",
            user_questions=["请补充现场日志或异常记录以继续调查。"],
        ),
    )
    completed = AgentDecision(status=AgentStatus.COMPLETED, message="已自行查清代码路径。")
    runtime = _Runtime(lambda turn, n: RuntimeResult(
        decision=technical if n == 1 else completed, runtime_session_id="rt",
    ))
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    outcome = app.start(workspace, "定位保存页面")
    assert outcome.status == AgentStatus.COMPLETED
    assert len(runtime.turns) == 2
    assert "技术缺口" in runtime.turns[1].user_message
    assert "自行" in runtime.turns[1].user_message

    business = AgentDecision(
        status=AgentStatus.NEEDS_INPUT, message="需要确认删除方式。",
        assessment=WorkflowAssessment(
            phase="waiting_input", reason="业务效果不同。",
            user_questions=["按大箱号执行软失效还是物理删除？"],
        ),
    )
    runtime2 = _Runtime(lambda turn, n: RuntimeResult(
        decision=business, runtime_session_id="rt",
    ))
    app2 = build_application(settings=_settings(tmp_path / "b"), runtime=runtime2)
    outcome2 = app2.start(workspace, "按大箱号删除")
    assert outcome2.status == AgentStatus.NEEDS_INPUT
    assert len(runtime2.turns) == 1
    assert "软失效" in outcome2.message


def test_query_budget_closure_does_not_ask_user_for_logs() -> None:
    query = DataQuery(name="q", purpose="查状态", sql="SELECT 1")
    decision = AgentDecision(
        status=AgentStatus.QUERY_REQUIRED, message="继续查库。", queries=[query],
    )
    closed = close_query_budget(decision)
    assert closed.status == AgentStatus.COMPLETED
    assert closed.queries == []
    assert closed.assessment.result == ResultKind.PARTIAL
    assert "请补充现场日志" not in closed.message
    assert "不代表缺少你的输入" in closed.message

    business = AgentDecision(
        status=AgentStatus.QUERY_REQUIRED, message="继续查库。", queries=[query],
        assessment=WorkflowAssessment(
            phase="querying_database", reason="需要业务选择。",
            user_questions=["按软失效还是物理删除处理？"],
        ),
    )
    kept = close_query_budget(business)
    assert kept.status == AgentStatus.NEEDS_INPUT
    assert "软失效还是物理删除" in kept.message


def test_interrupted_with_all_planned_files_changed_is_not_marked_partial(tmp_path: Path) -> None:
    from autocoding_agent.model.approval.proposal import ChangeProposal as ModelProposal
    from autocoding_agent.model.development.session import AgentSession

    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "a.py").write_text("a=1\n", encoding="utf-8")
    session = AgentSession(workspace=str(workspace), goal="改文件")
    approval = ApprovalRequest(
        scope="modify", reason="改",
        proposal=ModelProposal(
            summary="改 a", expected_result="完成",
            changes=[ProposedChange(path="a.py", area="a", current="1", proposed="2")],
        ),
    )
    snapshot = snapshot_approval(session, approval)
    (workspace / "a.py").write_text("a=2\n", encoding="utf-8")
    session.events.append(AgentEvent(
        type=EventType.TOOL_FINISHED, message="写入完成", command_id="cmd",
        correlation_id="run", data={
            "tool_name": "Write", "tool_use_id": "write-a", "path": "a.py",
            "is_error": False, "content_sha256": read_fingerprint(workspace, "a.py"),
        },
    ))
    report = audit_implementation(session, snapshot, "cmd", interrupted=True)
    assert report.interrupted is True
    assert report.changed_paths == ("a.py",)
    assert report.partial is False

    (workspace / "a.py").write_text("a=1\n", encoding="utf-8")
    report2 = audit_implementation(session, snapshot, "cmd", interrupted=True)
    assert report2.partial is True


def test_evidence_progress_counts_new_verified_evidence_and_findings() -> None:
    from autocoding_agent.model.development.session import AgentSession

    session = AgentSession(workspace=".", goal="调查")
    before = evidence_progress(session)
    session.events.append(AgentEvent(
        type=EventType.DECISION_RECORDED, message="决策",
        data={"assessment": {
            "evidence": [{
                "kind": "query", "reference": "order_state",
                "project_id": None, "event_id": "evt-1", "verified": True,
            }],
            "confirmed": ["订单状态由上游写入方决定。"],
        }},
    ))
    after = evidence_progress(session)
    assert after > before
    assert any(kind == "evidence" for kind, _ in after)
    assert any(kind == "finding" for kind, _ in after)


def test_db_tool_audit_is_ingested_even_when_runtime_raises_after_query(
    tmp_path: Path, monkeypatch,
) -> None:
    import json
    from contextlib import contextmanager
    from types import SimpleNamespace

    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    audit_file = audit_dir / "tool.jsonl"
    audit_file.write_text(json.dumps({
        "kind": "query", "status": "succeeded", "tool": "query", "name": "order_state",
        "purpose": "核对订单状态", "datasource_id": "ds-test",
        "sql": "SELECT id FROM orders", "parameters": {}, "max_rows": 100,
        "source": {"datasource_id": "ds-test", "name": "Test DB",
                   "environment": "test", "schema_name": "dbo",
                   "database_type": "sqlserver"},
        "columns": ["id"], "rows": [{"id": 42}], "returned_rows": 1,
        "truncated": False, "redacted_columns": [],
    }, ensure_ascii=False) + "\n", encoding="utf-8")

    @contextmanager
    def fake_toolkit(_session, _settings, *, max_queries):
        yield SimpleNamespace(
            audit_path=audit_file, environment={},
            allowed_tools=("Bash(ace-db:*)",),
        )

    monkeypatch.setattr(
        "autocoding_agent.development.flow.database_toolkit", fake_toolkit,
    )
    workspace = tmp_path / "repo"
    workspace.mkdir()

    def handler(turn, n):
        raise RuntimeInterruptedError("runtime crashed after successful query")

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    outcome = app.start(workspace, "调查订单状态")
    session = app.get_session(outcome.session_id)
    assert any(
        event.type == EventType.DATABASE_QUERIES_EXECUTED
        for event in session.events
    )
    assert session.query_observations
    assert session.db_tool_query_calls == 1
    assert not audit_file.exists()


def test_user_stop_never_triggers_automatic_recovery() -> None:
    from autocoding_agent.services.task.recovery_policy import (
        FailureKind,
        RecoveryDecisionAction,
        evaluate,
    )

    decision = evaluate(
        None, AgentMode.IMPLEMENT,
        RuntimePolicyBlockedError(
            "blocked", policy="bounded_command", operation="Bash",
            reason="tail", retryable=True,
        ),
        None, stop_requested=True,
    )
    assert decision.action == RecoveryDecisionAction.STOP
    assert decision.kind == FailureKind.USER_STOP


def test_policy_blocked_activity_maps_to_recovering_progress_not_failure() -> None:
    from autocoding_agent.model.task.progress import ProgressPhase, ProgressWorkflow
    from autocoding_agent.services.task.progress import ProgressProjector

    event = ProgressProjector.from_runtime(
        RuntimeActivity(
            run_id="run", kind=RuntimeEventKind.POLICY_BLOCKED,
            summary="ACE blocked a Bash command.", tool_name="Bash",
            data={"reason": "该命令不在白名单内"},
        ),
        workflow=ProgressWorkflow.DEVELOPMENT, task_id="task", mode="implement",
    )
    assert event is not None
    assert event.phase == ProgressPhase.RECOVERING
    assert "调整调查方式" in event.label


def test_auto_recovery_event_renders_as_recovery_step_not_failure() -> None:
    from autocoding_agent.interfaces.analysis_trace import AnalysisTrace

    event = AgentEvent(
        type=EventType.AUTO_RECOVERY_STARTED,
        message="ACE selected automatic recovery: reconcile.",
        data={"action": "reconcile", "kind": "approved_implementation_interrupted",
              "reason": "已观察到全部文件变化，先只读核对。"},
    )
    trace = AnalysisTrace()
    assert trace.append([event]) is True
    steps = [step for section in trace.sections.values() for step in section.steps]
    assert len(steps) == 1
    assert steps[0].title == "自动恢复"
    assert steps[0].failed is False
    assert "只读核对" in steps[0].summary or "只读核对" in steps[0].detail


def _absolute_read_event(sink, run_id: str, path: str) -> None:
    for kind in (RuntimeEventKind.TOOL_STARTED, RuntimeEventKind.TOOL_FINISHED):
        sink(RuntimeActivity(
            run_id=run_id, kind=kind, summary="只读核对",
            tool_name="Read", tool_use_id="read-1",
            data={"path": path, "is_error": False},
        ))


def test_unverified_write_cannot_be_confirmed_without_read_evidence(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "service.py").write_text("v=1\n", encoding="utf-8")

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(decision=_approval(["service.py"]), runtime_session_id="rt")
        if n == 2:
            def partial_edit(run_id, sink):
                (workspace / "service.py").write_text("v=par\n", encoding="utf-8")
                sink(RuntimeActivity(
                    run_id=run_id, kind=RuntimeEventKind.TOOL_STARTED,
                    summary="写文件", tool_name="Edit", tool_use_id="write-1",
                    data={"path": "service.py"},
                ))
                raise RuntimePolicyBlockedError(
                    "blocked", policy="bounded_command", operation="Bash",
                    reason="git diff blocked", retryable=True,
                )
            return partial_edit
        assert "只读核对" in turn.user_message
        return RuntimeResult(
            decision=AgentDecision(
                status=AgentStatus.COMPLETED, message="自报完成，未读取文件。",
                changed_files=["service.py"],
            ),
            runtime_session_id="rt",
        )

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "修改 service.py")
    outcome = app.approve(pending.session_id)
    session = app.get_session(pending.session_id)

    assert outcome.task_state == TaskState.RECOVERY_REQUIRED
    assert session.implementation_report.unverified_paths == ("service.py",)
    assert session.implementation_report.verification[0].status == "unknown"
    assert session.implementation_report.partial is True
    assert (workspace / "service.py").read_text(encoding="utf-8") == "v=par\n"


def test_unverified_write_is_confirmed_with_read_and_conclusion_reference(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "service.py").write_text("v=1\n", encoding="utf-8")

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(decision=_approval(["service.py"]), runtime_session_id="rt")
        if n == 2:
            def partial_edit(run_id, sink):
                (workspace / "service.py").write_text("v=2\n", encoding="utf-8")
                sink(RuntimeActivity(
                    run_id=run_id, kind=RuntimeEventKind.TOOL_STARTED,
                    summary="写文件", tool_name="Edit", tool_use_id="write-1",
                    data={"path": "service.py"},
                ))
                raise RuntimePolicyBlockedError(
                    "blocked", policy="bounded_command", operation="Bash",
                    reason="git diff blocked", retryable=True,
                )
            return partial_edit
        def verify(run_id, sink):
            _absolute_read_event(sink, run_id, "service.py")
            return RuntimeResult(
                decision=_review_decision(
                    entries={"R1": ("satisfied", ["service.py"], None)},
                    message="已读取并确认完成。",
                    changed_files=["service.py"],
                ),
                runtime_session_id="rt",
            )
        return verify

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "修改 service.py")
    outcome = app.approve(pending.session_id)
    session = app.get_session(pending.session_id)

    assert outcome.status == AgentStatus.COMPLETED
    assert session.implementation_report.unverified_paths == ()
    assert "service.py" in session.implementation_report.write_fingerprints
    assert session.approved_execution is not None
    assert "Edit" not in runtime.turns[2].tools
    assert "Write" not in runtime.turns[2].tools
    assert "只读核对" in runtime.turns[2].user_message


def test_external_change_without_write_event_never_completes(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "service.py").write_text("v=1\n", encoding="utf-8")

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(decision=_approval(["service.py"]), runtime_session_id="rt")
        (workspace / "service.py").write_text("v=external\n", encoding="utf-8")
        return RuntimeResult(
            decision=AgentDecision(
                status=AgentStatus.COMPLETED, message="完成。",
                changed_files=["service.py"],
            ),
            runtime_session_id="rt",
        )

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "修改 service.py")
    outcome = app.approve(pending.session_id)
    session = app.get_session(pending.session_id)

    assert outcome.task_state == TaskState.RECOVERY_REQUIRED
    assert session.implementation_report.unattributed_paths == ("service.py",)
    assert session.implementation_report.verification[0].status == "external_change"


def test_self_reported_change_without_file_change_never_completes(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "service.py").write_text("v=1\n", encoding="utf-8")

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(decision=_approval(["service.py"]), runtime_session_id="rt")
        return RuntimeResult(
            decision=AgentDecision(
                status=AgentStatus.COMPLETED, message="自报已修改。",
                changed_files=["service.py"],
            ),
            runtime_session_id="rt",
        )

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "修改 service.py")
    outcome = app.approve(pending.session_id)
    session = app.get_session(pending.session_id)

    assert outcome.task_state != TaskState.COMPLETED
    assert session.implementation_report.unchanged_paths == ("service.py",)


def test_completed_file_exits_writable_set_and_blocked_rewrite_continues_remaining(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "a.py").write_text("a=1\n", encoding="utf-8")
    (workspace / "b.py").write_text("b=1\n", encoding="utf-8")
    writes = {"a.py": 0, "b.py": 0}

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(
                decision=_approval(["a.py", "b.py"]), runtime_session_id="rt",
            )
        if n == 2:
            def first(run_id, sink):
                writes["a.py"] += 1
                (workspace / "a.py").write_text("a=2\n", encoding="utf-8")
                _write_event(sink, run_id, "a.py", "write-a")
                raise RuntimePolicyBlockedError(
                    "blocked", policy="bounded_command", operation="Bash",
                    reason="git diff blocked", retryable=True,
                )
            return first
        if n == 3:
            assert "只读核对" in turn.user_message
            assert "Edit" not in turn.tools and "Write" not in turn.tools
            def reconcile(run_id, sink):
                _absolute_read_event(sink, run_id, "a.py")
                return RuntimeResult(
                    decision=_review_decision(
                        entries={
                            "R1": ("satisfied", ["a.py"], None),
                            "R2": ("pending", [], "b.py 尚未修改"),
                        },
                        message="A 已落实，B 尚未开始。",
                    ),
                    runtime_session_id="rt",
                )
            return reconcile
        if n == 4:
            assert _write_rule("Edit", workspace / "b.py") in turn.allowed_tools
            assert _write_rule("Edit", workspace / "a.py") not in turn.allowed_tools
            def rewrite_a(run_id, sink):
                sink(RuntimeActivity(
                    run_id=run_id, kind=RuntimeEventKind.TOOL_STARTED,
                    summary="重复写 A", tool_name="Edit", tool_use_id="write-a2",
                    data={"path": "a.py"},
                ))
                raise AssertionError("blocked write should stop this runtime call")
            return rewrite_a
        assert _write_rule("Edit", workspace / "b.py") in turn.allowed_tools
        assert _write_rule("Edit", workspace / "a.py") not in turn.allowed_tools
        assert "a.py" in turn.user_message and "b.py" in turn.user_message
        def second(run_id, sink):
            writes["b.py"] += 1
            (workspace / "b.py").write_text("b=2\n", encoding="utf-8")
            _write_event(sink, run_id, "b.py", "write-b")
            _absolute_read_event(sink, run_id, "a.py")
            _absolute_read_event(sink, run_id, "b.py")
            return RuntimeResult(
                decision=_review_decision(
                    entries={
                        "R1": ("satisfied", ["a.py"], None),
                        "R2": ("satisfied", ["b.py"], None),
                    },
                    message="完成剩余文件。",
                    changed_files=["a.py", "b.py"],
                ),
                runtime_session_id="rt",
            )
        return second

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "修改 A 和 B")
    outcome = app.approve(pending.session_id)
    session = app.get_session(pending.session_id)

    assert outcome.status == AgentStatus.COMPLETED
    assert writes == {"a.py": 1, "b.py": 1}
    assert (workspace / "a.py").read_text(encoding="utf-8") == "a=2\n"
    assert (workspace / "b.py").read_text(encoding="utf-8") == "b=2\n"
    assert "a.py" in session.implementation_report.blocked_write_paths


def test_external_change_between_partial_writes_is_detected(tmp_path: Path) -> None:
    from autocoding_agent.model.development.session import AgentSession
    from autocoding_agent.services.approval.snapshot import continuation_file_changes

    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "a.py").write_text("a=1\n", encoding="utf-8")
    (workspace / "b.py").write_text("b=1\n", encoding="utf-8")
    session = AgentSession(workspace=str(workspace), goal="修改 A 和 B")
    approval = ApprovalRequest(
        scope=ApprovalScope.MODIFY, reason="修改",
        proposal=ChangeProposal(
            summary="修改 A 和 B", expected_result="完成",
            changes=[
                ProposedChange(path="a.py", area="a", current="1", proposed="2"),
                ProposedChange(path="b.py", area="b", current="1", proposed="2"),
            ],
        ),
    )
    snapshot = snapshot_approval(session, approval)
    (workspace / "a.py").write_text("a=2\n", encoding="utf-8")
    session.events.append(AgentEvent(
        type=EventType.TOOL_FINISHED, message="写入完成", command_id="cmd-1",
        correlation_id="run-1", data={
            "tool_name": "Write", "tool_use_id": "write-a", "path": "a.py",
            "is_error": False, "content_sha256": read_fingerprint(workspace, "a.py"),
        },
    ))
    report = audit_implementation(session, snapshot, "cmd-1")
    assert "a.py" in report.write_fingerprints
    assert continuation_file_changes(session, snapshot, report) == []

    (workspace / "a.py").write_text("a=external\n", encoding="utf-8")
    differences = continuation_file_changes(session, snapshot, report)
    assert any("a.py" in item for item in differences)


def test_read_only_recovery_keeps_read_only_after_invalid_structured_result(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "service.py").write_text("v=1\n", encoding="utf-8")

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(decision=_approval(["service.py"]), runtime_session_id="rt")
        if n == 2:
            def edit(run_id, sink):
                (workspace / "service.py").write_text("v=2\n", encoding="utf-8")
                _write_event(sink, run_id, "service.py", "write-1")
                raise RuntimePolicyBlockedError(
                    "blocked", policy="bounded_command", operation="Bash",
                    reason="git diff blocked", retryable=True,
                )
            return edit
        if n == 3:
            assert "Edit" not in turn.tools and "Write" not in turn.tools
            raise RuntimePolicyBlockedError(
                "ACE rejected decision", policy="invalid_decision",
                operation="decision", reason="invalid json", retryable=True,
            )
        assert "Edit" not in turn.tools and "Write" not in turn.tools
        assert not any(rule.startswith(("Edit(", "Write(")) for rule in turn.allowed_tools)
        def verify(run_id, sink):
            _absolute_read_event(sink, run_id, "service.py")
            return RuntimeResult(
                decision=_review_decision(
                    entries={"R1": ("satisfied", ["service.py"], None)},
                    message="只读确认完成。",
                    changed_files=["service.py"],
                ),
                runtime_session_id="rt",
            )
        return verify

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "修改 service.py")
    outcome = app.approve(pending.session_id)

    assert outcome.status == AgentStatus.COMPLETED
    correction_turns = runtime.turns[2:]
    assert correction_turns and all(
        "Edit" not in turn.tools and "Write" not in turn.tools
        for turn in correction_turns
    )


def test_windows_permission_paths_are_absolute_anchored_and_escaped() -> None:
    pattern = permission_path(Path("C:/Repo/Service.py"))
    assert pattern == "//c/Repo/Service.py"
    escaped = permission_path(Path("C:/Repo/a[1].py"))
    assert escaped == r"//c/Repo/a\[1\].py"

def test_same_file_partial_requirements_stay_writable_until_satisfied(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "StorageScan.cs").write_text("// v0\n", encoding="utf-8")
    writes = {"count": 0}

    def approval_decision():
        return AgentDecision(
            status=AgentStatus.APPROVAL_REQUIRED, message="请审阅大箱号需求。",
            approval=ApprovalRequest(
                scope=ApprovalScope.MODIFY, reason="大箱号维护",
                proposal=ChangeProposal(
                    summary="大箱号维护功能",
                    changes=[
                        ProposedChange(
                            path="StorageScan.cs", area="输入控件",
                            current="只有箱号输入", proposed="增加主板码输入",
                        ),
                        ProposedChange(
                            path="StorageScan.cs", area="保存逻辑",
                            current="仅保存箱号", proposed="保存逻辑并增加重复数据校验",
                        ),
                    ],
                    expected_result="可维护大箱号并拦截重复数据。",
                ),
            ),
        )

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(decision=approval_decision(), runtime_session_id="rt")
        if n == 2:
            def first(run_id, sink):
                writes["count"] += 1
                (workspace / "StorageScan.cs").write_text(
                    "// stage1: 主板码输入已加\n", encoding="utf-8",
                )
                _write_event(sink, run_id, "StorageScan.cs", "write-1")
                raise RuntimePolicyBlockedError(
                    "blocked", policy="bounded_command", operation="Bash",
                    reason="git diff blocked", retryable=True,
                )
            return first
        if n == 3:
            assert "只读核对" in turn.user_message
            assert "R1" in turn.user_message and "R2" in turn.user_message
            assert "Edit" not in turn.tools and "Write" not in turn.tools
            def reconcile(run_id, sink):
                _absolute_read_event(sink, run_id, "StorageScan.cs")
                return RuntimeResult(
                    decision=_review_decision(
                        entries={
                            "R1": ("satisfied", ["StorageScan.cs"], None),
                            "R2": (
                                "partial", ["StorageScan.cs"],
                                "保存逻辑与重复数据校验尚未完成",
                            ),
                        },
                        message="主板码已完成，保存逻辑仍部分完成。",
                    ),
                    runtime_session_id="rt",
                )
            return reconcile
        assert _write_rule("Edit", workspace / "StorageScan.cs") in turn.allowed_tools
        assert "R2" in turn.user_message and "保存逻辑" in turn.user_message
        def second(run_id, sink):
            writes["count"] += 1
            (workspace / "StorageScan.cs").write_text(
                "// stage2: 保存与重复校验完成\n", encoding="utf-8",
            )
            _write_event(sink, run_id, "StorageScan.cs", "write-2")
            _absolute_read_event(sink, run_id, "StorageScan.cs")
            return RuntimeResult(
                decision=_review_decision(
                    entries={
                        "R1": ("satisfied", ["StorageScan.cs"], None),
                        "R2": ("satisfied", ["StorageScan.cs"], None),
                    },
                    message="两项需求均已落实。",
                    changed_files=["StorageScan.cs"],
                ),
                runtime_session_id="rt",
            )
        return second

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "新增主板码、保存逻辑与重复校验")
    outcome = app.approve(pending.session_id)
    session = app.get_session(pending.session_id)

    assert outcome.status == AgentStatus.COMPLETED
    assert writes["count"] == 2
    assert (workspace / "StorageScan.cs").read_text(encoding="utf-8").startswith("// stage2")
    statuses = {item.change_id: item.status for item in session.implementation_report.requirements}
    assert statuses == {"R1": "satisfied", "R2": "satisfied"}
    assert session.implementation_report.verification[0].status == "written"


def test_requirement_review_cannot_claim_satisfied_without_current_turn_read(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "service.py").write_text("v=1\n", encoding="utf-8")

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(decision=_approval(["service.py"]), runtime_session_id="rt")
        if n == 2:
            def edit(run_id, sink):
                (workspace / "service.py").write_text("v=2\n", encoding="utf-8")
                _write_event(sink, run_id, "service.py", "write-1")
                return RuntimeResult(
                    decision=_review_decision(
                        entries={"R1": ("satisfied", ["service.py"], None)},
                        message="自报已落实但本轮没有读取。",
                        changed_files=["service.py"],
                    ),
                    runtime_session_id="rt",
                )
            return edit
        return RuntimeResult(
            decision=_review_decision(
                entries={"R1": ("satisfied", ["service.py"], None)},
                message="仍未读取。",
                changed_files=["service.py"],
            ),
            runtime_session_id="rt",
        )

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "修改 service.py")
    outcome = app.approve(pending.session_id)
    session = app.get_session(pending.session_id)

    assert outcome.task_state == TaskState.RECOVERY_REQUIRED
    assert session.implementation_report.requirements[0].status == "uncertain"
    assert "本轮" in session.implementation_report.requirements[0].reason


def test_unchanged_requirement_can_complete_as_already_satisfied_with_read(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "service.py").write_text("already=ok\n", encoding="utf-8")

    def handler(turn, n):
        if n == 1:
            return RuntimeResult(decision=_approval(["service.py"]), runtime_session_id="rt")
        def verify(run_id, sink):
            _absolute_read_event(sink, run_id, "service.py")
            return RuntimeResult(
                decision=_review_decision(
                    entries={"R1": ("already_satisfied", ["service.py"], None)},
                    message="原代码已经满足需求，无需修改。",
                ),
                runtime_session_id="rt",
            )
        return verify

    runtime = _Runtime(handler)
    app = build_application(settings=_settings(tmp_path), runtime=runtime)
    pending = app.start(workspace, "确认原行为是否已满足")
    outcome = app.approve(pending.session_id)
    session = app.get_session(pending.session_id)

    assert outcome.status == AgentStatus.COMPLETED
    assert session.implementation_report.changed_paths == ()
    assert session.implementation_report.unchanged_paths == ("service.py",)
    assert session.implementation_report.requirements[0].status == "already_satisfied"
    assert session.implementation_report.verification[0].status == "unchanged"
