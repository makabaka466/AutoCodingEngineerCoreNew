from __future__ import annotations

import json
from pathlib import Path

from autocoding_agent.model.database.query import QueryEvidenceSnapshot
from autocoding_agent.model.incident.decision import IncidentDecision, IncidentStatus
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.incident.trace import IncidentTrace
from autocoding_agent.model.investigation.assessment import (
    TaskObservation,
    WorkflowAssessment,
    WorkflowEvidence,
)
from autocoding_agent.model.investigation.image import ImageEvidence
from autocoding_agent.model.task.progress import ProgressPhase
from autocoding_agent.services.incident.session_brief import (
    image_evidence_brief,
    incident_round_brief,
)


def _session(tmp_path: Path) -> IncidentSession:
    session = IncidentSession(workspace=str(tmp_path), problem="订单状态异常", cycle_number=1)
    session.cycle_objective = "订单状态异常"
    return session


def _trace(*, query: str = "q1") -> IncidentTrace:
    return IncidentTrace(
        direct_cause="保存分支使用了旧键。",
        root_cause="上游写入键格式变化。",
        next_step="核对旧日志能否对应目标行。",
        evidence=[
            WorkflowEvidence(kind="code", reference="src/Order.cs:10", verified=True),
            WorkflowEvidence(kind="query", reference=query, verified=True),
        ],
        root_evidence=[
            WorkflowEvidence(kind="query", reference=query, verified=True),
        ],
    )


def _sample(name: str, *, rows: int = 1, wide: bool = False) -> QueryEvidenceSnapshot:
    columns = [f"col{i}" for i in range(12 if wide else 2)]
    value = "x" * 400 if wide else "stuck"
    return QueryEvidenceSnapshot(
        event_id=f"event-{name}", cycle_number=1, query_name=name, sql_fingerprint=name,
        columns=columns,
        rows=[{column: value for column in columns} for _ in range(rows)],
        returned_rows=rows, truncated=False, sample_truncated=False,
    )


def _payload(text: str, tag: str = "restarted_session_brief") -> dict[str, object]:
    inner = text.split(f"<{tag}>\n", 1)[1].split(f"\n</{tag}>", 1)[0]
    return json.loads(inner.splitlines()[-1])


def test_brief_stays_valid_and_keeps_core_cause_with_long_text(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.problem = "异常描述" * 1000
    session.cycle_objective = "本轮目标" * 1000
    session.trace = _trace()
    session.trace.evidence = [
        WorkflowEvidence(kind="code", reference=f"src/trace{i}.cs:" + "1" * 300, verified=True)
        for i in range(6)
    ]

    text = incident_round_brief(session, reason="query round completed")
    payload = _payload(text)

    assert payload["trace"]["root_cause"]
    assert payload["trace"]["next_step"]
    assert len(text.split("<restarted_session_brief>", 1)[1]) < 7000


def test_brief_prefers_cited_sample_over_recent_samples(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.trace = _trace(query="q1")
    session.query_evidence = [_sample("q1"), _sample("q2"), _sample("q3")]

    payload = _payload(incident_round_brief(
        session, reason="reinvestigation", exclude_latest_sample=False,
    ))

    assert payload["prior_samples"][0]["query_name"] == "q1"


def test_brief_omits_samples_instead_of_slicing_json(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.problem = "异常描述" * 1000
    session.cycle_objective = "本轮目标" * 1000
    session.trace = _trace()
    session.query_evidence = [_sample("q1", wide=True), _sample("q2", wide=True)]

    payload = _payload(incident_round_brief(
        session, reason="query round completed", exclude_latest_sample=False,
    ))

    assert payload["prior_samples"] == []
    assert "prior_samples" in payload["omitted"]
    assert payload["trace"]["direct_cause"]


def test_brief_includes_open_issues_and_image_paths(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.trace = _trace()
    session.last_decision = IncidentDecision(
        status=IncidentStatus.NEEDS_INPUT, message="待确认", question="哪张工单？",
        assessment=WorkflowAssessment(
            phase=ProgressPhase.DIAGNOSING_CAUSE, reason="仍需现场信息。",
            missing=["缺少生产日志"], user_questions=["哪张工单？"],
        ),
    )
    image = tmp_path / "shot.png"
    image.write_bytes(b"image-bytes")
    session.image_evidence = [ImageEvidence(
        attachment_id="att-1", path=str(image), name=image.name, sha256="abc123",
        observations=[TaskObservation(source="image", summary="页面显示旧状态",
                                      reference=str(image))],
        unresolved=["看不清操作时间"],
    )]

    payload = _payload(incident_round_brief(session, reason="query round completed"))

    assert "缺少生产日志" in payload["open_issues"]
    assert payload["images"][0]["path"] == str(image)
    assert payload["images"][0]["sha256"] == "abc123"


def test_image_evidence_brief_is_bounded_and_valid(tmp_path: Path) -> None:
    session = _session(tmp_path)
    image = tmp_path / "shot.png"
    image.write_bytes(b"image-bytes")
    session.image_evidence = [ImageEvidence(
        attachment_id="att-1", path=str(image), name=image.name, sha256="abc123",
        observations=[TaskObservation(source="image", summary="可见旧状态",
                                      reference=str(image))],
    )]

    text = image_evidence_brief(session)

    assert text.startswith("<image_evidence>")
    assert _payload(text, tag="image_evidence")["images"][0]["path"] == str(image)


def test_same_named_queries_across_projects_are_kept_distinct(tmp_path: Path) -> None:
    session = _session(tmp_path)
    first = _sample("same_lookup")
    first.project_id = "ace-one"
    first.datasource_id = "ds-one"
    second = _sample("same_lookup")
    second.project_id = "ace-two"
    second.datasource_id = "ds-two"
    session.query_evidence = [first, second]

    payload = _payload(incident_round_brief(
        session, reason="reinvestigation", exclude_latest_sample=False,
    ))

    identities = {(item["project_id"], item["datasource_id"])
                  for item in payload["prior_samples"]}
    assert identities == {("ace-one", "ds-one"), ("ace-two", "ds-two")}
