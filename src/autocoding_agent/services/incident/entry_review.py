"""核验诊断入口、截图与兼容页面记录，返回允许主流程采取的纠正动作。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from autocoding_agent.model.conversation.message import MessageAttachment
from autocoding_agent.model.incident.decision import (
    IncidentCompletionKind,
    IncidentDecision,
    IncidentQueryStage,
    IncidentStatus,
)
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.investigation.assessment import ResultKind
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.services.incident.source_clues import source_investigation_hint
from autocoding_agent.services.investigation.assessment import (
    cycle_events,
    defer_unresolved_questions,
    read_fingerprint,
)
from autocoding_agent.services.investigation.entry_verification import (
    accept_entry,
    entry_verification_gaps,
)
from autocoding_agent.services.investigation.project_paths import session_roots

# 旧任务没有结构化的历史写入目标。这两个线索只用于决定是否补问模型，不能作为原因证据。
_WHERE_WRITTEN = re.compile(
    r"哪里|哪儿|哪处|来源|写入方|谁|(?:哪(?:一?[个次段]|些)|什么)(?:业务)?"
    r"(?:操作|页面|接口|功能|程序|代码|方法|任务|服务|脚本|保存|提交)"
    r"|\b(?:who|origin|source)\b|\bwhich (?:page|action|method|job|service|process)\b"
    r"|\bwhere (?:was|were|is|are|did|does)\b", re.I,
)
_WRITE_ACTION = re.compile(
    r"写入|插入|修改|更新|失效|作废|删除|覆盖|篡改|写的|改的"
    r"|\b(?:update[ds]?|insert(?:ed)?|delet(?:e|ed)|invalidat(?:e|ed)|wrote|written)\b", re.I,
)

# 暂停时用户能看懂的缺口；内部补证再指定契约字段和查询形状。
WRITE_EVIDENCE_GAP = (
    "还要核对目标行的时间、写入代码和对应操作。较早的日志不能解释后来产生的记录。"
    "具体哪一次操作只有在两侧能对上唯一变更流水时才能确定。"
)
WRITE_REVIEW_HINT = (
    "复用已核验的源码和业务查询。目标状态及独立操作记录分别使用有界单表查询，直接选择原表字段，"
    "两侧均用本案同一业务标识参数作等值过滤。目标表限定名必须与 entry.data_object 一致。"
    "以 historical_write 引用 state_query 和 operation_query，在 write_link 填两侧业务键列。"
    "多行按 state_time/operation_time 逐行对时，并关联目标行标识或引用按业务键整批更新的源码行"
    "（batch_write_ref）。旧日志覆盖不到新行时，按目标表和写入字段追查其他功能，包括不记日志的分支。"
    "历史写入归因需指明核实的数据源和目标表；已确认的页面可保留为入口。"
    "若按业务键整批更新且没有两侧逐行关联，使用 batch_write_ref，省略两侧行标识。"
    "只有取得唯一变更流水才声明 write_claim=execution 并填两侧事件字段。"
    "已能区分写入功能时按 function 交付，明确哪次操作仍未知；仅有候选路径则保留 needs_upstream。"
)


@dataclass(frozen=True)
class EntryReview:
    decision: IncidentDecision
    conflict_deferred: bool
    retry_entry: bool
    retry_page: bool
    retry_hint: str = ""
    writer_retry: bool = False
    query_review_source: str | None = None


_OMITTED_ENTRY = "本轮未明确确认历史入口是否仍适用，不能自动沿用。"


def _review_query_scope(session: IncidentSession, decision: IncidentDecision,
                        command_id: str) -> tuple[str | None, str]:
    """同案业务查询漏报入口时允许一次内部重交；纠正不能换到另一环境或另一页面。"""
    binding = session.database_binding
    if (not session.entry_contract_version or decision.status != IncidentStatus.QUERY_REQUIRED
            or decision.query_stage != IncidentQueryStage.BUSINESS_DATA or not binding
            or (session.project and session.project != binding.project)):
        return None, ""
    default = binding.binding.default_for("business_data")
    sources = {q.datasource_id or default for q in decision.queries}
    events = cycle_events(session)
    pending_source = None
    # 已执行过纠正后的业务 SQL，后续独立查询恢复正常的项目绑定校验。
    for event in reversed(events):
        if event.command_id != command_id or event.actor != "host":
            continue
        if (event.type == EventType.DATABASE_QUERIES_EXECUTED
                and event.data.get("query_stage") == "business_data"):
            break
        source = event.data.get("query_review_source")
        if event.type == EventType.POLICY_REPAIR_REQUESTED and source:
            pending_source = source
            if sources != {source}:
                return None, "本次补查的数据源与该异常已核验的数据源不一致。请确认异常所属环境。"
            entry = decision.entry
            if entry and entry.kind != "data" and (
                entry.kind != "page" or set(entry.source_paths) != set(
                    event.data.get("reviewed_page_paths", [])
                )
            ):
                return None, "本次补查切换了报错页面。请确认是否要调查另一个页面。"
            break
    previous = session.investigation_entry
    if (decision.entry or not previous or previous.kind != "page" or not previous.source_paths
            or previous.state == "excluded" or previous.conflicts not in ([], [_OMITTED_ENTRY])
            or (decision.page and (
                decision.page.unresolved_conflicts
                or set(decision.page.source_paths) != set(previous.source_paths)
            ))):
        return None, ""
    if pending_source:
        return pending_source, ""
    # 旧版可能已将同一个入口降级为“漏填”。只接受仍与直接原因同目标的本周期已核验记录。
    identity = previous if previous.state == "confirmed" else session.trace_entry
    reads = {event.id for event in events if event.type == EventType.TOOL_FINISHED}
    if (not identity or identity.state != "confirmed" or identity.conflicts
            or identity.kind != "page" or set(identity.source_paths) != set(previous.source_paths)
            or not any(ref.kind == "code" and ref.verified and ref.event_id in reads
                       for ref in identity.evidence)):
        return None, ""
    known = {item.source.datasource_id if item.source else item.datasource_id
             for item in session.query_observations[session.cycle_query_observation_start:]
             if item.stage == "business_data" and item.status == "succeeded"
             and not item.catalog_info}
    if len(known) == 1 and sources == known and sources.issubset(binding.binding.source_ids):
        return next(iter(sources)), ""
    return None, ""


def review_entry(
    session: IncidentSession, decision: IncidentDecision, attachments: list[MessageAttachment],
    command_id: str, *, page_correction_used: bool, user_message: str = "",
    entry_correction_used: bool = False,
) -> EntryReview:
    # 页面缺失或身份冲突时延后诊断，避免未确认页面就查业务数据或完成。
    query_review_source, scope_gap = _review_query_scope(session, decision, command_id)
    if scope_gap:
        return EntryReview(IncidentDecision(
            status=IncidentStatus.NEEDS_INPUT, message="补查目标已改变，本次查询未执行。",
            question=scope_gap, clarification_kind="environment",
        ), True, False, False)
    if (session.entry_contract_version and decision.entry is None
            and session.investigation_entry is None):
        decision.entry = InvestigationEntry(
            kind="unknown", label="尚未声明入口",
            reason="模型未提供可核对的入口身份，需要补齐入口及操作引用。",
        )
    claimed_entry = decision.entry is not None and decision.entry.state == "confirmed"
    if decision.entry is not None:
        if decision.entry.kind == "page" and decision.page is not None:
            # 兼容显示字段不能携带与新入口冲突的路径或未解决身份矛盾。
            conflicts = [*decision.entry.conflicts, *decision.page.unresolved_conflicts]
            entry_paths = {path.replace("\\", "/").casefold()
                           for path in decision.entry.source_paths}
            separate_related_pages(session, decision, attachments, command_id)
            if any(path.replace("\\", "/").casefold() not in entry_paths
                   for path in decision.page.source_paths):
                conflicts.append("页面显示路径与调查入口路径不一致。")
            decision.entry.conflicts = list(dict.fromkeys(conflicts))[:6]
        elif decision.entry.kind != "page":
            decision.page = None
        decision.entry = accept_entry(session, decision.entry, diagnose_data=True)
    elif session.investigation_entry is not None:
        # 一旦采用入口契约，遗漏字段不能绕过确认条件或复活旧页面。
        previous = session.investigation_entry
        if previous.state == "excluded":
            decision.entry = previous.model_copy(deep=True)
        else:
            decision.entry = accept_entry(session, previous.model_copy(
                deep=True, update={"state": "candidate", "conflicts": previous.conflicts
                                   or [_OMITTED_ENTRY]},
            ))
    original = decision
    binding = session.database_binding
    business_default = binding.binding.default_for("business_data") if binding else None
    decision, conflict_deferred = defer_unresolved_page_conflict(
        decision, business_default=business_default,
    )
    entry_correction_requested = (
        conflict_deferred and claimed_entry and decision.entry is not None
        and decision.entry.kind != "unknown"
        and (not decision.entry.conflicts or (
            len(attachments) > 1 and decision.entry.conflicts
            == ["页面显示路径与调查入口路径不一致。"]
        ))
    )
    page_correction_requested = (
        conflict_deferred and decision.entry is None
        and decision.page is None and not page_correction_used
    )
    retry_hint = ""
    if conflict_deferred and query_review_source:
        retry_hint = (
            "本轮业务查询漏填 entry，SQL 未执行。请用已读报错页面和同库证据重新声明入口。"
            "若需调查谁写入数据，可用相同数据源和目标表作为 data 候选，继续收集写入证据。"
            "只有确有目标冲突时才向用户澄清。按业务键逐行对齐时间及写入范围，排查未写日志的更新分支。"
        )
    writer_retry = False
    entry = original.entry
    if (conflict_deferred and not entry_correction_used and not retry_hint
            and original.status == IncidentStatus.COMPLETED and entry
            and entry.state == "candidate" and entry.kind in {"page", "code", "api", "background"}
            and entry.source_paths and entry.evidence and not entry.conflicts
            and all(item.verified for item in entry.evidence)
            and not (original.assessment and original.assessment.user_questions)):
        # 入口身份与某条历史记录的来源是两个问题。允许模型用当前证据分别判定。
        retry_hint = (
            "已读取候选入口。对照用户说的操作、输入和当前代码，单独判断入口身份。"
            "吻合时可确认入口；哪条历史记录被显示等独立问题，缺证时单列。"
            "若仍有身份歧义，直接用 needs_input 提一个用户能区分候选的问题。"
            "复用已核验读取，不要把已读文件或已给的功能名再向用户索取。"
        )
    if (conflict_deferred and not claimed_entry
            and original.status == IncidentStatus.COMPLETED
            and original.completion_kind == IncidentCompletionKind.DIAGNOSIS
            and session.trace_contract_version >= 2
            and entry and entry.kind == "data" and entry.state == "candidate"
            and entry.data_object and not entry.conflicts
            and binding and entry.data_source in binding.binding.source_ids
            and not (original.assessment and original.assessment.user_questions)
            and any(item.kind == "code" and item.verified for item in entry.evidence)
            and ((original.trace and original.trace.direct_basis == "historical_write")
                 or any(_WHERE_WRITTEN.search(clue) and _WRITE_ACTION.search(clue)
                        for clue in (session.cycle_objective or session.problem, user_message)))):
        # 只触发内部复核。已读源码和同库查询并不能证明查询覆盖目标表或写入方实际执行过。
        query_ids = {item.event_id for item in entry.evidence if item.kind == "query"
                     and item.verified}
        if any(event.id in query_ids and event.type == EventType.DATABASE_QUERIES_EXECUTED
               and event.actor == "host" and event.data.get("query_stage") == "business_data"
               for event in cycle_events(session)):
            writer_retry = True
            retry_hint = (
                "请区分数据入口身份和历史写入归因。先复用同一业务库与业务键的查询，"
                "只有实际查询覆盖目标对象且与用户描述一致，才以 confirmed 引用该查询确认数据入口。"
                "单查写入方的表不足以确认目标表。若仅缺现场材料，只问能区分候选来源的问题。"
                + WRITE_REVIEW_HINT
            )
    if (not retry_hint and not entry_correction_requested
            and not (decision.page and decision.page.unresolved_conflicts)):
        retry_hint = source_investigation_hint(
            session, original, user_message, command_id, attachments, conflict_deferred,
        )
    decision = defer_unresolved_questions(decision)
    validate_decision(decision)
    return EntryReview(
        decision, conflict_deferred, entry_correction_requested or bool(retry_hint),
        page_correction_requested and not bool(retry_hint), retry_hint, writer_retry,
        query_review_source,
    )


def separate_related_pages(
    session: IncidentSession, decision: IncidentDecision,
    attachments: list[MessageAttachment], command_id: str,
) -> None:
    """只移动已按图号标注、有图像返回且本周期源码指纹仍有效的关联页。"""
    if len(attachments) < 2 or not decision.screenshot_clues:
        return
    reads = [event for event in cycle_events(session) if event.type == EventType.TOOL_FINISHED
             and str(event.data.get("tool_name", "")).lower() == "read"
             and event.data.get("is_error") is False]
    delivered = {event.data.get("image_number") for event in reads
                 if event.command_id == command_id and event.data.get("image_delivered")}
    if session.vision_model:
        # 复用图证时核对首次实际读图事件，不能伪造本轮 Read 或凭模型声称已看图。
        origins = {e.id: e.data.get("image_sha256") for e in session.events
                   if e.type == EventType.TOOL_FINISHED and e.data.get("image_delivered")}
        delivered = {
            number for number, image in enumerate(attachments, 1)
            for proof in session.image_evidence
            if proof.attachment_id == image.id and proof.number == number
            and proof.sha256 and origins.get(proof.read_event_id) == proof.sha256
        }
    primary = {path.replace("\\", "/").casefold() for path in decision.entry.source_paths}
    listed_paths = {p.replace("\\", "/").casefold() for p in decision.page.source_paths}
    if not primary.intersection(listed_paths):
        return
    for clue in decision.screenshot_clues:
        if (clue.role != "related" or clue.number > len(attachments)
                or clue.number not in delivered or not clue.source_path):
            continue
        path = clue.source_path.replace("\\", "/").casefold()
        if path in primary:
            continue
        for listed in decision.page.source_paths.copy():
            if listed.replace("\\", "/").casefold() != path:
                continue
            fingerprint = read_fingerprint(session_roots(session), listed)
            if fingerprint and any(
                str(e.data.get("path", "")).replace("\\", "/").casefold() == path
                and e.data.get("content_sha256") == fingerprint for e in reads
            ):
                decision.page.source_paths.remove(listed)
                if listed not in decision.page.related_paths:
                    decision.page.related_paths.append(listed)


def restore_verified_page(
    session: IncidentSession,
    decision: IncidentDecision,
) -> tuple[IncidentDecision, bool]:
    requires_page = decision.status == IncidentStatus.COMPLETED or (
        decision.status == IncidentStatus.QUERY_REQUIRED
        and decision.query_stage == IncidentQueryStage.BUSINESS_DATA
    )
    if (
        not requires_page
        or not decision.reuse_verified_page
        or decision.page is not None
        or session.located_page is None
        or session.located_page.unresolved_conflicts
    ):
        return decision, False
    return decision.model_copy(update={"page": session.located_page}), True


def defer_unresolved_page_conflict(
    decision: IncidentDecision, *, business_default: str | None = None,
) -> tuple[IncidentDecision, bool]:
    """缺少已验证页面或模型声明冲突时转为追问，不带着旧绑定执行 SQL。"""

    page = decision.page
    requires_verified_identity = decision.status == IncidentStatus.COMPLETED or (
        decision.status == IncidentStatus.QUERY_REQUIRED
        and decision.query_stage == IncidentQueryStage.BUSINESS_DATA
    )
    if not requires_verified_identity:
        return decision, False
    entry = decision.entry
    if entry is not None:
        # 数据入口先按明确的库/对象收集查询证据，不强制查找不存在的页面。
        source_matches = all(
            (query.datasource_id or business_default) == entry.data_source
            for query in decision.queries
        )
        collecting_data = (
            decision.status == IncidentStatus.QUERY_REQUIRED and entry.kind == "data"
            and entry.state == "candidate" and entry.data_source and entry.data_object
            and not entry.conflicts
            and source_matches
        )
        # 页面、接口和后台任务都可能需要查数据才能区分候选入口。
        code_refs = [item for item in entry.evidence if item.kind == "code"]
        collecting_code = (
            decision.status == IncidentStatus.QUERY_REQUIRED
            and entry.kind in {"page", "api", "background", "code"}
            and entry.state == "candidate" and bool(entry.source_paths)
            and not entry.conflicts and bool(code_refs)
            and all(item.verified for item in code_refs)
            and not (page is not None and page.unresolved_conflicts)
        )
        wrong_source = (entry.kind == "data"
                        and decision.status == IncidentStatus.QUERY_REQUIRED
                        and not source_matches)
        if ((entry.state == "confirmed" and not wrong_source)
                or collecting_data or collecting_code):
            return decision, False
        gaps = entry_verification_gaps(entry)
        if wrong_source:
            question = "请求使用的数据源与当前调查对象不一致。异常实际发生在哪个环境或子系统？"
        elif entry.state == "candidate" and entry.kind != "unknown" and not entry.conflicts:
            questions = decision.assessment.user_questions if decision.assessment else []
            question = next(iter(questions), None) or (
                f"现场出现异常的操作是否对应「{entry.label}」？如果不同，请说明是哪一步出现了差异。"
            )
        else:
            question = "出现这个现象前，你执行的是哪个业务操作？功能名、报错原文或截图任选一种。"
        assessment = decision.assessment.model_copy(deep=True) if decision.assessment else None
        if assessment:
            assessment.result = ResultKind.PARTIAL
            assessment.missing = list(dict.fromkeys([*gaps, *assessment.missing]))[:6]
        return IncidentDecision(
            status=IncidentStatus.NEEDS_INPUT, entry=entry,
            completion_kind=decision.completion_kind,
            message="入口仍待核对。\n" + "\n".join(gaps),
            question=question, assessment=assessment, findings=decision.findings,
            screenshot_clues=decision.screenshot_clues,
            clarification_kind="environment" if wrong_source else None,
        ), True
    if page is None:
        return (
            IncidentDecision(
                status=IncidentStatus.NEEDS_INPUT,
                completion_kind=decision.completion_kind,
                message="当前异常页面尚未确认，暂未执行业务数据查询或生成诊断结论。",
                question="出现异常前做了哪个业务操作？可以提供功能名称、报错原文或截图。",
            ),
            True,
        )
    if not page.unresolved_conflicts:
        return decision, False
    conflicts = "；".join(page.unresolved_conflicts[:2])
    return (
        IncidentDecision(
            status=IncidentStatus.NEEDS_INPUT,
            completion_kind=decision.completion_kind,
            message="页面候选仍有未解决的身份冲突，需要确认后才能继续。",
            question=(
                f"当前候选页面“{page.name}”存在以下冲突：{conflicts}。"
                "异常发生时，你在哪个功能做了什么操作？"
            ),
            page=page,
        ),
        True,
    )


def validate_decision(decision: IncidentDecision) -> None:
    requires_page = decision.status == IncidentStatus.COMPLETED or (
        decision.status == IncidentStatus.QUERY_REQUIRED
        and decision.query_stage == IncidentQueryStage.BUSINESS_DATA
    )
    if decision.entry is not None:
        # 入口路径及操作出处已由 accept_entry 校验；页面字段保留给旧任务。
        return
    if requires_page and decision.page is None:
        raise ValueError(
            "A verified page is required before business-data queries or completion."
        )
    if requires_page and decision.page is not None and not decision.page.source_paths:
        raise ValueError(
            "At least one verified workspace-relative source path is required before "
            "business-data queries or completion."
        )
    if requires_page and decision.page is not None and decision.page.unresolved_conflicts:
        raise ValueError(
            "Page identity still has unresolved conflicts; ask the user to confirm the "
            "candidate or gather narrower mapping evidence before completion."
        )
    paths: list[str] = []
    if decision.page is not None:
        paths.extend(decision.page.source_paths)
        paths.extend(decision.page.related_paths)
    for candidate in paths:
        path = Path(candidate)
        windows_path = PureWindowsPath(candidate)
        if (
            path.is_absolute()
            or path.drive
            or path.root
            or windows_path.drive
            or windows_path.root
            or ".." in path.parts
            or ".." in windows_path.parts
        ):
            raise ValueError(f"Model returned an out-of-workspace path: {candidate}")


def record_page_review(
    session: IncidentSession, entry_review: EntryReview, *, page_repaired: bool,
    command_id: str, run_id: str,
) -> None:
    """更新已确认的页面，并在宿主修复或延后决定时留下依据。"""
    decision = entry_review.decision
    if (
        decision.page is not None
        and decision.page.source_paths
        and not decision.page.unresolved_conflicts
        and (
            decision.status == IncidentStatus.COMPLETED
            or decision.query_stage == IncidentQueryStage.BUSINESS_DATA
        )
    ):
        session.located_page = decision.page
    elif (
        not decision.reuse_verified_page
        or decision.page is not None
        or decision.query_stage == IncidentQueryStage.PAGE_LOOKUP
    ):
        # 待确认候选仅留在 last_decision 中展示，不提升为已确认页面。
        # 否认/切换/重新查菜单时撤销旧绑定；历史证据仍保留在事件和对话中。
        session.located_page = None
    if decision.entry is not None and (
        decision.entry.kind != "page" or decision.entry.state != "confirmed"
    ):
        session.located_page = None
    # 页面字段被宿主补回或延后时留痕，便于追查决定为何发生变化。
    if page_repaired:
        session.events.append(
            AgentEvent(
                type=EventType.DECISION_REPAIRED,
                message=(
                    "Restored the omitted page from this cycle's previously verified "
                    "page context."
                ),
                actor="host",
                command_id=command_id,
                correlation_id=run_id,
                data={
                    "repair": "reuse_verified_page",
                    "decision_type": decision.status.value,
                    "query_stage": (
                        decision.query_stage.value if decision.query_stage else None
                    ),
                    "page": decision.page.name if decision.page else None,
                    "source_paths": (
                        list(decision.page.source_paths) if decision.page else []
                    ),
                    "cycle_number": session.cycle_number,
                    "workflow": "incident",
                },
            )
        )
    if entry_review.conflict_deferred:
        session.events.append(
            AgentEvent(
                type=EventType.DECISION_REPAIRED,
                message=(
                    "Deferred a page decision because verified identity was missing "
                    "or had unresolved conflicts."
                ),
                actor="host",
                command_id=command_id,
                correlation_id=run_id,
                data={
                    "repair": (
                        "request_missing_page_evidence"
                        if entry_review.retry_page
                        else (
                            "defer_unresolved_page_conflict"
                            if decision.page is not None
                            else "defer_missing_verified_page"
                        )
                    ),
                    "decision_type": decision.status.value,
                    "page": decision.page.name if decision.page else None,
                    "cycle_number": session.cycle_number,
                    "workflow": "incident",
                },
            )
        )
