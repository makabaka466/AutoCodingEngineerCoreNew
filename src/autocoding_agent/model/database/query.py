"""Database query contracts shared by development and incident workflows."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from autocoding_agent.model.common import NonEmptyText

QueryParameter = str | int | float | bool | None

# Shared conservative defaults for database evidence in both workflows.
DEFAULT_QUERY_MAX_ROWS = 100
DEFAULT_QUERY_TIMEOUT_SECONDS = 60


class ProcedureRead(BaseModel):
    """从 SQL Server 当前库读取指定过程定义；offset 与版本来自上一次读取。"""

    schema_name: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    anchor: str | None = Field(default=None, min_length=1, max_length=200,
                               description="已知报错原文或标识，从首次匹配位置的上下文读取。")
    offset: int = Field(default=0, ge=0, le=1_073_741_823,
                        description="从零开始的 UTF-16 单元位置，续读使用返回的 next_offset。")
    revision: str | None = Field(default=None, min_length=1, max_length=100,
                                 description="续读时原样传入上一页的对象版本。")

    @model_validator(mode="after")
    def check_continuation(self):
        if self.offset and (self.anchor or not self.revision):
            raise ValueError("续读须使用上一页的 revision 和 next_offset，不能同时指定 anchor")
        return self


class DataQuery(BaseModel):
    """A minimal parameterized read-only query proposed by either workflow."""

    name: NonEmptyText
    purpose: NonEmptyText
    datasource_id: str | None = Field(
        default=None, description="Authorized project datasource ID. Required when ambiguous.",
    )
    project_id: str | None = Field(
        default=None,
        description="查询归属的项目 ID；区域任务可指定，省略时使用主项目绑定。",
    )
    query_kind: Literal["sql", "menu_catalog", "procedure_definition"] = Field(
        default="sql", description="查询业务数据、菜单目录或 SQL Server 存储过程定义。"
    )
    procedure: ProcedureRead | None = Field(
        default=None, description="procedure_definition 专用；仅查目录元数据，不执行业务过程。")
    refresh_catalog: bool = Field(default=False, description="强制刷新菜单目录缓存。")
    sql: str = Field(
        default="",
        description=(
            "Parameterized read-only SQL. Use :name placeholders; the SQL Server host also "
            "accepts @name defensively and binds values without string interpolation."
        )
    )
    parameters: dict[str, QueryParameter] = Field(
        default_factory=dict,
        description="Values keyed by placeholder name, without ':' or '@'.",
    )
    max_rows: int = Field(default=DEFAULT_QUERY_MAX_ROWS, ge=1, le=DEFAULT_QUERY_MAX_ROWS)

    @model_validator(mode="after")
    def validate_query_kind(self):
        if (self.query_kind == "procedure_definition") != (self.procedure is not None):
            raise ValueError("procedure_definition 必须指定 procedure，其他查询不能设置该字段")
        if self.procedure and (self.sql.strip() or self.parameters):
            raise ValueError("读取过程定义时不接受自定义 SQL 或参数")
        if self.query_kind == "sql" and not self.sql.strip():
            raise ValueError("sql 查询必须提供非空 SQL")
        if self.query_kind == "menu_catalog" and (self.sql.strip() or self.parameters):
            raise ValueError("菜单目录只使用已配置 SQL 和参数，请勿在请求中覆盖")
        if self.refresh_catalog and self.query_kind != "menu_catalog":
            raise ValueError("只有菜单目录支持刷新")
        return self

    @property
    def fingerprint(self) -> str:
        if self.procedure is not None:
            # 名称、锚点与偏移可能区分不同证据页，无需将搜索文本写入审计。
            return hashlib.sha256(self.procedure.model_dump_json().encode()).hexdigest()
        return sql_fingerprint(self.sql)


class QuerySource(BaseModel):
    """查询来源；环境是用户配置标签，不代表程序验证过部署环境。"""

    datasource_id: str = Field(description="稳定数据源 ID")
    name: str = Field(description="数据源展示名称")
    environment: str = Field(description="用户配置的环境标签")
    schema_name: str = Field(default="", description="预期 Schema/Owner，SQL 应显式限定")
    database_type: str = Field(default="sqlserver", description="数据库方言")


class QueryResult(BaseModel):
    """Bounded query result used by the active model and incident evidence capture."""

    query_name: str
    source: QuerySource | None = None
    columns: list[str]
    rows: list[dict[str, Any]]
    returned_rows: int
    truncated: bool = False
    redacted_columns: list[str] = Field(default_factory=list)
    catalog_info: dict[str, Any] | None = Field(
        default=None, description="目录来源、完整性及缓存摘要，不包含菜单行。"
    )
    definition_info: dict[str, Any] | None = Field(
        default=None, description="实际命中的过程、定义版本、已读范围与下一页位置，不含正文。")


class QueryEvidenceSnapshot(BaseModel):
    """异常报告可展示的查询结果，与来源审计通过事件 ID、查询名和 SQL 指纹绑定。"""

    event_id: str
    cycle_number: int = Field(ge=1)
    query_name: str
    project_id: str | None = None
    sql_fingerprint: str
    source_object: str | None = Field(
        default=None, description="可从单表原字段查询明确识别的对象，旧样本或复杂查询可为空。"
    )
    filter_columns: list[str] = Field(default_factory=list, description="参数等值筛选的原字段名。")
    source: QuerySource | None = None
    datasource_id: str | None = None
    columns: list[str]
    rows: list[dict[str, QueryParameter]]
    returned_rows: int = Field(ge=0, description="数据源本次实际返回的记录数。")
    truncated: bool = Field(description="数据库查询是否还有超过行数上限的结果。")
    sample_truncated: bool = Field(description="展示快照是否缩短了行、列或值。")
    redacted_columns: list[str] = Field(default_factory=list)


class QueryObservationStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class QueryObservation(BaseModel):
    """Persisted audit metadata; raw database rows are intentionally excluded."""

    query_name: str
    project_id: str | None = None
    definition_info: dict[str, Any] | None = None
    source: QuerySource | None = None
    datasource_id: str | None = None
    purpose: str
    status: QueryObservationStatus = QueryObservationStatus.SUCCEEDED
    stage: str | None = None
    returned_rows: int = Field(default=0, ge=0)
    truncated: bool = False
    redacted_columns: list[str] = Field(default_factory=list)
    catalog_info: dict[str, Any] | None = Field(
        default=None, description="目录来源、完整性及缓存摘要，不包含菜单行。"
    )
    sql_fingerprint: str | None = None
    parameter_names: list[str] = Field(default_factory=list)
    error: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def sql_fingerprint(sql: str) -> str:
    """Identify a query shape without storing SQL values or business result rows."""

    normalized = re.sub(r"\s+", " ", sql).strip().casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
