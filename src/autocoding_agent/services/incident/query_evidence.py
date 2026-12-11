"""从宿主已执行的业务查询中取出有界的展示数据，菜单与通用审计不包含样本。"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Sequence

from autocoding_agent.adapters.database_safety import safe_value, sensitive_columns
from autocoding_agent.adapters.task_artifact_store import redact_artifact_text
from autocoding_agent.model.database.query import (
    DEFAULT_QUERY_MAX_ROWS,
    DataQuery,
    QueryEvidenceSnapshot,
    QueryResult,
    sql_fingerprint,
)
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.task.event import EventType

MAX_QUERY_SAMPLES = 32
MAX_SAMPLE_BYTES = 64 * 1024
MAX_SAMPLE_COLUMNS = 24
_PRIVATE_COLUMN = re.compile(
    r"password|passwd|pwd|private.?key|signing.?key|access.?key|api.?key|"
    r"e.?mail|phone|mobile|tel(?:ephone)?(?:no|number|$)|fax|"
    r"(?:id|identity|credit|bank).?card|passport|social.?security|\bssn\b|"
    r"(?:home|mailing|street|residential|contact).?address|"
    r"(?:employee|staff|operator)(?:name|id|no|number)|(?:user|real|full|customer|patient|person|contact).?name|"
    r"用户名|操作人|创建人|联系电话|密码|口令|密钥|令牌|身份证|证件|银行卡|邮箱|邮件地址|手机|电话|地址|住址|姓名|联系人|工号",
    re.I,
)
# 文本值中明显的联系方式与凭据也可能出现在非敏感列（例如备注）里。
_PRIVATE_TEXT = re.compile(
    r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|"
    r"(?i:bearer\s+[\w.+/=~-]+|-----BEGIN [^\n]*PRIVATE KEY-----|"
    r"eyJ[\w-]+\.[\w-]+\.[\w-]+|"
    r"(?:password|secret|api[_-]?key|token|credentials?|pwd|密码|身份证|手机号|电话|邮箱)"
    r"[\s\"']*[:=：])"
)
_BUSINESS_KEY = re.compile(
    r"order|batch|lot|process|material|serial|barcode|part.?no|item.?code|"
    r"订单|工单|批次|批号|工序|物料|料号|条码|序列号|载具码|料盒码", re.I,
)
_PRIVATE_NUMBER = re.compile(r"(?<![A-Za-z0-9_-])(?:1[3-9]\d{9}|\d{17}[\dXx])(?![A-Za-z0-9_-])")

# 历史写入归因需区分目标表和操作记录表。仅标记直接读取原字段的简单查询；
# 联合、子查询或别名投影仍可正常调查，但不能据此自动认定独立写入记录。
_IDENTIFIER = r"(?:\w+|\[\w+\])"
_SINGLE_TABLE = re.compile(
    rf"\s*select\s+(?:\*|{_IDENTIFIER}(?:\s*,\s*{_IDENTIFIER})*)"
    rf"\s+from\s+(?P<table>{_IDENTIFIER}(?:\.{_IDENTIFIER}){{0,2}})"
    rf"(?:\s+with\s*\(\s*nolock\s*\))?\s+where\s+"
    rf"(?P<filters>{_IDENTIFIER}\s*=\s*[:@]\w+(?:\s+and\s+{_IDENTIFIER}\s*=\s*[:@]\w+)*)"
    rf"(?:\s+order\s+by\s+{_IDENTIFIER}(?:\s+(?:asc|desc))?"
    rf"(?:\s*,\s*{_IDENTIFIER}(?:\s+(?:asc|desc))?)*)?\s*;?\s*",
    re.I | re.S,
)


def _query_source(query: DataQuery) -> tuple[str | None, list[str]]:
    match = _SINGLE_TABLE.fullmatch(query.sql)
    if not match:
        return None, []
    columns = [name.strip("[]") for name, param in re.findall(
        rf"({_IDENTIFIER})\s*=\s*[:@](\w+)", match["filters"],
    ) if param in query.parameters]
    return match["table"].replace("[", "").replace("]", ""), columns


def _private_names(names: list[str]) -> set[str]:
    masked = set(sensitive_columns(names))
    return masked | {name for name in names if _PRIVATE_COLUMN.search(name.replace("_", ""))}


def _aliased_private_columns(sql: str, columns: list[str]) -> set[str]:
    """识别敏感来源列的别名；嵌套投影无法可靠还原列映射时仅保留脱敏结果。"""
    if not _private_names(re.findall(r"[\w$#]+", sql)):
        return set()
    projection = re.match(r"\s*SELECT\s+(.*?)\s+FROM\s", sql, re.I | re.S)
    if not projection or len(re.findall(r"\bSELECT\b", sql, re.I)) != 1:
        return set(columns)
    select_items = projection[1].split(",")
    if len(select_items) != len(columns):
        return set(columns)
    return {
        column for column, item in zip(columns, select_items, strict=True)
        if _private_names(re.findall(r"[\w$#]+", item))
    }


def capture_query_sample(
    query: DataQuery, result: QueryResult, *, event_id: str, cycle_number: int,
) -> QueryEvidenceSnapshot | None:
    """优先保留完整的小结果集；分别记录数据库截断以及展示采样的截断。"""
    if (query.query_kind != "sql" or result.catalog_info is not None
            or query.name != result.query_name
            or (query.datasource_id and result.source
                and query.datasource_id != result.source.datasource_id)):
        return None
    counts = Counter(result.columns)
    columns = [
        col for col in result.columns if col and len(col) <= 128 and counts[col] == 1
    ][:MAX_SAMPLE_COLUMNS]
    private = (_private_names(columns) | set(result.redacted_columns)
               | _aliased_private_columns(query.sql, result.columns))
    business_keys = {col for col in columns if _BUSINESS_KEY.search(col)}
    source_object, filter_columns = _query_source(query)
    snapshot = QueryEvidenceSnapshot(
        event_id=event_id, cycle_number=cycle_number, query_name=query.name,
        project_id=getattr(query, "project_id", None),
        sql_fingerprint=sql_fingerprint(query.sql), source=result.source,
        source_object=source_object, filter_columns=filter_columns,
        datasource_id=result.source.datasource_id if result.source else query.datasource_id,
        columns=columns, rows=[], returned_rows=result.returned_rows, truncated=result.truncated,
        sample_truncated=len(columns) != len(result.columns),
        redacted_columns=[col for col in columns if col in private],
    )
    # 序列化后的 UTF-8 字节才是 SQLite/JSON 快照实际成本。预留列级脱敏标记的空间。
    total = len(snapshot.model_dump_json().encode()) + len(json.dumps(
        columns, ensure_ascii=False,
    ).encode()) + 1
    if total > MAX_SAMPLE_BYTES:
        return None
    redacted = set(snapshot.redacted_columns)
    for row in result.rows[:DEFAULT_QUERY_MAX_ROWS]:
        record = {}
        for col in columns:
            if col not in row:
                snapshot.sample_truncated = True
                continue
            value = row[col]
            if col in private or isinstance(value, (dict, list, tuple)):
                record[col] = "[REDACTED]"
                redacted.add(col)
                continue
            value = safe_value(value)
            if isinstance(value, str):
                # 嵌套载荷可把任意敏感字段包装在普通列里，展示只接受独立标量。
                if (value.lstrip().startswith(("{", "[{", '<?xml'))
                        or _PRIVATE_TEXT.search(value)
                        or (col not in business_keys and _PRIVATE_NUMBER.search(value))):
                    value = "[REDACTED]"
                    redacted.add(col)
                else:
                    value, changed = redact_artifact_text(value)
                    if changed:
                        redacted.add(col)
                    if value.endswith("…") and len(value) >= 500:
                        snapshot.sample_truncated = True
            elif isinstance(value, float) and not math.isfinite(value):
                value = str(value)
            elif isinstance(value, int) and col not in business_keys:
                if _PRIVATE_NUMBER.fullmatch(str(value)):
                    value = "[REDACTED]"
                    redacted.add(col)
            record[col] = value
        size = len(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()) + 1
        if total + size > MAX_SAMPLE_BYTES:
            break
        snapshot.rows.append(record)
        total += size
    snapshot.sample_truncated |= len(snapshot.rows) != result.returned_rows
    snapshot.redacted_columns = [col for col in columns if col in redacted]
    return snapshot


def store_query_samples(
    session: IncidentSession, queries: Sequence[DataQuery], results: Sequence[QueryResult],
    event_id: str,
) -> None:
    """优先保留结论已引用的证据，以及尚未交给模型判断的新一批结果。"""
    for query, result in zip(queries, results, strict=True):
        sample = capture_query_sample(
            query, result, event_id=event_id, cycle_number=session.cycle_number,
        )
        if sample is not None:
            session.query_evidence.append(sample)
    samples = session.query_evidence
    overflow = len(samples) - MAX_QUERY_SAMPLES
    if overflow <= 0:
        return
    cited = set()
    if session.trace:
        cited = {
            (ref.event_id, ref.reference)
            for ref in [*session.trace.evidence, *session.trace.root_evidence]
            if ref.kind == "query" and ref.verified
        }
    # 历史报告中仅执行的查询与本轮未引用查询同等限量。无标记的旧报告沿用原先的留存优先级。
    historical_uncited = {
        (ref.get("event_id"), ref.get("query_name"), ref.get("datasource_id"))
        for event in session.events if event.type == EventType.TASK_COMPLETED
        for ref in event.data.get("query_evidence_refs", [])
        if isinstance(ref, dict) and ref.get("cited") is False
    }
    discard_first = [
        i for i, old in enumerate(samples)
        if (old.event_id, old.query_name, old.datasource_id) in historical_uncited
        or (old.cycle_number == session.cycle_number and old.event_id != event_id
            and (old.event_id, old.query_name) not in cited)
    ]
    discard = set(discard_first[:overflow])
    for i in range(len(samples)):
        if len(discard) >= overflow:
            break
        discard.add(i)
    session.query_evidence = [sample for i, sample in enumerate(samples) if i not in discard]
