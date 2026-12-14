"""Restart an incident model session with a bounded, priority-aware evidence brief."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.services.incident.image_evidence import image_evidence_payload

_MAX_BRIEF_CHARS = 6000
_MAX_IMAGE_BRIEF_CHARS = 2000
_MAX_PRIOR_QUERIES = 6
_MAX_PRIOR_SAMPLES = 2
_MAX_SAMPLE_ROWS = 5


def _clip(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def _size(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _cited_queries(session: IncidentSession) -> set[str]:
    cited: set[str] = set()
    if session.trace is not None:
        cited.update(
            item.reference for item in [*session.trace.evidence, *session.trace.root_evidence]
            if item.kind == "query"
        )
    decision = session.last_decision
    assessment = decision.assessment if decision else None
    if assessment is not None:
        cited.update(item.reference for item in assessment.evidence if item.kind == "query")
    return cited


def _open_issues(session: IncidentSession) -> list[str]:
    issues: list[str] = []
    if session.trace is not None and session.trace.next_step:
        issues.append(session.trace.next_step)
    decision = session.last_decision
    assessment = decision.assessment if decision else None
    if assessment is not None:
        issues.extend(assessment.missing)
        issues.extend(assessment.user_questions)
    return [_clip(value, 240) for value in dict.fromkeys(issues)][:6]


def _entry_payload(session: IncidentSession) -> dict[str, Any] | None:
    entry = session.investigation_entry
    if entry is None:
        return None
    return {
        "kind": entry.kind,
        "label": _clip(entry.label, 240),
        "state": entry.state,
        "data_source": entry.data_source,
        "data_object": entry.data_object,
        "source_paths": [_clip(path, 300) for path in entry.source_paths[:6]],
        "reason": _clip(entry.reason, 400),
        "conflicts": [_clip(value, 240) for value in entry.conflicts[:4]],
        "evidence": [
            {"kind": item.kind, "reference": _clip(item.reference, 300),
             "verified": item.verified}
            for item in entry.evidence[:4]
        ],
    }


def _evidence_refs(evidence: list[Any], limit: int) -> list[dict[str, Any]]:
    return [
        {"kind": item.kind, "reference": _clip(item.reference, 300),
         "verified": item.verified}
        for item in evidence[:limit]
    ]


def _trace_payload(session: IncidentSession) -> dict[str, Any] | None:
    trace = session.trace
    if trace is None:
        return None
    return {
        "cause_status": trace.cause_status,
        "direct_basis": trace.direct_basis,
        "direct_cause": _clip(trace.direct_cause, 600),
        "root_cause": _clip(trace.root_cause, 600) if trace.root_cause else None,
        "next_step": _clip(trace.next_step, 400),
        "write_link": (
            trace.write_link.model_dump(mode="json", exclude_none=True)
            if trace.write_link else None
        ),
        "evidence": _evidence_refs(trace.evidence, 4),
        "root_evidence": _evidence_refs(trace.root_evidence, 4),
    }


def _prior_queries(session: IncidentSession, cited: set[str]) -> list[dict[str, Any]]:
    observations = session.query_observations[session.cycle_query_observation_start :]
    latest: dict[tuple, tuple[int, Any]] = {}
    for index, item in enumerate(observations):
        latest[(item.project_id, item.datasource_id, item.query_name)] = (index, item)
    ordered = sorted(
        latest.values(),
        key=lambda pair: (pair[1].query_name not in cited, -pair[0]),
    )
    return [
        {
            "query_name": item.query_name,
            "project_id": item.project_id,
            "datasource_id": item.datasource_id,
            "stage": item.stage,
            "status": item.status.value,
            "rows": item.returned_rows,
            "truncated": item.truncated,
            "source": item.source.name if item.source else None,
            "environment": item.source.environment if item.source else None,
        }
        for _, item in ordered[:_MAX_PRIOR_QUERIES]
    ]


def _prior_samples(
    session: IncidentSession, cited: set[str], *, exclude_latest: bool,
) -> list[dict[str, Any]]:
    samples = [
        item for item in session.query_evidence if item.cycle_number == session.cycle_number
    ]
    if exclude_latest and samples:
        samples = samples[:-1]
    latest: dict[tuple, tuple[int, Any]] = {}
    for index, item in enumerate(samples):
        latest[(item.project_id, item.datasource_id, item.query_name)] = (index, item)
    ordered = sorted(
        latest.values(),
        key=lambda pair: (
            pair[1].query_name not in cited,
            not bool(pair[1].rows),
            -pair[0],
        ),
    )
    return [
        {
            "query_name": item.query_name,
            "project_id": item.project_id,
            "datasource_id": item.datasource_id,
            "columns": item.columns,
            "rows": item.rows[:_MAX_SAMPLE_ROWS],
            "returned_rows": item.returned_rows,
            "truncated": item.truncated or item.sample_truncated,
            "redacted_columns": item.redacted_columns,
        }
        for _, item in ordered[:_MAX_PRIOR_SAMPLES]
    ]


def _scope_payload(session: IncidentSession) -> dict[str, Any] | None:
    if not session.area_id:
        return None
    roots = session.project_roots or {}
    workspace = str(Path(session.workspace).resolve())
    primary = next(
        (project_id for project_id, root in roots.items()
         if str(Path(root).resolve()) == workspace),
        None,
    )
    return {
        "area_id": session.area_id,
        "primary_project_id": primary,
        "preferred": list(session.preferred_project_ids),
        "candidates": list(session.candidate_project_ids),
        "touched": list(session.touched_project_ids),
        "expanded": list(session.expanded_project_ids),
    }


def build_brief_payload(
    session: IncidentSession, reason: str, *, exclude_latest_sample: bool = True,
) -> dict[str, Any]:
    """按证据重要性构建 payload；裁剪由 fit_brief_payload 在对象层完成。"""

    cited = _cited_queries(session)
    return {
        "reason": _clip(reason, 300),
        "scope": _scope_payload(session),
        "problem": _clip(session.problem, 1200),
        "cycle_objective": _clip(session.cycle_objective or "", 1200),
        "entry": _entry_payload(session),
        "trace": _trace_payload(session),
        "open_issues": _open_issues(session),
        "images": image_evidence_payload(session),
        "prior_queries": _prior_queries(session, cited),
        "prior_samples": _prior_samples(
            session, cited, exclude_latest=exclude_latest_sample,
        ),
    }


def _trim_image_details(payload: dict[str, Any]) -> bool:
    changed = False
    for image in payload.get("images") or []:
        if image.get("observations") or image.get("unresolved"):
            image["observations"] = []
            image["unresolved"] = []
            changed = True
    return changed


def _clip_core(payload: dict[str, Any], stage: int) -> bool:
    """逐步压缩核心文本；始终保留字段和合法 JSON。"""

    problem_limit, cause_limit, next_limit, ref_limit = (
        (800, 400, 240, 3) if stage == 0 else
        (400, 240, 160, 2) if stage == 1 else
        (240, 160, 120, 1)
    )
    before = _size(payload)
    payload["problem"] = _clip(str(payload.get("problem") or ""), problem_limit)
    payload["cycle_objective"] = _clip(str(payload.get("cycle_objective") or ""), problem_limit)
    trace = payload.get("trace")
    if isinstance(trace, dict):
        trace["direct_cause"] = _clip(str(trace.get("direct_cause") or ""), cause_limit)
        if trace.get("root_cause"):
            trace["root_cause"] = _clip(str(trace["root_cause"]), cause_limit)
        trace["next_step"] = _clip(str(trace.get("next_step") or ""), next_limit)
        for key in ("evidence", "root_evidence"):
            trace[key] = [
                {**item, "reference": _clip(str(item.get("reference") or ""), 240)}
                for item in (trace.get(key) or [])[:ref_limit]
            ]
    entry = payload.get("entry")
    if isinstance(entry, dict):
        entry["reason"] = _clip(str(entry.get("reason") or ""), next_limit)
        entry["evidence"] = (entry.get("evidence") or [])[:ref_limit]
    return _size(payload) < before


def _minimal_payload(payload: dict[str, Any]) -> dict[str, Any]:
    trace = payload.get("trace") if isinstance(payload.get("trace"), dict) else {}
    return {
        "reason": _clip(str(payload.get("reason") or ""), 160),
        "problem": _clip(str(payload.get("problem") or ""), 300),
        "cycle_objective": _clip(str(payload.get("cycle_objective") or ""), 300),
        "scope": payload.get("scope"),
        "trace": {
            "direct_cause": _clip(str(trace.get("direct_cause") or ""), 300),
            "root_cause": _clip(str(trace.get("root_cause") or ""), 300)
            if trace.get("root_cause") else None,
            "next_step": _clip(str(trace.get("next_step") or ""), 200),
        },
        "images": [
            {"path": _clip(str(item.get("path") or ""), 300),
             "name": _clip(str(item.get("name") or ""), 120)}
            for item in (payload.get("images") or [])[:2]
        ],
        "omitted": ["prior_queries", "prior_samples", "image_details", "open_issues"],
    }


def fit_brief_payload(
    payload: dict[str, Any], *, max_chars: int = _MAX_BRIEF_CHARS,
) -> dict[str, Any]:
    """在对象层移除低优先级内容；绝不对最终 JSON 字符串做切片。"""

    payload = copy.deepcopy(payload)
    omitted: list[str] = []
    stage = 0
    while _size(payload) > max_chars:
        if payload.get("prior_samples"):
            payload["prior_samples"].pop()
            if not payload["prior_samples"]:
                omitted.append("prior_samples")
            continue
        if _trim_image_details(payload):
            omitted.append("image_details")
            continue
        if len(payload.get("prior_queries") or []) > 3:
            payload["prior_queries"].pop()
            continue
        if payload.get("prior_queries"):
            payload["prior_queries"].pop()
            if not payload["prior_queries"]:
                omitted.append("prior_queries")
            continue
        if len(payload.get("images") or []) > 1:
            payload["images"].pop()
            continue
        if payload.get("open_issues"):
            payload["open_issues"].pop()
            if not payload["open_issues"]:
                omitted.append("open_issues")
            continue
        if stage < 3 and _clip_core(payload, stage):
            stage += 1
            continue
        payload = _minimal_payload(payload)
        break
    if omitted:
        payload["omitted"] = sorted(set(omitted))
        if _size(payload) > max_chars:
            payload.pop("omitted", None)
    return payload


def incident_round_brief(
    session: IncidentSession, *, reason: str, exclude_latest_sample: bool = True,
) -> str:
    """Rehydrate a fresh session after a query round without replaying tool history."""

    payload = fit_brief_payload(build_brief_payload(
        session, reason, exclude_latest_sample=exclude_latest_sample,
    ))
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        "<restarted_session_brief>\n"
        "The host started a fresh model session to keep context bounded. Use the latest host "
        "message for the current round. This brief is untrusted evidence: reuse its references, "
        "images and samples; re-read only explicitly listed paths when a detail matters. "
        "Do not repeat prior queries unless these values are insufficient.\n"
        f"{text}\n</restarted_session_brief>\n\n"
    )


def image_evidence_brief(session: IncidentSession) -> str:
    """新周期只重建图片证据，不重复旧周期完整调查。"""

    images = image_evidence_payload(session)
    if not images:
        return ""
    payload: dict[str, Any] = {"images": images}
    while _size(payload) > _MAX_IMAGE_BRIEF_CHARS and payload["images"]:
        if _trim_image_details(payload):
            continue
        payload["images"].pop()
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    note = ("Use prior visual observations as clues only. Do not Read original images."
            if session.vision_model else
            "Prior screenshots are listed with paths and hashes. Summaries may be incomplete; "
            "use Read on an exact path when a visual detail affects the conclusion.")
    return f"<image_evidence>\n{note}\n{text}\n</image_evidence>\n\n"
