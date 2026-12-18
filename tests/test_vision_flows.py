"""双模型在真实开发、审批、诊断和交接中的调用边界。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_agent_flows import FakeDatabase, ScriptedRuntime, _approval, _completed
from test_cross_area import make_access
from test_incident_flow import _page

from autocoding_agent.application import build_application
from autocoding_agent.config import Settings
from autocoding_agent.core.models import (
    AgentDecision,
    AgentMode,
    AgentUsage,
    ApprovalScope,
    MessageAttachment,
)
from autocoding_agent.core.state_machine.models import TaskState
from autocoding_agent.database_models import DataQuery
from autocoding_agent.incident.application import build_incident_application
from autocoding_agent.incident.models import IncidentDecision, IncidentQueryStage, IncidentStatus
from autocoding_agent.model.investigation.image import ImageReading, ImageReadings, ImageReview
from autocoding_agent.model.runtime.activity import RuntimeActivity, RuntimeEventKind
from autocoding_agent.ports.structured_runtime import StructuredRuntimeResult
from autocoding_agent.services.incident.session_brief import (
    build_brief_payload,
    fit_brief_payload,
    image_evidence_brief,
    incident_round_brief,
)
from autocoding_agent.services.investigation.vision import verified_images
from autocoding_agent.workspace_knowledge import MarkdownKnowledgeService


class VisionRuntime(ScriptedRuntime):
    """开发沿用原有脚本，诊断走结构化调用，识图必须产生真实的 Read 回执。"""

    def __init__(self, settings, *decisions):
        super().__init__(*decisions)
        self.settings = settings
        self.vision_turns = []
        self.missing_reads = set()

    def run_structured_observed(self, turn, response_model, run_id, event_sink):
        if response_model is IncidentDecision:
            self.turns.append(turn.model_copy(deep=True))
            output = self._decisions.popleft()
        else:
            assert response_model is ImageReadings
            self.vision_turns.append(turn.model_copy(deep=True))
            readings = []
            for position, image in enumerate(json.loads(turn.user_message), 1):
                assert Path(image["path"]).is_file()
                # Windows 的 TEMP 常为短路径。CLI 按字符串校验，不能与长路径混用。
                assert Path(image["path"]).parent == Path(turn.workspace)
                if image["attachment_id"] not in self.missing_reads:
                    event_sink(RuntimeActivity(
                        run_id=run_id, kind=RuntimeEventKind.TOOL_FINISHED, tool_name="Read",
                        tool_use_id=f"read-{position}", summary="已读取图片",
                        data={"image_number": position, "image_delivered": True, "is_error": False},
                    ))
                unclear = image["number"] == 2 and not image["focus"]
                readings.append(ImageReading(
                    number=image["number"], attachment_id=image["attachment_id"],
                    observations=[] if unclear else [
                        "右下角箱号 BOX-907" if image["focus"] else "订单号 SN-00042",
                    ],
                    unresolved=["右下角箱号末位"] if unclear else [],
                ))
            output = ImageReadings(images=readings)
        return StructuredRuntimeResult(
            output=output, runtime_session_id=turn.new_session_id or turn.session_id,
            usage=AgentUsage(turns=1, input_tokens=12, cost_usd=0.4),
        )


@pytest.fixture
def settings(tmp_path, monkeypatch):
    (tmp_path / "repo").mkdir()
    knowledge = MarkdownKnowledgeService(tmp_path)
    knowledge.ensure_project("ace-one")
    for module in ("application", "incident.application"):
        monkeypatch.setattr(
            f"autocoding_agent.{module}.PROJECT_KNOWLEDGE_ROOT", knowledge.knowledge_root,
        )
    return Settings(
        data_dir=tmp_path / "state", claude_model="reason-test", vision_model="vision-test",
        rag_enabled=False, hermes_skills_enabled=False, _env_file=None,
    )


def attachment(root, name):
    image = name.endswith(".png")
    folder = root / ("screenshots" if image else "notes")
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(name.encode() if image else b"order-note-475")
    return MessageAttachment(
        kind="image" if image else "file", path=str(path), name=name,
        media_type="image/png" if image else "text/plain", size_bytes=path.stat().st_size,
    )


@pytest.mark.parametrize("with_file", [False, True])
def test_development_without_images_skips_vision(settings, tmp_path, with_file):
    runtime = VisionRuntime(settings, AgentDecision(status="needs_input", message="请确认单号。"))
    files = [attachment(tmp_path, "order.txt")] if with_file else []
    app = build_application(settings, runtime=runtime)
    app.start(tmp_path / "repo", "检查订单状态。", attachments=files)

    assert not runtime.vision_turns
    turn, = runtime.turns
    assert turn.model_override == "reason-test"
    if with_file:
        assert "order-note-475" in turn.user_message


def test_development_reviews_one_image_then_resumes_approved_work(settings, tmp_path, monkeypatch):
    access = make_access(tmp_path, [])
    monkeypatch.setattr("autocoding_agent.application.DataSourceService", lambda _: access.service)
    first = attachment(tmp_path, "order.png")
    second = attachment(tmp_path, "box.png")
    note = attachment(tmp_path, "order.txt")
    review = ImageReview(attachment_id=second.id, focus="右下角箱号末位")
    runtime = VisionRuntime(
        settings,
        AgentDecision(status="needs_input", message="复核图二箱号。", image_review=review),
        _approval(ApprovalScope.MODIFY),
    )
    app = build_application(settings, runtime=runtime)
    pending = app.start(
        tmp_path / "repo", "调整订单上传规则。", project="ace-one",
        attachments=[first, note, second],
    )

    assert pending.task_state == TaskState.WAITING_MODIFY_APPROVAL, pending.message
    vision, reread = runtime.vision_turns
    inspect, plan = runtime.turns
    batch = json.loads(vision.user_message)
    assert [item["attachment_id"] for item in batch] == [first.id, second.id]
    target, = json.loads(reread.user_message)
    assert (target["attachment_id"], target["number"]) == (second.id, 2)
    assert target["focus"] == review.focus
    assert vision.session_id != reread.session_id
    assert [t.model_call_offset for t in (vision, inspect, reread, plan)] == [0, 1, 2, 3]
    for turn in runtime.vision_turns:
        assert turn.vision_only and turn.model_override == "vision-test"
        assert turn.runtime_session_id is None and not turn.history
        assert turn.session_id not in {inspect.session_id, inspect.new_session_id}
        assert "ACE_DB_BINDING" not in turn.environment
        assert "order-note-475" not in turn.user_message
    for turn in runtime.turns:
        assert turn.model_override == "reason-test" and not turn.attachment_paths
        assert str(tmp_path / "screenshots") not in map(str, turn.additional_dirs)
        assert first.path not in turn.user_message and second.path not in turn.user_message
    assert "order-note-475" in inspect.user_message and "SN-00042" in inspect.user_message
    assert "BOX-907" not in inspect.user_message and "BOX-907" in plan.user_message
    assert "Bash(ace-db:*)" in inspect.allowed_tools and "ACE_DB_BINDING" in inspect.environment

    changed = settings.model_copy(update={
        "claude_model": "other-reason", "vision_model": "other-vision",
    })
    class WritingVisionRuntime(VisionRuntime):
        def run_observed(self, turn, run_id, event_sink):
            result = self.run(turn)
            if turn.mode == AgentMode.IMPLEMENT:
                for index, path in enumerate(result.decision.changed_files):
                    target = Path(turn.workspace) / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("updated\n", encoding="utf-8")
                    for kind in (RuntimeEventKind.TOOL_STARTED, RuntimeEventKind.TOOL_FINISHED):
                        event_sink(RuntimeActivity(
                            run_id=run_id, kind=kind, summary="写文件", tool_name="Edit",
                            tool_use_id=f"edit-{index}",
                            data={"path": path, "is_error": False},
                        ))
                    for kind in (RuntimeEventKind.TOOL_STARTED, RuntimeEventKind.TOOL_FINISHED):
                        event_sink(RuntimeActivity(
                            run_id=run_id, kind=kind, summary="读取核对", tool_name="Read",
                            tool_use_id=f"read-{index}",
                            data={"path": path, "is_error": False},
                        ))
                from autocoding_agent.core.models import (
                    ImplementationReview,
                    RequirementReview,
                )
                result.decision.implementation_review = ImplementationReview(requirements=[
                    RequirementReview(
                        change_id="R1", status="satisfied",
                        evidence_paths=list(result.decision.changed_files),
                    )
                ])
            return result

    resumed = WritingVisionRuntime(changed, _completed(changed=True))
    restarted = build_application(changed, runtime=resumed)
    finished = restarted.approve(pending.session_id)
    assert finished.task_state == TaskState.COMPLETED, finished.message
    implement, = resumed.turns
    assert implement.mode == AgentMode.IMPLEMENT and implement.model_override == "reason-test"
    assert implement.runtime_session_id == runtime.runtime_session_id
    assert "ACE_DB_BINDING" not in implement.environment
    assert not any(a.kind == "image" for msg in implement.history for a in msg.attachments)
    assert not resumed.vision_turns
    session = restarted.get_session(pending.session_id)
    assert session.vision_model == "vision-test"
    assert any(item.focus == review.focus and item.read_event_id for item in session.image_evidence)
    assert {a.id for msg in session.messages for a in msg.attachments} == {
        first.id, note.id, second.id,
    }


def test_incident_query_restart_and_handoff_reuse_verified_image(settings, tmp_path):
    screenshot = attachment(tmp_path, "error.png")
    database = FakeDatabase()
    runtime = VisionRuntime(
        settings,
        IncidentDecision(
            status="query_required", message="核对订单。", page=_page(),
            query_stage=IncidentQueryStage.BUSINESS_DATA, queries=[DataQuery(
                name="order_status", purpose="核对订单状态。",
                sql="SELECT id, status FROM orders WHERE id = :id", parameters={"id": 42},
            )],
        ),
        IncidentDecision(
            status="completed", message="已查明订单状态。", page=_page(),
            diagnosis="订单上传时状态未更新。", recommended_actions=["修复上传逻辑。"],
        ),
    )
    app = build_incident_application(settings, runtime=runtime, database=database)
    outcome = app.start(tmp_path / "repo", "订单上传后状态不对。", attachments=[screenshot])

    assert outcome.status == IncidentStatus.COMPLETED, outcome.message
    assert len(database.queries) == len(runtime.vision_turns) == 1
    first, restarted = runtime.turns
    assert first.new_session_id != restarted.new_session_id
    assert (first.model_call_offset, restarted.model_call_offset) == (1, 2)
    assert (first.cost_offset_usd, restarted.cost_offset_usd) == pytest.approx((0.4, 0.8))
    for turn in runtime.turns:
        assert turn.model_override == "reason-test" and not turn.attachment_paths
        assert "SN-00042" in turn.user_message and screenshot.path not in turn.user_message
    incident = app.get_session(outcome.session_id)
    completed = [e.data for e in incident.events if e.type.value == "runtime_completed"]
    assert [item["model"] for item in completed] == ["vision-test", "reason-test", "reason-test"]
    assert all(item["usage"]["input_tokens"] == 12 for item in completed)
    evidence, = incident.image_evidence
    assert evidence.read_event_id in {
        event.id for event in incident.events if event.data.get("image_delivered")
    }

    developer = VisionRuntime(settings, _approval(ApprovalScope.MODIFY))
    development = build_application(settings, runtime=developer, database=database)
    pending = development.start_incident_remediation(incident, solution_number=1)
    assert pending.task_state == TaskState.WAITING_MODIFY_APPROVAL, pending.message
    inspect, = developer.turns
    assert not developer.vision_turns and not inspect.attachment_paths
    assert "SN-00042" in inspect.user_message and screenshot.path not in inspect.user_message
    inherited, = development.get_session(pending.session_id).image_evidence
    assert inherited.read_event_id == evidence.read_event_id
    incident.events = [e for e in incident.events if e.id != evidence.read_event_id]
    assert not verified_images(incident)
    assert "SN-00042" not in incident_round_brief(incident, reason="缺少真实回执")


def test_incident_retries_only_missing_read_and_keeps_valid_image(settings, tmp_path):
    first = attachment(tmp_path, "order.png")
    second = attachment(tmp_path, "box.png")
    runtime = VisionRuntime(settings, IncidentDecision(
        status="needs_input", message="需要核对箱号。", page=_page(),
        question="请确认第二张图中的箱号。",
    ))
    runtime.missing_reads.add(second.id)
    app = build_incident_application(settings, runtime=runtime)
    result = app.start(tmp_path / "repo", "订单与箱号不匹配。", attachments=[first, second])

    assert result.status == IncidentStatus.NEEDS_INPUT, result.message
    batch, retry = runtime.vision_turns
    assert len(batch.attachment_paths) == 2
    target, = json.loads(retry.user_message)
    assert (target["number"], target["attachment_id"]) == (2, second.id)
    turn, = runtime.turns
    assert turn.model_call_offset == 2 and not turn.attachment_paths
    assert "SN-00042" in turn.user_message and "右下角箱号末位" not in turn.user_message
    evidence, = app.get_session(result.session_id).image_evidence
    assert evidence.attachment_id == first.id


def test_incident_rechecks_once_then_asks_if_still_unclear(settings, tmp_path):
    image = attachment(tmp_path, "order.png")
    question = IncidentDecision(
        status="needs_input", message="请核对箱号。", page=_page(), question="箱号末位是多少？",
        image_review=ImageReview(attachment_id=image.id, focus="右下角箱号末位"),
    )
    runtime = VisionRuntime(settings, question, question)
    app = build_incident_application(settings, runtime=runtime)
    result = app.start(tmp_path / "repo", "检查订单。", attachments=[image])
    assert result.status == IncidentStatus.NEEDS_INPUT
    assert "箱号末位" in result.message
    assert len(runtime.vision_turns) == len(runtime.turns) == 2
    assert "BOX-907" in runtime.turns[-1].user_message
    assert "image_review" not in runtime.turns[-1].user_message
    assert runtime.turns[-1].cost_offset_usd == pytest.approx(1.2)
    session = app.get_session(result.session_id)
    assert [run.mode for run in session.runs] == ["vision", "inspect", "vision", "inspect"]
    assert all(run.status.value == "completed" for run in session.runs)
    assert session.last_usage.input_tokens == 48


def test_development_reuses_image_until_content_changes(settings, tmp_path):
    image = attachment(tmp_path, "order.png")
    question = AgentDecision(status="needs_input", message="请确认订单日期。")
    runtime = VisionRuntime(settings, question, question, question)
    app = build_application(settings, runtime=runtime)
    result = app.start(tmp_path / "repo", "检查上传。", attachments=[image])
    original, = app.get_session(result.session_id).image_evidence
    app.send(result.session_id, "再看一下。", attachments=[image])
    cached, = app.get_session(result.session_id).image_evidence
    assert cached.read_event_id == original.read_event_id and len(runtime.vision_turns) == 1

    # 同一路径、同一大小，避免仅凭路径或长度命中缓存。
    Path(image.path).write_bytes(b"other.png")
    app.send(result.session_id, "图片内容已更正。", attachments=[image])
    updated, = app.get_session(result.session_id).image_evidence
    assert updated.sha256 != original.sha256 and updated.read_event_id != original.read_event_id
    assert len(runtime.vision_turns) == 2 and len(runtime.turns) == 3


def test_incident_retains_each_image_when_five_verbose_summaries_are_trimmed(settings, tmp_path):
    pictures = [attachment(tmp_path, f"screen{i}.png") for i in range(5)]
    runtime = VisionRuntime(settings, IncidentDecision(
        status="needs_input", message="待核对。", page=_page(), question="哪次提交？",
    ))
    app = build_incident_application(settings, runtime=runtime)
    result = app.start(tmp_path / "repo", "检查提交。", attachments=pictures)
    session = app.get_session(result.session_id)
    original = session.image_evidence[0].observations[0]
    for item in session.image_evidence:
        item.observations = [original.model_copy(update={
            "summary": f"字段{item.number} " + "甲" * 220,
        })] * 3
        item.unresolved = [f"缺口{item.number} " + "乙" * 110] * 2
    after_sql = incident_round_brief(session, reason="查询返回")
    assert "image_review" in after_sql
    reviewed = incident_round_brief(session, reason="复核完成", allow_review=False)
    assert "image_review" not in reviewed
    payload = build_brief_payload(session, "重建上下文")
    payload["entry"] = {"label": "长说明" * 3000}
    minimal = fit_brief_payload(payload)
    assert minimal["images"][0]["attachment_id"] == pictures[-1].id
    assert "path" not in minimal["images"][0]
    for text in (after_sql, image_evidence_brief(session)):
        for i, image in enumerate(pictures, 1):
            assert f"字段{i}" in text and f"缺口{i}" in text
            assert image.id in text and image.path not in text


@pytest.mark.parametrize("fault", [
    "wrong_number", "duplicate", "wrong_id", "wrong_run", "exception",
])
def test_unusable_reply_is_not_an_image_read(settings, tmp_path, fault):
    class FaultyRuntime(VisionRuntime):
        def run_structured_observed(self, turn, response_model, run_id, event_sink):
            if fault == "wrong_run":
                run_id = "different-call"
            result = super().run_structured_observed(turn, response_model, run_id, event_sink)
            if response_model is ImageReadings:
                item = result.output.images[0]
                if fault == "wrong_number":
                    item.number = 2
                elif fault == "duplicate":
                    result.output.images.append(item)
                elif fault == "wrong_id":
                    item.attachment_id = "other"
                elif fault == "exception":
                    raise RuntimeError("private-raw-provider-error")
            return result

    image = attachment(tmp_path, "sensitive.png")
    runtime = FaultyRuntime(settings, AgentDecision(status="needs_input", message="哪笔订单？"))
    app = build_application(settings, runtime=runtime)
    result = app.start(tmp_path / "repo", "排查订单。", attachments=[image])
    session = app.get_session(result.session_id)
    assert len(runtime.vision_turns) == (1 if fault == "exception" else 2)
    assert not session.image_evidence
    turn, = runtime.turns
    assert "排查订单" in turn.user_message and "unavailable" in turn.user_message
    assert image.path not in turn.user_message and "SN-00042" not in turn.user_message
    assert "private-raw-provider-error" not in session.model_dump_json() + turn.user_message
