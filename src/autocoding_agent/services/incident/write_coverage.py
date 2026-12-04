"""核对操作发生时目标行是否存在，以及操作范围能否覆盖每一行。"""

import re
from datetime import datetime
from pathlib import Path

from autocoding_agent.model.database.query import QueryEvidenceSnapshot
from autocoding_agent.model.incident.trace import WriteLink
from autocoding_agent.model.investigation.assessment import WorkflowEvidence


def matches_batch_update(
    workspace: str, refs: list[WorkflowEvidence], link: WriteLink, table: str,
) -> bool:
    """只接受已读源码中可直接核对的单行 UPDATE。带额外行过滤的语句不能当作整批写。"""
    path, _, line = (link.batch_write_ref or "").rpartition(":")
    if not re.fullmatch(r"[1-9]\d{0,6}", line) or not any(
        r.kind == "code" and r.verified and Path(r.source_path) == Path(path) for r in refs
    ):
        return False
    root = Path(workspace).resolve()
    source = (root / path).resolve()
    if not source.is_relative_to(root) or source.suffix.lower() not in {".sql", ".cs", ".java"}:
        return False
    try:
        if source.stat().st_size > 4 * 1024 * 1024:
            return False
        with source.open(encoding="utf-8-sig", errors="replace") as stream:
            block = False
            for index, raw in enumerate(stream, 1):
                if "/*" in raw or block:
                    block = raw.rfind("/*") > raw.rfind("*/") if "*/" in raw else True
                    if index == int(line):
                        return False
                elif index == int(line):
                    break
            else:
                return False
    except (OSError, ValueError):
        return False
    statement = raw.strip()
    if source.suffix.lower() != ".sql":
        assignment = re.fullmatch(r'(?:string|String|var)\s+\w+\s*=\s*"([^;]+)"\s*;', statement)
        if not assignment:
            return False
        # 把单个变量拼接还原为占位符，不能把动态条件片段认作固定的 WHERE 条件。
        statement = re.sub(r"""'"\s*\+\s*\w+\s*\+\s*"'""", "?", assignment[1]).strip()
        if '"' in statement:
            return False
    update = re.fullmatch(
        r"update\s+(?P<table>[\w.]+)\s+set\s+(?P<assign>[^;]+?)\s+where\s+"
        r"(?P<key>\w+)\s*=\s*(?:[:@]\w+|\?)\s*;?", statement, re.I,
    )
    return bool(update and not re.search(r"\b(?:select|where|update)\b|--", update["assign"], re.I)
                and update["table"].casefold() in {table, table.split(".")[-1]}
                and update["key"].casefold() == link.state_key.casefold()
                and re.search(r"(?:^|,)\s*" + re.escape(link.state_effect) + r"\s*=",
                              update["assign"], re.I))


def covers_target_rows(
    state: QueryEvidenceSnapshot, operation: QueryEvidenceSnapshot, link: WriteLink,
    workspace: str, refs: list[WorkflowEvidence],
) -> bool:
    """同一 SN 内逐行匹配。时间先后只能排除不可能的写入，不能单独确认具体流水。"""
    by_row = bool(link.state_row_id or link.operation_row_id)
    by_time = bool(link.state_time or link.operation_time)
    exact = bool(link.state_event and link.operation_event)
    for sample, identity, stamp, key in (
        (state, link.state_row_id, link.state_time, link.state_key),
        (operation, link.operation_row_id, link.operation_time, link.operation_key),
    ):
        if by_row and (not identity or identity == key or identity not in sample.columns
                       or identity in sample.redacted_columns
                       or any(type(r.get(identity)) not in (int, str)
                              or r[identity] in ("", "[REDACTED]") for r in sample.rows)):
            return False
        if by_time and (not stamp or stamp not in sample.columns
                        or stamp in sample.redacted_columns):
            return False
        # 已取回时间时，漏报字段不能把明确的时间反证降级成只比对 SN。
        if not by_time and any(isinstance(v, str) and re.match(r"^\d{4}-\d\d-\d\d[ T]\d\d:", v)
                               for row in sample.rows for v in row.values()):
            return False
    if len(state.rows) > 1:
        if not by_time and not exact:
            return False
        if by_row:
            if len({r[link.state_row_id] for r in state.rows}) != len(state.rows):
                return False
        elif not exact and not matches_batch_update(
            workspace, refs, link, state.source_object.casefold(),
        ):
            return False
    try:
        # 驱动返回 ISO 日期时间。缺失、模糊的日期或混用无时区/有时区时间均不能确认。
        times = []
        if by_time:
            for sample, column in ((state, link.state_time), (operation, link.operation_time)):
                stamps = [row.get(column) for row in sample.rows]
                if not all(isinstance(s, str) and re.match(r"^\d{4}-\d\d-\d\d[ T]\d\d:", s)
                           for s in stamps):
                    return False
                times.append([datetime.fromisoformat(s) for s in stamps])
        return all(any(
            (not by_row or row[link.state_row_id] == event[link.operation_row_id])
            and (not by_time or times[0][i] <= times[1][j])
            and (not link.operation_effect
                 or row.get(link.state_effect) == event.get(link.operation_effect))
            for j, event in enumerate(operation.rows)
        ) for i, row in enumerate(state.rows))
    except (ValueError, TypeError):
        return False
