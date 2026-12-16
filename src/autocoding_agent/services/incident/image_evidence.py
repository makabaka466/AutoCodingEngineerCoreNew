"""把截图附件和模型观察保存为可跨会话复用的图片证据。"""

from __future__ import annotations

from pathlib import Path

from autocoding_agent.model.conversation.message import AttachmentKind, MessageAttachment
from autocoding_agent.model.incident.decision import IncidentDecision
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.investigation.assessment import TaskObservation
from autocoding_agent.model.investigation.image import ImageEvidence
from autocoding_agent.services.investigation.attachments import file_sha256
from autocoding_agent.services.investigation.vision import verified_images

_MAX_IMAGES = 8
_MAX_BRIEF_IMAGES = 5
_MAX_OBSERVATIONS = 3
_MAX_UNRESOLVED = 3


def _clip(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def _matches_attachment(reference: str, attachment: MessageAttachment, number: int) -> bool:
    text = reference.casefold()
    if attachment.name.casefold() in text or attachment.path.casefold() in text:
        return True
    return any(
        marker in text
        for marker in (f"图{number}", f"图 {number}", f"image {number}", f"image{number}",
                       f"#{number}")
    )


def _observations(
    decision: IncidentDecision, attachment: MessageAttachment, number: int,
    *, only_image: bool,
) -> list[TaskObservation]:
    result: list[TaskObservation] = []
    seen: set[tuple[str, str]] = set()

    def add(item: TaskObservation) -> None:
        key = (item.summary, item.reference)
        if key not in seen:
            seen.add(key)
            result.append(item)

    for clue in decision.screenshot_clues:
        if clue.number == number:
            add(TaskObservation(
                source="image", summary=_clip(clue.clue, 240),
                reference=_clip(clue.source_path or attachment.path, 240),
            ))
    analysis = decision.assessment.analysis if decision.assessment else None
    if analysis is not None:
        for observation in analysis.observations:
            if observation.source != "image":
                continue
            if only_image or _matches_attachment(observation.reference, attachment, number):
                add(observation)
    return result[:6]


def record_image_evidence(
    session: IncidentSession, decision: IncidentDecision,
    attachments: list[MessageAttachment],
) -> None:
    """每轮有图片时更新摘要；同一路径重发时保留最新观察，不复制图片正文。"""

    images = [item for item in attachments if item.kind == AttachmentKind.IMAGE]
    if not images:
        return
    previous = {item.path: item for item in session.image_evidence}
    updated: list[ImageEvidence] = []
    for number, attachment in enumerate(images, 1):
        existing = previous.get(attachment.path)
        clues = [clue for clue in decision.screenshot_clues if clue.number == number]
        unresolved = [
            _clip(clue.clue, 240) for clue in clues if clue.role == "unclear"
        ]
        observations = _observations(
            decision, attachment, number, only_image=len(images) == 1,
        )
        updated.append(ImageEvidence(
            attachment_id=attachment.id,
            path=attachment.path,
            name=attachment.name,
            sha256=existing.sha256 if existing and existing.sha256
            else file_sha256(attachment.path),
            cycle_number=session.cycle_number,
            observations=observations,
            unresolved=list(dict.fromkeys(unresolved))[:6],
        ))
    current_paths = {item.path for item in updated}
    kept = [item for item in session.image_evidence if item.path not in current_paths]
    session.image_evidence = [*kept, *updated][-_MAX_IMAGES:]


def image_evidence_payload(
    session: IncidentSession, *, limit: int = _MAX_BRIEF_IMAGES,
    image_ids: set[str] | None = None, reuse_previous: bool = False,
) -> list[dict[str, object]]:
    payload: list[dict[str, object]] = []
    images = verified_images(session) if session.vision_model else session.image_evidence
    # 图号随用户消息重置。按附件合并同一张图的整图和复核记录，不能拼入上轮同号图片。
    current = [item for item in images if item.cycle_number == session.cycle_number]
    if image_ids:
        current = [item for item in current if item.attachment_id in image_ids]
    elif not current and reuse_previous:
        current = [item for item in images if item.cycle_number == session.cycle_number - 1]
    groups: dict[str, list[ImageEvidence]] = {}
    for item in reversed(current):
        groups.setdefault(item.attachment_id, []).append(item)
    for records in list(groups.values())[:limit]:
        item = records[0]
        observations = dict.fromkeys(
            (obs.summary, obs.reference)
            for record in records if record.sha256 == item.sha256
            for obs in record.observations
        )
        payload.append({
            **({"number": item.number, "attachment_id": item.attachment_id, "focus": item.focus}
               if session.vision_model else {"path": _clip(item.path, 500),
                                             "name": _clip(item.name, 200), "sha256": item.sha256}),
            "cycle": item.cycle_number,
            "observations": [
                {"summary": _clip(summary, 240), "reference": _clip(reference, 240)}
                for summary, reference in list(observations)[:_MAX_OBSERVATIONS]
            ],
            "unresolved": [
                _clip(value, 240) for value in item.unresolved[:_MAX_UNRESOLVED]
            ],
        })
    return payload


def image_evidence_dirs(
    session: IncidentSession, *, limit: int = _MAX_BRIEF_IMAGES,
) -> tuple[str, ...]:
    directories: list[str] = []
    for item in reversed(session.image_evidence[-limit:]):
        parent = str(Path(item.path).parent)
        if parent not in directories:
            directories.append(parent)
    return tuple(directories[:limit])
