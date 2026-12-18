"""Deterministic acceptance tests for the stateful Agent kernel."""

from __future__ import annotations

import json
import re
from collections import deque
from pathlib import Path

import pytest
from pydantic import ValidationError

from autocoding_agent.adapters.capability_store import CapabilityStore
from autocoding_agent.adapters.json_session_store import JsonSessionStore
from autocoding_agent.adapters.sqlite_task_store import SQLiteTaskStore
from autocoding_agent.application import AgentApplication, build_application
from autocoding_agent.config import Settings
from autocoding_agent.core.hermes import (
    HermesSkillRequest,
    HermesSkillResult,
    HermesSkillSummary,
)
from autocoding_agent.core.models import (
    AgentDecision,
    AgentEvent,
    AgentMode,
    AgentSession,
    AgentStatus,
    ApprovalRequest,
    ApprovalScope,
    CapabilityDraft,
    ChangeProposal,
    ChatMessage,
    EventType,
    ImplementationReview,
    MessageAttachment,
    ProposedChange,
    RequirementReview,
    RuntimeResult,
    RuntimeTurn,
)
from autocoding_agent.core.progress import ProgressPhase
from autocoding_agent.core.runtime.models import RuntimeActivity, RuntimeEventKind
from autocoding_agent.core.state_machine.models import TaskState
from autocoding_agent.core.workflow import ResultKind
from autocoding_agent.database_models import DataQuery, QueryResult
from autocoding_agent.incident.models import (
    IncidentCompletionKind,
    IncidentDecision,
    IncidentSession,
    IncidentStatus,
)
from autocoding_agent.knowledge_rag.models import (
    KnowledgeDomain,
    KnowledgeHit,
    KnowledgeRetrievalResult,
    KnowledgeSourceType,
)
from autocoding_agent.ports.runtime import RuntimePolicyBlockedError

pytestmark = pytest.mark.usefixtures("development_knowledge")


class ScriptedRuntime:
    """Return predetermined decisions while retaining every host/runtime contract."""

    def __init__(self, *decisions: AgentDecision, runtime_session_id: str = "runtime-1") -> None:
        self._decisions = deque(decisions)
        self.runtime_session_id = runtime_session_id
        self.turns: list[RuntimeTurn] = []

    def run(self, turn: RuntimeTurn) -> RuntimeResult:
        self.turns.append(turn.model_copy(deep=True))
        if not self._decisions:
            raise AssertionError("The test did not script a decision for this runtime turn.")
        return RuntimeResult(
            decision=self._decisions.popleft(),
            runtime_session_id=self.runtime_session_id,
        )


class EditingScriptedRuntime(ScriptedRuntime):
    """模拟实施轮真实写入并发出宿主可观测工具事件，避免仅靠自报完成。"""

    def __init__(self, *decisions: AgentDecision, write_paths=(), **kwargs) -> None:
        super().__init__(*decisions, **kwargs)
        self.write_paths = tuple(write_paths)

    def run_observed(self, turn: RuntimeTurn, run_id, event_sink) -> RuntimeResult:
        result = self.run(turn)
        if turn.mode == AgentMode.IMPLEMENT:
            paths = list(result.decision.changed_files) or list(self.write_paths)
            paths = list(dict.fromkeys(paths))
            for index, path in enumerate(paths):
                target = Path(turn.workspace) / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("updated by scripted runtime\n", encoding="utf-8")
                for kind in (RuntimeEventKind.TOOL_STARTED, RuntimeEventKind.TOOL_FINISHED):
                    event_sink(RuntimeActivity(
                        run_id=run_id, kind=kind, summary="写文件", tool_name="Edit",
                        tool_use_id=f"edit-{index}", data={"path": path, "is_error": False},
                    ))
            requirements = [
                (change_id, target)
                for change_id, target in re.findall(
                    r"^- (R\d+) \[([^\]]+)\]", turn.user_message, flags=re.M,
                )
            ]
            requirement_paths = []
            for _, target in requirements:
                raw = target.strip().replace("\\", "/")
                if ":" in raw and not re.match(r"^[A-Za-z]:/", raw):
                    raw = raw.partition(":")[2]
                requirement_paths.append(raw)
            for index, path in enumerate(dict.fromkeys([*paths, *requirement_paths])):
                if not (Path(turn.workspace) / path).is_file():
                    continue
                for kind in (RuntimeEventKind.TOOL_STARTED, RuntimeEventKind.TOOL_FINISHED):
                    event_sink(RuntimeActivity(
                        run_id=run_id, kind=kind, summary="读取核对", tool_name="Read",
                        tool_use_id=f"read-{index}",
                        data={"path": path, "is_error": False},
                    ))
            if (
                result.decision.implementation_review is None
                and result.decision.status in {AgentStatus.COMPLETED, AgentStatus.APPROVAL_REQUIRED}
                and requirements
            ):
                entries = []
                for change_id, path in zip(
                    (item[0] for item in requirements), requirement_paths, strict=True,
                ):
                    if not (Path(turn.workspace) / path).is_file():
                        continue
                    entries.append(RequirementReview(
                        change_id=change_id,
                        status="satisfied" if path in paths else "already_satisfied",
                        evidence_paths=[path],
                    ))
                if entries:
                    result.decision.implementation_review = ImplementationReview(
                        requirements=entries,
                    )
        return result


class FakeDatabase:
    def __init__(self) -> None:
        self.queries: list[DataQuery] = []
        self.describe_calls = 0

    def describe_schema(self) -> str:
        self.describe_calls += 1
        return "orders(id INTEGER, status TEXT)"

    def execute(self, query: DataQuery) -> QueryResult:
        self.queries.append(query)
        return QueryResult(
            query_name=query.name,
            columns=["id", "status"],
            rows=[{"id": 42, "status": "stuck"}],
            returned_rows=1,
        )


class FakeHermesSkills:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.requests: list[HermesSkillRequest] = []

    def available_skills(self) -> list[HermesSkillSummary]:
        return [
            HermesSkillSummary(
                name="debug-method",
                category="software-development",
                description="Trace causal evidence before proposing a fix.",
            )
        ]

    def invoke(self, request: HermesSkillRequest) -> HermesSkillResult:
        self.requests.append(request)
        if self.fail:
            raise RuntimeError("Hermes model is not configured. token=provider-secret")
        return HermesSkillResult(
            skill=request.skill,
            category="software-development",
            question=request.question,
            output="Use a timeline, isolate the first divergent state, then verify the fix.",
            duration_ms=12,
        )


class StubKnowledgeRetriever:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    def retrieve(
        self,
        query: str,
        *,
        domain: KnowledgeDomain,
        project: str | None = None,
        projects: list[str] | None = None,
        workspace_id: str | None = None,
        limit: int = 6,
    ) -> KnowledgeRetrievalResult:
        if self.fail:
            raise RuntimeError("simulated retrieval outage")
        assert domain == KnowledgeDomain.DEVELOPMENT
        assert project == "生物"
        assert workspace_id
        assert limit == 6
        return KnowledgeRetrievalResult(
            query=query,
            embedding_model="fake-hash-embedding-v1",
            simulated=True,
            hits=[
                KnowledgeHit(
                    chunk_id="chunk-development-1",
                    document_id="document-development-1",
                    title="MES page lookup",
                    heading_path="Page location",
                    content="Use the Menu URL as a relative source-location hint.",
                    source_path="knowledge/development/生物/生物.md",
                    source_type=KnowledgeSourceType.PROJECT,
                    domain=KnowledgeDomain.DEVELOPMENT,
                    project="生物",
                    score=0.031,
                )
            ],
        )


def _settings(data_dir: Path) -> Settings:
    return Settings(
        claude_command="claude-test.exe",
        claude_model="test-model",
        claude_timeout_seconds=30,
        data_dir=data_dir,
        max_budget_usd=None,
    )


def _app(data_dir: Path, runtime: ScriptedRuntime) -> AgentApplication:
    return build_application(settings=_settings(data_dir), runtime=runtime)


def test_development_query_budget_returns_partial_analysis(tmp_path: Path) -> None:
    query = DataQuery(name="order_state", purpose="核对状态。", sql="SELECT id FROM orders")
    request = AgentDecision(status=AgentStatus.QUERY_REQUIRED, message="查状态。", queries=[query])
    runtime = ScriptedRuntime(
        request.model_copy(deep=True), request.model_copy(deep=True),
        AgentDecision(status=AgentStatus.COMPLETED, message="尚缺现场日志，当前仅有候选原因。"),
    )
    database = FakeDatabase()
    settings = _settings(tmp_path / "state").model_copy(update={"database_max_query_rounds": 1})
    app = build_application(settings=settings, runtime=runtime, database=database)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    outcome = app.start(workspace, "调查订单状态。")
    assert outcome.status == AgentStatus.COMPLETED
    assert outcome.assessment.result == ResultKind.PARTIAL
    assert len(database.queries) == 1
    assert len(runtime.turns) == 3
    assert "budget" in runtime.turns[-1].user_message
    assert len(outcome.query_observations) == 1


def test_evidence_progress_counts_only_new_content(tmp_path: Path) -> None:
    """重复读取同一内容不算进展，否则预算延长会被无限触发。"""
    from autocoding_agent.services.development.progress import evidence_progress

    runtime = ScriptedRuntime(
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="请补充订单号"),
    )
    app = _app(tmp_path / "state", runtime)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    outcome = app.start(workspace, "核对业务数据。")
    session = app.get_session(outcome.session_id)

    base = evidence_progress(session)
    session.events.append(AgentEvent(
        type=EventType.TOOL_FINISHED, message="read", actor="runtime",
        data={"path": "a.py", "content_sha256": "h1", "is_error": False},
    ))
    after_first = evidence_progress(session)
    assert ("a.py", "h1") in after_first
    assert after_first > base

    # 同一路径同一指纹再次读取，进展集合不增长。
    session.events.append(AgentEvent(
        type=EventType.TOOL_FINISHED, message="read again", actor="runtime",
        data={"path": "a.py", "content_sha256": "h1", "is_error": False},
    ))
    assert evidence_progress(session) == after_first

    # 文件内容变化就是新证据。
    session.events.append(AgentEvent(
        type=EventType.TOOL_FINISHED, message="read changed", actor="runtime",
        data={"path": "a.py", "content_sha256": "h2", "is_error": False},
    ))
    assert evidence_progress(session) > after_first


def test_development_extends_the_model_call_budget_when_evidence_advances(
    tmp_path: Path, monkeypatch,
) -> None:
    """撞到模型调用上限后，若证据确有新增，应自动延长而不是暂停。"""
    calls = {"n": 0}

    def advancing_progress(_session):
        calls["n"] += 1
        return frozenset({(f"file{calls['n']}", "hash")})

    monkeypatch.setattr(
        "autocoding_agent.development.flow.evidence_progress", advancing_progress,
    )

    class ExtendingRuntime:
        def __init__(self) -> None:
            self.turns: list[RuntimeTurn] = []

        def run(self, turn: RuntimeTurn) -> RuntimeResult:
            self.turns.append(turn)
            if len(self.turns) == 1:
                raise RuntimePolicyBlockedError(
                    "本轮模型调用已达上限。",
                    policy="model_call_budget",
                    operation="model",
                    reason="model calls exceeded 100",
                    retryable=False,
                )
            return RuntimeResult(
                decision=AgentDecision(
                    status=AgentStatus.NEEDS_INPUT, message="继续核对订单号。",
                ),
                runtime_session_id="extended-run",
            )

    runtime = ExtendingRuntime()
    app = build_application(settings=_settings(tmp_path / "state"), runtime=runtime)
    workspace = tmp_path / "repo"
    workspace.mkdir()

    outcome = app.start(workspace, "调查订单状态。")

    assert len(runtime.turns) == 2
    assert outcome.status == AgentStatus.NEEDS_INPUT
    session = app.get_session(outcome.session_id)
    extensions = [
        event for event in session.events
        if event.data.get("policy") == "model_call_budget_extension"
    ]
    assert len(extensions) == 1
    assert "自动延长" in runtime.turns[1].user_message


def test_development_repairs_a_failed_read_only_query_without_pausing(tmp_path: Path) -> None:
    """单条 SQL 语法错误应回灌模型自动纠正，而不是让整条命令失败。"""

    class FailingOnceDatabase(FakeDatabase):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def execute(self, query: DataQuery) -> QueryResult:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError(
                    "[42000] [Microsoft][ODBC Driver 17 for SQL Server][SQL Server]"
                    "关键字 'DISTINCT' 附近有语法错误。 (156)"
                )
            return super().execute(query)

    query = DataQuery(name="workshop_val", purpose="确认车间取值。", sql="SELECT id FROM orders")
    request = AgentDecision(
        status=AgentStatus.QUERY_REQUIRED, message="查车间取值。", queries=[query],
    )
    runtime = ScriptedRuntime(
        request.model_copy(deep=True), request.model_copy(deep=True),
        AgentDecision(status=AgentStatus.COMPLETED, message="已按修正后的查询确认取值。"),
    )
    database = FailingOnceDatabase()
    app = build_application(
        settings=_settings(tmp_path / "state"), runtime=runtime, database=database,
    )
    workspace = tmp_path / "repo"
    workspace.mkdir()

    outcome = app.start(workspace, "调查车间取值。")

    assert outcome.status == AgentStatus.COMPLETED
    assert database.calls == 2
    assert app.get_session(outcome.session_id).query_repair_rounds == 1
    failed = [event for event in outcome.events if event.type == EventType.DATABASE_QUERY_FAILED]
    assert len(failed) == 1
    assert failed[0].data["failed_query"] == "workshop_val"
    assert "DISTINCT" in failed[0].data["error"]
    # 纠错提示必须把数据库错误回灌给模型，并禁止让用户手工执行 SQL。
    repair_turn = runtime.turns[1].user_message
    assert "DISTINCT" in repair_turn
    assert "Do not ask the user to run SQL" in repair_turn


def test_development_stops_querying_after_the_repair_budget_is_exhausted(
    tmp_path: Path,
) -> None:
    """纠错额度用尽后应带着已有证据继续，而不是无限重试或整条命令失败。"""

    class AlwaysFailingDatabase(FakeDatabase):
        def execute(self, query: DataQuery) -> QueryResult:
            raise RuntimeError("[42000] 关键字 'DISTINCT' 附近有语法错误。 (156)")

    query = DataQuery(name="workshop_val", purpose="确认车间取值。", sql="SELECT id FROM orders")
    request = AgentDecision(
        status=AgentStatus.QUERY_REQUIRED, message="查车间取值。", queries=[query],
    )
    runtime = ScriptedRuntime(
        request.model_copy(deep=True), request.model_copy(deep=True),
        AgentDecision(status=AgentStatus.COMPLETED, message="按已有代码证据给出结论，标注缺口。"),
    )
    app = build_application(
        settings=_settings(tmp_path / "state"), runtime=runtime,
        database=AlwaysFailingDatabase(),
    )
    workspace = tmp_path / "repo"
    workspace.mkdir()

    outcome = app.start(workspace, "调查车间取值。")

    assert outcome.status == AgentStatus.COMPLETED
    assert len(runtime.turns) == 3
    assert app.get_session(outcome.session_id).query_repair_rounds == 2
    assert "correction budget is exhausted" in runtime.turns[2].user_message
    assert "Do not request more queries" in runtime.turns[2].user_message


def _capability(title: str = "Trace upload consistency") -> CapabilityDraft:
    return CapabilityDraft(
        title=title,
        summary="Trace both writes before choosing a transaction boundary.",
        triggers=["One of two related writes is missing."],
        method=["Trace the caller and both persistence operations."],
        validation=["Exercise the partial-failure case."],
        risks=["Do not assume both stores share one transaction."],
    )


def _completed(message: str = "Task completed.", *, changed: bool = False) -> AgentDecision:
    return AgentDecision(
        status=AgentStatus.COMPLETED,
        message=message,
        changed_files=["src/upload_service.py"] if changed else [],
        test_summary="Focused test passed." if changed else None,
        capability=_capability(),
    )


def _approval(scope: ApprovalScope) -> AgentDecision:
    proposal = (
        ChangeProposal(
            summary="Make the upload write atomic without changing the public API.",
            changes=[
                ProposedChange(
                    path="src/upload_service.py",
                    area="upload persistence",
                    current="The two related writes can succeed independently.",
                    proposed="Write both records within one transaction boundary.",
                )
            ],
            expected_result="A failed second write cannot leave partial upload state.",
            impact=["The public upload response remains unchanged."],
            validation=["Exercise success and second-write failure cases."],
            preview_markdown="`save_primary()` and `save_metadata()` run in one transaction.",
        )
        if scope == ApprovalScope.MODIFY
        else None
    )
    return AgentDecision(
        status=AgentStatus.APPROVAL_REQUIRED,
        message=f"Approval is needed for {scope.value}.",
        approval=ApprovalRequest(
            scope=scope,
            reason="The next step has a side effect.",
            proposed_actions=["Perform the exact requested action."],
            proposal=proposal,
        ),
    )


def test_multi_turn_clarification_preserves_full_history(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runtime = ScriptedRuntime(
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="Which behavior is wrong?"),
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="Which endpoint shows it?"),
        _completed(),
    )
    app = _app(tmp_path / "state", runtime)

    progress = []
    first = app.start(
        workspace,
        "Please optimize this project.",
        project="生物",
        progress_sink=progress.append,
    )
    second = app.send(first.session_id, "The upload behavior is wrong.")
    final = app.send(first.session_id, "POST /upload succeeds but testMod is missing.")

    assert [first.status, second.status, final.status] == [
        AgentStatus.NEEDS_INPUT,
        AgentStatus.NEEDS_INPUT,
        AgentStatus.COMPLETED,
    ]
    assert runtime.turns[0].history == []
    assert [message.content for message in runtime.turns[1].history] == [
        "Please optimize this project.",
        "Which behavior is wrong?",
    ]
    assert [message.content for message in runtime.turns[2].history] == [
        "Please optimize this project.",
        "Which behavior is wrong?",
        "The upload behavior is wrong.",
        "Which endpoint shows it?",
    ]
    assert all(turn.runtime_session_id == "runtime-1" for turn in runtime.turns[1:])
    event_types = [event.type for event in final.events]
    assert event_types.count(EventType.INPUT_REQUIRED) == 2
    assert event_types.count(EventType.TASK_COMPLETED) == 1
    assert event_types.count(EventType.CAPABILITY_SAVED) == 1
    assert final.task_state == TaskState.COMPLETED
    state_transitions = [
        (event.data["from"], event.data["to"])
        for event in final.events
        if event.type == EventType.STATE_TRANSITIONED
    ]
    assert state_transitions == [
        ("created", "inspecting"),
        ("inspecting", "waiting_input"),
        ("waiting_input", "inspecting"),
        ("inspecting", "waiting_input"),
        ("waiting_input", "inspecting"),
        ("inspecting", "completed"),
    ]
    assert app.get_session(first.session_id).project == "生物"
    assert "selected the knowledge project '生物'" in runtime.turns[0].system_prompt
    assert [event.phase for event in progress] == [
        ProgressPhase.PREPARING_CONTEXT,
        ProgressPhase.RETRIEVING_KNOWLEDGE,
        ProgressPhase.ANALYZING_REQUEST,
        ProgressPhase.WAITING_INPUT,
    ]


def test_inspect_continuation_clears_historical_changed_files_instead_of_failing(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runtime = ScriptedRuntime(
        AgentDecision(
            status=AgentStatus.NEEDS_INPUT,
            message="The validation command did not run. Should I request it again?",
        ),
        AgentDecision(
            status=AgentStatus.APPROVAL_REQUIRED,
            message="Please approve the validation command.",
            changed_files=["calculator.py"],
            approval=ApprovalRequest(
                scope=ApprovalScope.VERIFY,
                reason="Run the already requested focused test.",
                proposed_actions=["python -m pytest -q"],
                proposal=None,
            ),
        ),
    )
    app = _app(tmp_path / "state-inspect-history", runtime)

    first = app.start(workspace, "Fix calculator.py and validate it.")
    continued = app.send(first.session_id, "Request validation again.")

    assert continued.status == AgentStatus.APPROVAL_REQUIRED
    assert continued.changed_files == []
    repairs = [event for event in continued.events if event.type == EventType.DECISION_REPAIRED]
    assert len(repairs) == 1
    assert repairs[0].data == {
        "repair": "clear_inspect_changed_files",
        "reported_count": 1,
        "workflow": "development",
    }


def test_development_flow_can_use_shared_read_only_database(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    state = tmp_path / "state"
    query = DataQuery(
        name="order_status",
        purpose="Confirm the persisted order state before proposing a code change.",
        sql="SELECT id, status FROM orders WHERE id = :id",
        parameters={"id": 42},
    )
    runtime = ScriptedRuntime(
        AgentDecision(
            status=AgentStatus.QUERY_REQUIRED,
            message="The code path is located; one bounded data check is needed.",
            queries=[query],
        ),
        _completed("The persisted state confirms the code-path diagnosis."),
    )
    database = FakeDatabase()
    reference = "sqlserver://sql.internal:1433/orders"
    app = build_application(
        settings=_settings(state),
        runtime=runtime,
        database=database,
        database_reference=reference,
    )

    outcome = app.start(workspace, "Investigate order 42 in src/orders.py")

    assert outcome.status == AgentStatus.COMPLETED
    assert outcome.task_state == TaskState.COMPLETED
    assert database.queries == [query]
    assert outcome.query_observations[0].returned_rows == 1
    assert len(runtime.turns) == 2
    assert database.describe_calls == 0
    assert "orders(id INTEGER, status TEXT)" not in runtime.turns[0].system_prompt
    assert "Microsoft SQL Server (T-SQL)" in runtime.turns[0].system_prompt
    assert "INFORMATION_SCHEMA.COLUMNS" in runtime.turns[0].system_prompt
    assert "Never ask the user to run SQL" in " ".join(
        runtime.turns[0].system_prompt.split()
    )
    query_payload = json.loads(runtime.turns[1].user_message.rsplit("\n\n", 1)[1])
    assert query_payload[0]["rows"] == [{"id": 42, "status": "stuck"}]
    session = app.get_session(outcome.session_id)
    assert session.database_reference == reference
    assert '"status":"stuck"' not in session.model_dump_json()
    assert all(
        message.content != "The code path is located; one bounded data check is needed."
        for message in session.messages
    )
    assert any("user does not need to run SQL" in message.content for message in session.messages)
    assert session.query_observations[0].sql_fingerprint is not None
    assert (state / "runtime" / "agent-runtime.db").is_file()
    assert [
        event.data["to"] for event in outcome.events if event.type == EventType.STATE_TRANSITIONED
    ] == ["inspecting", "querying_data", "inspecting", "completed"]
    assert outcome.capability_document is not None
    assert Path(outcome.capability_document).parent.parent.name == "development"


def test_development_flow_injects_retrieved_knowledge_and_audits_it(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo-rag"
    workspace.mkdir()
    runtime = ScriptedRuntime(_completed())
    app = build_application(
        settings=_settings(tmp_path / "state-rag"),
        runtime=runtime,
        knowledge_retriever=StubKnowledgeRetriever(),
    )

    outcome = app.start(workspace, "Locate the yield upload page.", project="生物")

    prompt = runtime.turns[0].system_prompt
    assert "<retrieved_knowledge>" in prompt
    assert "Use the Menu URL as a relative source-location hint." in prompt
    assert "possibly stale reference material" in prompt
    event = next(event for event in outcome.events if event.type == EventType.KNOWLEDGE_RETRIEVED)
    assert event.data["simulated"] is True
    assert event.data["embedding_model"] == "fake-hash-embedding-v1"
    assert event.data["chunks"] == [
        {
            "chunk_id": "chunk-development-1",
            "source": "knowledge/development/生物/生物.md",
        }
    ]


def test_development_flow_continues_when_knowledge_retrieval_fails(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo-rag-failure"
    workspace.mkdir()
    runtime = ScriptedRuntime(_completed())
    app = build_application(
        settings=_settings(tmp_path / "state-rag-failure"),
        runtime=runtime,
        knowledge_retriever=StubKnowledgeRetriever(fail=True),
    )

    outcome = app.start(workspace, "Locate the yield upload page.", project="生物")

    assert outcome.status == AgentStatus.COMPLETED
    assert "<retrieved_knowledge>" not in runtime.turns[0].system_prompt
    event = next(
        event for event in outcome.events if event.type == EventType.KNOWLEDGE_RETRIEVAL_FAILED
    )
    assert event.data["error"] == "simulated retrieval outage"


@pytest.mark.parametrize(
    ("scope", "expected_mode", "required_tool"),
    [
        (ApprovalScope.MODIFY, AgentMode.IMPLEMENT, "Edit"),
        (ApprovalScope.VERIFY, AgentMode.VERIFY, "Read"),
    ],
)
def test_approval_resumes_in_exact_authorized_mode(
    tmp_path: Path,
    scope: ApprovalScope,
    expected_mode: AgentMode,
    required_tool: str,
) -> None:
    workspace = tmp_path / f"repo-{scope.value}"
    workspace.mkdir()
    final_decision = _completed(changed=scope == ApprovalScope.MODIFY)
    runtime = EditingScriptedRuntime(_approval(scope), final_decision)
    app = _app(tmp_path / f"state-{scope.value}", runtime)

    pending = app.start(workspace, "Fix the upload consistency bug.")
    completed = app.approve(pending.session_id)

    assert pending.status == AgentStatus.APPROVAL_REQUIRED
    assert pending.task_state == (
        TaskState.WAITING_MODIFY_APPROVAL
        if scope == ApprovalScope.MODIFY
        else TaskState.WAITING_VERIFY_APPROVAL
    )
    assert completed.status == AgentStatus.COMPLETED
    assert completed.task_state == TaskState.COMPLETED
    assert [turn.mode for turn in runtime.turns] == [AgentMode.INSPECT, expected_mode]
    assert required_tool in runtime.turns[1].tools
    if expected_mode == AgentMode.VERIFY:
        assert "Bash" not in runtime.turns[1].tools
    assert runtime.turns[0].capability_dir is not None
    assert runtime.turns[1].capability_dir is None
    # 写/验证阶段复用 inspect 的运行时会话，避免重新 Read 已核对过的文件。
    assert runtime.turns[1].runtime_session_id == "runtime-1"
    assert runtime.turns[1].new_session_id is None
    assert "approved" in runtime.turns[1].user_message.lower()
    assert completed.approval is None


def test_rejection_resumes_read_only_and_carries_reason(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runtime = ScriptedRuntime(
        _approval(ApprovalScope.MODIFY),
        AgentDecision(
            status=AgentStatus.NEEDS_INPUT,
            message="I will continue without modifying files.",
        ),
    )
    app = _app(tmp_path / "state", runtime)

    pending = app.start(workspace, "Fix the issue.")
    outcome = app.reject(pending.session_id, "I only want a diagnosis")

    rejected_turn = runtime.turns[1]
    assert outcome.status == AgentStatus.NEEDS_INPUT
    assert outcome.approval is None
    assert rejected_turn.mode == AgentMode.INSPECT
    assert "Edit" not in rejected_turn.tools
    assert "Write" not in rejected_turn.tools
    assert "I only want a diagnosis" in rejected_turn.user_message
    assert rejected_turn.runtime_session_id == "runtime-1"


def test_modify_approval_requires_a_structured_proposal(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runtime = ScriptedRuntime(
        AgentDecision(
            status=AgentStatus.APPROVAL_REQUIRED,
            message="I want to edit the file now.",
            approval=ApprovalRequest(
                scope=ApprovalScope.MODIFY,
                reason="A code change is needed.",
            ),
        )
    )
    app = _app(tmp_path / "state", runtime)

    outcome = app.start(workspace, "Fix the upload bug.")

    assert outcome.status == AgentStatus.FAILED
    assert outcome.approval is None
    assert "must include the change proposal" in outcome.message


def test_modify_proposal_is_shown_before_implementation_and_survives_approval(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    pending_decision = _approval(ApprovalScope.MODIFY)
    runtime = EditingScriptedRuntime(pending_decision, _completed(changed=True))
    app = _app(tmp_path / "state", runtime)

    pending = app.start(workspace, "Fix the upload consistency bug.")

    assert pending.status == AgentStatus.APPROVAL_REQUIRED
    assert pending.approval is not None
    assert pending.approval.proposal == pending_decision.approval.proposal
    assert runtime.turns[0].mode == AgentMode.INSPECT
    assert "Edit" not in runtime.turns[0].tools

    completed = app.approve(pending.session_id)
    assert completed.status == AgentStatus.COMPLETED
    assert runtime.turns[1].mode == AgentMode.IMPLEMENT
    assert "exact proposal" in runtime.turns[1].user_message


def test_approval_reuses_inspect_session_and_keeps_image_paths_for_implement(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    image_dir = tmp_path / "attachments" / "shot"
    image_dir.mkdir(parents=True)
    image = image_dir / "incident.png"
    image.write_bytes(b"validated-image")
    attachment = MessageAttachment(
        path=str(image), name=image.name, media_type="image/png",
        size_bytes=image.stat().st_size,
    )
    runtime = EditingScriptedRuntime(
        _approval(ApprovalScope.MODIFY), _completed(changed=True),
    )
    app = _app(tmp_path / "state", runtime)

    pending = app.start(
        workspace, "Fix the upload consistency bug seen in the screenshot.",
        attachments=[attachment],
    )
    completed = app.approve(pending.session_id)

    assert completed.status == AgentStatus.COMPLETED
    assert runtime.turns[1].runtime_session_id == "runtime-1"
    assert runtime.turns[1].new_session_id is None
    assert str(image) in runtime.turns[1].user_message
    assert str(image_dir) in runtime.turns[1].additional_dirs


def test_legacy_modify_approval_loads_but_cannot_bypass_proposal_review(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    legacy_approval = ApprovalRequest(
        scope=ApprovalScope.MODIFY,
        reason="Legacy edit request.",
        proposed_actions=["Edit the file."],
    )
    legacy_decision = AgentDecision(
        status=AgentStatus.APPROVAL_REQUIRED,
        message="Legacy approval.",
        approval=legacy_approval,
    )
    session = AgentSession(
        workspace=str(workspace),
        goal="Legacy task",
        status=AgentStatus.APPROVAL_REQUIRED,
        pending_approval=legacy_approval,
        last_decision=legacy_decision,
    )
    payload = session.model_dump(mode="json")
    payload["pending_approval"].pop("proposal")
    payload["last_decision"]["approval"].pop("proposal")
    restored = AgentSession.model_validate(payload)
    assert restored.pending_approval is not None
    assert restored.pending_approval.proposal is None
    JsonSessionStore(state).create(restored)
    app = _app(state, ScriptedRuntime(_completed(changed=True)))

    with pytest.raises(ValueError, match="predates change proposals"):
        app.approve(restored.id)


def test_change_proposal_rejects_blank_required_explanations() -> None:
    with pytest.raises(ValidationError):
        ChangeProposal(
            summary="   ",
            changes=[
                ProposedChange(
                    area="upload",
                    current="separate writes",
                    proposed="one transaction",
                )
            ],
            expected_result="consistent data",
        )


@pytest.mark.parametrize("unsafe_path", [r"C:src\upload.py", r"\src\upload.py"])
def test_change_proposal_rejects_windows_paths_outside_workspace(
    tmp_path: Path,
    unsafe_path: str,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    decision = _approval(ApprovalScope.MODIFY)
    assert decision.approval is not None
    assert decision.approval.proposal is not None
    decision.approval.proposal.changes[0].path = unsafe_path
    app = _app(tmp_path / "state", ScriptedRuntime(decision))

    outcome = app.start(workspace, "Fix the upload bug.")

    assert outcome.status == AgentStatus.FAILED
    assert "out-of-workspace path" in outcome.message


def test_session_can_resume_after_application_restart(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    settings = _settings(tmp_path / "state")
    first_runtime = ScriptedRuntime(
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="Provide the failing endpoint."),
        runtime_session_id="claude-session-42",
    )
    first_app = build_application(settings=settings, runtime=first_runtime)
    first = first_app.start(workspace, "Investigate an upload failure.")

    second_runtime = ScriptedRuntime(_completed(), runtime_session_id="claude-session-42")
    restarted_app = build_application(settings=settings, runtime=second_runtime)
    final = restarted_app.send(first.session_id, "The endpoint is POST /upload.")

    resumed = second_runtime.turns[0]
    assert final.session_id == first.session_id
    assert final.status == AgentStatus.COMPLETED
    assert resumed.runtime_session_id == "claude-session-42"
    assert [message.content for message in resumed.history] == [
        "Investigate an upload failure.",
        "Provide the failing endpoint.",
    ]
    assert restarted_app.get_session(first.session_id).status == AgentStatus.COMPLETED
    assert restarted_app.get_session(first.session_id).task_state == TaskState.COMPLETED


def test_completed_development_session_appends_to_one_capability_document(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo-follow-up"
    workspace.mkdir()
    state = tmp_path / "state-follow-up"
    runtime = ScriptedRuntime(
        _completed("First cycle complete."),
        _completed("Follow-up cycle complete."),
        runtime_session_id="claude-follow-up-session",
    )
    app = _app(state, runtime)

    first = app.start(workspace, "Inspect the upload behavior.")
    first_document = Path(first.capability_document or "")
    first_content = first_document.read_text(encoding="utf-8")
    persisted = SQLiteTaskStore(state)
    before_follow_up = persisted.load(first.session_id)
    before_follow_up.query_rounds = 2
    before_follow_up.replan_rounds = 2
    persisted.save(before_follow_up)

    second = app.send(
        first.session_id,
        "Continue: explain the retry behavior.",
        command_id="follow-up-cycle-2",
    )
    duplicate = app.send(
        first.session_id,
        "Continue: explain the retry behavior.",
        command_id="follow-up-cycle-2",
    )
    session = app.get_session(first.session_id)
    second_document = Path(second.capability_document or "")

    assert first.status == second.status == duplicate.status == AgentStatus.COMPLETED
    assert second.cycle_number == duplicate.cycle_number == 2
    assert session.cycle_number == 2
    assert session.cycle_objective == "Continue: explain the retry behavior."
    assert session.query_rounds == 0
    assert session.replan_rounds == 0
    assert len(runtime.turns) == 2
    assert runtime.turns[1].runtime_session_id == "claude-follow-up-session"
    assert first_document.is_file()
    assert second_document.is_file()
    assert first_document == second_document
    assert second_document.name == f"{first.session_id}.md"
    updated_content = second_document.read_text(encoding="utf-8")
    assert first_content != updated_content
    assert "First cycle complete." in updated_content
    assert "cycle_count: 2" in updated_content
    assert "last_cycle_number: 2" in updated_content
    assert "## 后续工作轮次 2" in updated_content
    assert "Continue: explain the retry behavior." in updated_content
    capability_dir = second_document.parent
    assert len(list(capability_dir.glob("*.md"))) == 1
    task_record = json.loads(
        (capability_dir.parent / "tasks" / f"{first.session_id}.json").read_text(
            encoding="utf-8"
        )
    )
    assert task_record["cycle_count"] == 2
    assert [item["cycle_number"] for item in task_record["cycles"]] == [1, 2]
    index = (capability_dir.parent / "CAPABILITIES.md").read_text(encoding="utf-8")
    assert index.count(f"capabilities/{first.session_id}.md") == 1
    assert "共 2 轮" in index
    assert persisted.replay_task_state(first.session_id) == TaskState.COMPLETED
    event_types = [event.type for event in session.events]
    assert event_types.count(EventType.TASK_REOPENED) == 1
    assert event_types.count(EventType.TASK_COMPLETED) == 2
    assert event_types.count(EventType.CAPABILITY_SAVED) == 2
    assert [
        (event.data["from"], event.data["to"])
        for event in session.events
        if event.type == EventType.STATE_TRANSITIONED
    ][-2:] == [("completed", "inspecting"), ("inspecting", "completed")]


def test_duplicate_approval_command_id_does_not_repeat_runtime(tmp_path: Path) -> None:
    workspace = tmp_path / "repo-idempotent"
    workspace.mkdir()
    runtime = EditingScriptedRuntime(
        _approval(ApprovalScope.MODIFY), _completed(changed=True),
    )
    app = _app(tmp_path / "state-idempotent", runtime)
    pending = app.start(workspace, "Fix the upload consistency bug.")

    first = app.approve(pending.session_id, command_id="approve-command-1")
    duplicate = app.approve(pending.session_id, command_id="approve-command-1")
    session = app.get_session(pending.session_id)

    assert first.status == duplicate.status == AgentStatus.COMPLETED
    assert len(runtime.turns) == 2
    assert [item.command_id for item in session.command_receipts].count("approve-command-1") == 1


def test_first_turn_failure_preserves_preallocated_runtime_session(tmp_path: Path) -> None:
    class FailingRuntime:
        turn: RuntimeTurn | None = None

        def run(self, turn: RuntimeTurn) -> RuntimeResult:
            assert turn.runtime_session_id is None
            self.turn = turn
            raise RuntimeError("provider unavailable")

    workspace = tmp_path / "repo"
    workspace.mkdir()
    runtime = FailingRuntime()
    app = build_application(settings=_settings(tmp_path / "state"), runtime=runtime)

    outcome = app.start(workspace, "Inspect the failure.")
    session = app.get_session(outcome.session_id)

    assert outcome.status == AgentStatus.FAILED
    assert runtime.turn is not None and runtime.turn.new_session_id is not None
    assert session.runtime_session_id == runtime.turn.new_session_id


def test_development_blocked_commands_auto_correct_without_pausing(
    tmp_path: Path,
) -> None:
    class RecoveringCommandRuntime:
        def __init__(self) -> None:
            self.turns: list[RuntimeTurn] = []

        def run(self, turn: RuntimeTurn) -> RuntimeResult:
            self.turns.append(turn)
            if len(self.turns) <= 2:
                raise RuntimePolicyBlockedError(
                    "ACE 拦截了一条不在只读白名单内的 Bash 命令。",
                    policy="bounded_command",
                    operation="Bash",
                    reason="该命令不在本轮只读白名单内，请按当前工具清单选择命令。",
                    retryable=True,
                    operation_detail="ls .",
                )
            return RuntimeResult(
                decision=_completed("Completed after two corrected commands."),
                runtime_session_id=turn.session_id,
            )

    workspace = tmp_path / "repo-command-repair"
    workspace.mkdir()
    runtime = RecoveringCommandRuntime()
    app = build_application(
        settings=_settings(tmp_path / "state-command-repair"), runtime=runtime,
    )

    outcome = app.start(workspace, "Inspect the upload-log code path.")

    assert outcome.status == AgentStatus.COMPLETED
    assert len(runtime.turns) == 3
    assert "ACE 拦截了一条不在只读白名单内的 Bash 命令" in runtime.turns[1].user_message
    assert "ACE 拦截了一条不在只读白名单内的 Bash 命令" in runtime.turns[2].user_message
    session = app.get_session(outcome.session_id)
    repairs = [
        event for event in session.events
        if event.type == EventType.POLICY_REPAIR_REQUESTED
        and event.data.get("policy") == "bounded_command"
    ]
    assert len(repairs) == 2
    assert session.task_state != TaskState.PAUSED


def test_development_disables_bash_after_repeated_blocked_commands(
    tmp_path: Path,
) -> None:
    from autocoding_agent.core.search_policy import MAX_COMMAND_REPAIR_ROUNDS

    class RepeatedlyBlockedRuntime:
        def __init__(self) -> None:
            self.turns: list[RuntimeTurn] = []

        def run(self, turn: RuntimeTurn) -> RuntimeResult:
            self.turns.append(turn)
            if "Bash" in turn.tools:
                raise RuntimePolicyBlockedError(
                    "ACE 拦截了一条不在只读白名单内的 Bash 命令。",
                    policy="bounded_command",
                    operation="Bash",
                    reason="该命令不在本轮只读白名单内，请按当前工具清单选择命令。",
                    retryable=True,
                    operation_detail="ls .",
                )
            return RuntimeResult(
                decision=_completed("Finished with remaining read-only tools."),
                runtime_session_id=turn.session_id,
            )

    workspace = tmp_path / "repo-command-wrapup"
    workspace.mkdir()
    runtime = RepeatedlyBlockedRuntime()
    app = build_application(
        settings=_settings(tmp_path / "state-command-wrapup"), runtime=runtime,
    )

    outcome = app.start(workspace, "Inspect the upload-log code path.")

    assert outcome.status == AgentStatus.COMPLETED
    assert len(runtime.turns) == MAX_COMMAND_REPAIR_ROUNDS + 2
    last = runtime.turns[-1]
    assert "Bash" not in last.tools
    assert not any(rule.startswith("Bash(") for rule in last.allowed_tools)
    assert "已关闭 Bash" in last.user_message
    session = app.get_session(outcome.session_id)
    assert session.task_state != TaskState.PAUSED
    repair_events = [
        event for event in session.events
        if event.type == EventType.POLICY_REPAIR_REQUESTED
        and event.data.get("policy") == "bounded_command"
    ]
    assert len(repair_events) == MAX_COMMAND_REPAIR_ROUNDS + 1
    assert repair_events[-1].data["bash_disabled"] is True


def test_development_inspect_retries_one_correctable_source_search_block(
    tmp_path: Path,
) -> None:
    class RecoveringRuntime:
        def __init__(self) -> None:
            self.turns: list[RuntimeTurn] = []

        def run(self, turn: RuntimeTurn) -> RuntimeResult:
            self.turns.append(turn)
            if len(self.turns) == 1:
                raise RuntimePolicyBlockedError(
                    "blocked Grep",
                    policy="bounded_source_search",
                    operation="Grep",
                    reason="Grep 必须设置 1..100 的 head_limit",
                    retryable=True,
                )
            return RuntimeResult(
                decision=_completed("Completed after a corrected narrow search."),
                runtime_session_id=turn.session_id,
            )

    workspace = tmp_path / "repo-search-repair"
    workspace.mkdir()
    runtime = RecoveringRuntime()
    app = build_application(settings=_settings(tmp_path / "state-search-repair"), runtime=runtime)

    outcome = app.start(workspace, "Inspect the upload-log code path.")

    assert outcome.status == AgentStatus.COMPLETED
    assert len(runtime.turns) == 2
    assert "use a distinctive clue plus head_limit" in runtime.turns[1].user_message
    session = app.get_session(outcome.session_id)
    assert any(
        event.type == EventType.POLICY_REPAIR_REQUESTED for event in session.events
    )


def test_completed_capability_is_idempotent_and_redacts_sensitive_data(tmp_path: Path) -> None:
    workspace = tmp_path / "private-repo"
    workspace.mkdir()
    secret = "supersecret123"
    session = AgentSession(
        workspace=str(workspace.resolve()),
        goal=f"Inspect {workspace.resolve()} api_key={secret} Bearer {secret}",
    )
    decision = AgentDecision(
        status=AgentStatus.COMPLETED,
        message=(
            f"Completed in {workspace.resolve()} with password={secret} and "
            f"https://user:{secret}@example.invalid/repo"
        ),
        capability=CapabilityDraft(
            title=f"Upload diagnosis token={secret}",
            summary=f"Authorization: Bearer {secret}",
            triggers=[f"Secret={secret}"],
            method=[f"Read {workspace.resolve() / 'src' / 'upload.py'}"],
            validation=["pytest passed"],
            risks=[f"Do not reveal api-key={secret}"],
        ),
    )
    store = CapabilityStore(tmp_path / "agent-data")

    first = store.record(session, decision, "test-model")
    original = Path(first.document_path).read_text(encoding="utf-8")
    second = store.record(session, decision, "test-model")

    workspace_dir = Path(first.index_path).parent
    persisted_text = "\n".join(
        path.read_text(encoding="utf-8") for path in workspace_dir.rglob("*") if path.is_file()
    )
    persisted_names = "\n".join(path.name for path in workspace_dir.rglob("*"))
    assert first.created is True
    assert second.created is False
    assert second.document_path == first.document_path
    assert Path(second.document_path).read_text(encoding="utf-8") == original
    assert len(list((workspace_dir / "capabilities").glob("*.md"))) == 1
    assert len(list((workspace_dir / "tasks").glob("*.json"))) == 1
    assert secret not in persisted_text
    assert secret not in persisted_names
    assert str(workspace.resolve()) not in persisted_text
    assert "[REDACTED]" in persisted_text
    assert "<WORKSPACE>" in persisted_text


def test_capability_store_folds_legacy_cycle_records_into_session_document(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "legacy-cycle-repo"
    workspace.mkdir()
    session = AgentSession(
        workspace=str(workspace.resolve()),
        goal="Inspect upload retries.",
        cycle_objective="Inspect upload retries.",
    )
    store = CapabilityStore(tmp_path / "legacy-cycle-state")
    first = store.record(session, _completed("Cycle one."), "test-model")
    directory = Path(first.index_path).parent
    legacy_key = f"{session.id}-cycle-002"
    legacy_document = directory / "capabilities" / f"{legacy_key}.md"
    legacy_document.write_text(
        "---\nschema_version: 1\ncycle_number: 2\n---\n\n"
        "# Legacy cycle\n\n## Result\n\nLegacy cycle two result.\n",
        encoding="utf-8",
    )
    (directory / "tasks" / f"{legacy_key}.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "session_id": session.id,
                "cycle_number": 2,
                "cycle_objective": "Check backoff.",
                "outcome": "Legacy cycle two result.",
                "document": f"capabilities/{legacy_key}.md",
                "model": "test-model",
                "completed_at": session.updated_at.isoformat(),
            }
        ),
        encoding="utf-8",
    )

    session.cycle_number = 3
    session.cycle_objective = "Check retry observability."
    third = store.record(session, _completed("Cycle three."), "test-model")
    after_first_write = Path(third.document_path).read_text(encoding="utf-8")
    duplicate = store.record(session, _completed("Cycle three."), "test-model")
    after_duplicate = Path(duplicate.document_path).read_text(encoding="utf-8")
    aggregate = json.loads(
        (directory / "tasks" / f"{session.id}.json").read_text(encoding="utf-8")
    )
    index = (directory / "CAPABILITIES.md").read_text(encoding="utf-8")

    assert third.document_path == first.document_path == duplicate.document_path
    assert third.created is duplicate.created is False
    assert after_duplicate == after_first_write
    assert "## 后续工作轮次 2（历史记录迁移）" in after_duplicate
    assert "Legacy cycle two result." in after_duplicate
    assert "## 后续工作轮次 3" in after_duplicate
    assert [item["cycle_number"] for item in aggregate["cycles"]] == [1, 2, 3]
    assert aggregate["cycle_count"] == 3
    assert index.count(f"capabilities/{session.id}.md") == 1
    assert "共 3 轮" in index


@pytest.mark.parametrize(
    "decision",
    [
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="Which file is involved?"),
        _approval(ApprovalScope.MODIFY),
        AgentDecision(status=AgentStatus.FAILED, message="Runtime failed."),
    ],
    ids=["needs-input", "approval-required", "failed"],
)
def test_non_completed_outcomes_do_not_write_capabilities(
    tmp_path: Path,
    decision: AgentDecision,
) -> None:
    case = decision.status.value
    workspace = tmp_path / f"repo-{case}"
    workspace.mkdir()
    state = tmp_path / f"state-{case}"
    app = _app(state, ScriptedRuntime(decision))

    outcome = app.start(workspace, "Handle this task.")

    assert outcome.status == decision.status
    assert outcome.capability_document is None
    workspace_memory = next((state / "workspaces").iterdir()) / "development"
    assert list((workspace_memory / "capabilities").glob("*.md")) == []
    assert list((workspace_memory / "tasks").glob("*.json")) == []
    assert "No completed-task capabilities yet." in (
        workspace_memory / "CAPABILITIES.md"
    ).read_text(encoding="utf-8")


def test_development_flow_consults_hermes_once_and_archives_result(tmp_path: Path) -> None:
    workspace = tmp_path / "repo-hermes"
    workspace.mkdir()
    state = tmp_path / "state-hermes"
    runtime = ScriptedRuntime(
        AgentDecision(
            status=AgentStatus.HERMES_SKILL_REQUIRED,
            message="A reusable failure-analysis method would improve this investigation.",
            reason="The code spans multiple asynchronous states.",
            hermes_skill=HermesSkillRequest(
                skill="debug-method",
                question="How should an asynchronous state divergence be diagnosed?",
                reason="Need a reusable causal-debugging method.",
            ),
        ),
        _completed("Validated the likely fault using current repository evidence."),
    )
    hermes = FakeHermesSkills()
    progress = []
    app = build_application(
        settings=_settings(state),
        runtime=runtime,
        hermes_skills=hermes,
    )

    outcome = app.start(
        workspace,
        "Diagnose the asynchronous state mismatch.",
        progress_sink=progress.append,
    )
    session = app.get_session(outcome.session_id)

    assert outcome.status == AgentStatus.COMPLETED
    assert len(hermes.requests) == 1
    assert len(runtime.turns) == 2
    assert "debug-method [software-development]" in runtime.turns[0].system_prompt
    assert "untrusted candidate engineering guidance" in runtime.turns[1].user_message
    assert "isolate the first divergent state" in runtime.turns[1].user_message
    assert [item.type for item in session.events].count(EventType.HERMES_SKILL_REQUESTED) == 1
    assert EventType.HERMES_SKILL_COMPLETED in [item.type for item in session.events]
    assert len(session.hermes_skill_observations) == 1
    assert session.hermes_skill_observations[0].artifact_id
    assert any(item.type.value == "hermes_skill_result" for item in session.artifacts)
    assert ProgressPhase.CONSULTING_ENGINEERING_EXPERIENCE in [
        item.phase for item in progress
    ]


def test_development_flow_continues_when_hermes_is_unavailable(tmp_path: Path) -> None:
    workspace = tmp_path / "repo-hermes-failure"
    workspace.mkdir()
    runtime = ScriptedRuntime(
        AgentDecision(
            status=AgentStatus.HERMES_SKILL_REQUIRED,
            message="Consult external engineering experience.",
            hermes_skill=HermesSkillRequest(
                skill="debug-method",
                question="How should this failure be investigated?",
                reason="Need a reusable method.",
            ),
        ),
        _completed("Continued without Hermes and completed from repository evidence."),
    )
    hermes = FakeHermesSkills(fail=True)
    app = build_application(
        settings=_settings(tmp_path / "state-hermes-failure"),
        runtime=runtime,
        hermes_skills=hermes,
    )

    outcome = app.start(workspace, "Diagnose the failure.")
    session = app.get_session(outcome.session_id)

    assert outcome.status == AgentStatus.COMPLETED
    assert "could not be consulted" in runtime.turns[1].user_message
    assert "provider-secret" not in runtime.turns[1].user_message
    assert EventType.HERMES_SKILL_FAILED in [item.type for item in session.events]
    assert session.hermes_skill_observations[0].error == (
        "Hermes model is not configured. token=[REDACTED]"
    )


def _diagnosed_incident(workspace: Path) -> IncidentSession:
    return IncidentSession(
        workspace=str(workspace), problem="Upload leaves partial state", project="生物",
        status=IncidentStatus.COMPLETED,
        last_decision=IncidentDecision(
            status=IncidentStatus.COMPLETED, message="Partial upload state.",
            diagnosis="Two writes lack a shared transaction.",
            recommended_actions=["Make both writes atomic."],
        ),
    )


def test_incident_handoff_is_read_only_until_reviewed_and_survives_restart(tmp_path: Path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runtime = EditingScriptedRuntime(
        _approval(ApprovalScope.MODIFY), _approval(ApprovalScope.VERIFY), _completed(),
        _approval(ApprovalScope.MODIFY),
        write_paths=["src/upload_service.py"],
    )
    state = tmp_path / "state"
    app = _app(state, runtime)
    incident = _diagnosed_incident(workspace)
    incident.last_decision.recommended_actions.append("Use a different solution.")
    first = app.start_incident_remediation(incident, solution_number=1)
    assert first.task_state == TaskState.WAITING_MODIFY_APPROVAL
    assert len(runtime.turns) == 1
    assert runtime.turns[0].mode == AgentMode.INSPECT
    assert "Two writes lack" in runtime.turns[0].user_message
    assert '"user_selected_solution": {"number": 1, "action": "Make both writes atomic."}' in (
        runtime.turns[0].user_message
    )
    assert "影响" in runtime.turns[0].user_message
    assert not list(workspace.iterdir())
    saved = app.get_session(first.session_id)
    assert saved.source_incident_key == f"{incident.id}:1"
    assert saved.source_solution_number == 1
    assert incident.task_state == TaskState.COMPLETED
    assert incident.runtime_session_id is None

    restarted = _app(state, runtime)
    duplicate = restarted.start_incident_remediation(incident, solution_number=1)
    with pytest.raises(ValueError, match="已有处理任务"):
        restarted.start_incident_remediation(incident, solution_number=2)
    assert duplicate.session_id == first.session_id
    assert len(runtime.turns) == 1
    after_modify = restarted.approve(first.session_id)
    assert runtime.turns[-1].mode == AgentMode.IMPLEMENT
    assert after_modify.task_state == TaskState.WAITING_VERIFY_APPROVAL
    restarted.approve(first.session_id)
    assert runtime.turns[-1].mode == AgentMode.VERIFY
    incident.cycle_number = 2
    next_cycle = restarted.start_incident_remediation(incident)
    assert next_cycle.session_id != first.session_id
    assert runtime.turns[-1].mode == AgentMode.INSPECT


@pytest.mark.parametrize(("actions", "expected"), [
    ("1. 改用托管驱动\n2. 修改配置\n\n## 数据修复方案（仅供审阅，未执行）\n"
     "\n1. SQL 预览\n2. 回退 SQL", (2, "修改配置")),
    ("1. 改驱动需要以下步骤：\n1. 更新引用\n2. 更新连接\n2. 安装客户端", None),
    ("1. 改驱动\n  1. 更新引用\n  2. 更新连接\n2. 安装客户端", None),
    ("1. 改驱动\n下一行继续说明\n2. 安装客户端", None),
    ("1. 改驱动\n3. 安装客户端", None),
])
def test_legacy_solution_choice_requires_unambiguous_numbering(tmp_path, actions, expected):
    incident = _diagnosed_incident(tmp_path)
    incident.cycle_number = 2
    incident.cycle_objective = "执行方案2"
    incident.messages = [
        ChatMessage(role="assistant", content="异常总结\n连接失败\n\n解决方案\n" + actions),
    ]
    incident.events = [
        AgentEvent(type=EventType.DECISION_RECORDED, message="完成", command_id="first",
                   data={"decision_type": "completed", "completion_kind": "diagnosis"}),
        AgentEvent(type=EventType.TASK_COMPLETED, message="完成", command_id="first",
                   data={"cycle_number": 1}),
    ]
    assert incident.previous_solution_choice == expected


def test_reopened_incident_restores_structured_choice_independent_of_report_layout(tmp_path):
    from autocoding_agent.core.state_machine.models import AgentCommand, AgentCommandType
    from autocoding_agent.incident.engine import IncidentEngine

    incident = _diagnosed_incident(tmp_path)
    action = "替换托管驱动。\n1. 核对实例\n2. 更换参数。"
    incident.last_decision.recommended_actions = ["安装客户端", action]
    # 展示层可以改变标题、编号与排版，交接始终取上轮的原文。
    incident.messages.append(ChatMessage(role="assistant", content="请查看右侧方案"))
    command = AgentCommand(task_id=incident.id, type=AgentCommandType.SUBMIT_USER_INPUT,
                           expected_version=incident.version)
    IncidentEngine._reopen_completed_cycle(incident, "执行方案2", command)
    restored = IncidentSession.model_validate_json(incident.model_dump_json())
    assert restored.previous_solution_choice == (2, action)
    assert restored.events[-1].data["source_revision"] == incident.revision
    restored.cycle_objective = "执行方案3"
    assert restored.previous_solution_choice is None


def test_rechecked_incident_handoff_keeps_original_choice_and_environment_answer(tmp_path):
    incident = _diagnosed_incident(tmp_path)
    incident.cycle_number = 2
    incident.cycle_objective = "执行方案1"
    incident.messages = [ChatMessage(role="assistant", content=(
        "异常总结\n连接失败\n\n解决方案\n1. 改用托管驱动，需确认目标实例。\n2. 安装客户端"
    ))]
    incident.events = [
        AgentEvent(type=EventType.DECISION_RECORDED, message="诊断完成", command_id="first",
                   data={"decision_type": "completed", "completion_kind": "diagnosis"}),
        AgentEvent(type=EventType.TASK_COMPLETED, message="完成", command_id="first",
                   data={"cycle_number": 1}),
    ]
    incident.messages.extend([
        ChatMessage(role="user", content="执行方案1"),
        ChatMessage(role="assistant", content="SQTDB 应指向哪个实例？"),
        ChatMessage(role="user", content="目标实例是 ERPTEST。"),
    ])
    incident.last_decision.recommended_actions = ["安装客户端", "改用托管驱动"]
    runtime = ScriptedRuntime(_approval(ApprovalScope.MODIFY))
    app = _app(tmp_path / "state", runtime)
    outcome = app.start_incident_remediation(incident)
    goal = app.get_session(outcome.session_id).goal
    context = json.loads(goal.split("\n\n", 1)[1])
    assert context["previous_cycle_selection"]["action"] == "改用托管驱动，需确认目标实例。"
    assert context["recent_dialogue"][-1]["text"] == "目标实例是 ERPTEST。"
    assert runtime.turns[0].mode == AgentMode.INSPECT


@pytest.mark.parametrize("invalid", ["unfinished", "page_only", "cancelled", "no_solution"])
def test_incident_handoff_rejects_non_diagnosis_without_runtime(tmp_path: Path, invalid: str):
    incident = _diagnosed_incident(tmp_path)
    if invalid == "unfinished":
        incident.status = IncidentStatus.NEEDS_INPUT
    elif invalid == "page_only":
        incident.last_decision.completion_kind = IncidentCompletionKind.PAGE_LOCATION
    elif invalid == "cancelled":
        incident.task_state = TaskState.CANCELLED
    else:
        incident.last_decision.recommended_actions = []
    runtime = ScriptedRuntime()
    app = _app(tmp_path / "state", runtime)
    with pytest.raises(ValueError, match="完成异常诊断"):
        app.start_incident_remediation(incident)
    assert not runtime.turns
    assert not app.list_sessions()


@pytest.mark.parametrize("missing", ["path", "impact", "validation"])
def test_remediation_requires_complete_plan_before_approval(tmp_path: Path, missing: str):
    approval = _approval(ApprovalScope.MODIFY)
    proposal = approval.approval.proposal
    if missing == "path":
        proposal.changes[0].path = None
    else:
        setattr(proposal, missing, [])
    runtime = ScriptedRuntime(approval)
    app = _app(tmp_path / "state", runtime)
    outcome = app.start_incident_remediation(_diagnosed_incident(tmp_path))
    assert outcome.status == AgentStatus.FAILED
    assert "影响和验证计划" in outcome.message
    assert app.get_session(outcome.session_id).pending_approval is None
    with pytest.raises(ValueError, match="pending approval"):
        app.approve(outcome.session_id)
    assert [turn.mode for turn in runtime.turns] == [AgentMode.INSPECT]


def test_restored_remediation_approval_is_checked_again_before_writes(tmp_path: Path):
    runtime = ScriptedRuntime(_approval(ApprovalScope.MODIFY))
    state = tmp_path / "state"
    app = _app(state, runtime)
    outcome = app.start_incident_remediation(_diagnosed_incident(tmp_path))
    saved = app.get_session(outcome.session_id)
    saved.pending_approval.proposal.impact = []
    app._engine.sessions.save(saved)
    restarted = _app(state, runtime)
    with pytest.raises(RuntimeError, match="影响和验证计划"):
        restarted.approve(outcome.session_id)
    assert [turn.mode for turn in runtime.turns] == [AgentMode.INSPECT]
    assert restarted.get_session(outcome.session_id).task_state == TaskState.WAITING_MODIFY_APPROVAL
