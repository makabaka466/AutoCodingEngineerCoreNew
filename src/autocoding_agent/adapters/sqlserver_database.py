"""Bounded, read-only SQL Server adapter for incident investigation."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from contextlib import closing
from typing import Any, Literal

import pyodbc

from autocoding_agent.adapters.database_safety import (
    ReadOnlyQueryError,
    safe_value,
    sensitive_columns,
    validate_read_only_sql,
)
from autocoding_agent.adapters.database_safety import (
    unique_column_names as _unique_column_names,
)
from autocoding_agent.database_models import (
    DEFAULT_QUERY_MAX_ROWS,
    DEFAULT_QUERY_TIMEOUT_SECONDS,
    DataQuery,
    QueryResult,
)
from autocoding_agent.sqlserver_config import (
    SQLServerAuthentication,
    SQLServerConnectionConfig,
)

Connector = Callable[..., Any]

# 使用目录视图与绑定值。按 UTF-16 单元截取有界二进制页，不依赖 STRING_SPLIT 或库的排序规则。
_PROCEDURE_PAGE = """
WITH target AS (
    SELECT p.object_id, p.modify_date, m.definition,
           CAST(? AS nvarchar(200)) AS anchor_text, CAST(? AS bigint) AS requested_offset
    FROM sys.procedures AS p
    JOIN sys.schemas AS s ON s.schema_id = p.schema_id
    LEFT JOIN sys.sql_modules AS m ON m.object_id = p.object_id
    WHERE s.name = ? AND p.name = ?
), located AS (
    SELECT *, CHARINDEX(anchor_text, definition) AS anchor_pos FROM target
), windowed AS (
    SELECT *, CASE WHEN anchor_pos > 0 THEN
        DATALENGTH(LEFT(definition, anchor_pos - 1)) / 2 - 200 ELSE requested_offset END AS pos
    FROM located
)
SELECT object_id, CONVERT(varchar(30), modify_date, 126), DATALENGTH(definition) / 2,
       anchor_pos, start_pos,
       SUBSTRING(CONVERT(varbinary(max), definition), start_pos * 2 + 1, ?)
FROM windowed
CROSS APPLY (SELECT CASE WHEN pos < 0 THEN 0 ELSE pos END AS start_pos) AS bounds
"""


SQLServerDriverFamily = Literal["odbc", "native_client", "legacy"]


def sqlserver_driver_family(driver: str) -> SQLServerDriverFamily:
    """Classify a driver by the connection-string keywords it understands."""

    name = driver.casefold()
    if "odbc driver" in name:
        return "odbc"
    if "native client" in name:
        return "native_client"
    return "legacy"


def available_sqlserver_drivers(
    supplier: Callable[[], Sequence[str]] = pyodbc.drivers,
) -> list[str]:
    """Return installed SQL Server ODBC drivers, modern ones first."""

    drivers = [
        name
        for name in supplier()
        if "sql server" in name.casefold() or "sql native client" in name.casefold()
    ]

    def priority(name: str) -> tuple[int, int, str]:
        versions = re.findall(r"\d+", name)
        version = int(versions[0]) if versions else 0
        family = sqlserver_driver_family(name)
        rank = {"odbc": 2, "native_client": 1, "legacy": 0}[family]
        return (rank, version, name)

    return sorted(drivers, key=priority, reverse=True)


def _application_intent_supported(driver: str, family: SQLServerDriverFamily) -> bool:
    # ApplicationIntent arrived with SQL Server Native Client 11.0; older Native
    # Client and the built-in SQL Server driver reject it.
    if family == "odbc":
        return True
    if family == "native_client":
        versions = re.findall(r"\d+", driver)
        return bool(versions) and int(versions[0]) >= 11
    return False


class SQLServerDatabaseReader:
    """Read SQL Server through ODBC without exposing credentials to the model."""

    def __init__(
        self,
        config: SQLServerConnectionConfig,
        password: str | None = None,
        *,
        max_rows: int = DEFAULT_QUERY_MAX_ROWS,
        query_timeout_seconds: int = DEFAULT_QUERY_TIMEOUT_SECONDS,
        connector: Connector = pyodbc.connect,
    ) -> None:
        if max_rows < 1 or max_rows > 1000:
            raise ValueError("max_rows must be between 1 and 1000")
        if query_timeout_seconds < 1 or query_timeout_seconds > 60:
            raise ValueError("query_timeout_seconds must be between 1 and 60")
        if config.authentication == SQLServerAuthentication.SQL_PASSWORD:
            if not config.username or not password:
                raise ValueError("SQL Server username and password are required.")
        self.config = config
        self._password = password
        self.max_rows = max_rows
        self.query_timeout_seconds = query_timeout_seconds
        self._connector = connector

    @property
    def reference(self) -> str:
        return self.config.reference

    def test_connection(self) -> str:
        """Open the configured database and perform a harmless metadata query."""

        with closing(self._connect()) as connection:
            connection.timeout = self.query_timeout_seconds
            cursor = connection.cursor()
            cursor.execute("SELECT DB_NAME(), SERVERPROPERTY('ProductVersion')")
            row = cursor.fetchone()
        selected_database = str(row[0]) if row else self.config.database
        version = str(row[1]) if row and len(row) > 1 and row[1] else ""
        suffix = f" · SQL Server {version}" if version else ""
        return f"连接成功 · {self.config.server} / {selected_database}{suffix}"

    def describe_schema(self) -> str:
        """Return a bounded list of user tables and columns, never business rows."""

        sql = """
SELECT TOP 1000
    s.name AS schema_name,
    t.name AS table_name,
    c.column_id,
    c.name AS column_name,
    ty.name AS type_name,
    c.max_length,
    c.is_nullable
FROM sys.tables AS t
JOIN sys.schemas AS s ON s.schema_id = t.schema_id
JOIN sys.columns AS c ON c.object_id = t.object_id
JOIN sys.types AS ty ON ty.user_type_id = c.user_type_id
WHERE t.is_ms_shipped = 0
ORDER BY s.name, t.name, c.column_id
""".strip()
        try:
            with closing(self._connect()) as connection:
                connection.timeout = self.query_timeout_seconds
                cursor = connection.cursor()
                rows = cursor.execute(sql).fetchall()
        except pyodbc.Error as exc:
            raise ReadOnlyQueryError(self._safe_error("Schema inspection failed", exc)) from exc

        tables: dict[tuple[str, str], list[str]] = {}
        for schema_name, table_name, _column_id, column_name, type_name, length, nullable in rows:
            key = (str(schema_name), str(table_name))
            if key not in tables and len(tables) >= 100:
                break
            columns = tables.setdefault(key, [])
            if len(columns) < 100:
                nullability = " NULL" if bool(nullable) else ""
                size = f"({length})" if isinstance(length, int) and length > 0 else ""
                columns.append(f"{column_name} {type_name}{size}{nullability}")
        descriptions = [
            f"{schema}.{table}({', '.join(columns)})"
            for (schema, table), columns in tables.items()
        ]
        rendered = "\n".join(descriptions) or "No user tables were found."
        return f"Database dialect: Microsoft SQL Server (T-SQL).\n{rendered}"

    def execute(self, query: DataQuery) -> QueryResult:
        if query.query_kind == "procedure_definition":
            return self._read_procedure(query)
        validate_read_only_sql(query.sql)
        sql, values = _bind_named_parameters(query.sql, query.parameters)
        row_limit = min(query.max_rows, self.max_rows)
        try:
            with closing(self._connect()) as connection:
                connection.timeout = self.query_timeout_seconds
                cursor = connection.cursor()
                cursor.execute(sql, *values)
                raw_rows = cursor.fetchmany(row_limit + 1)
                columns = _unique_column_names(
                    [str(item[0]) for item in (cursor.description or [])]
                )
        except pyodbc.Error as exc:
            raise ReadOnlyQueryError(self._safe_error("Read-only query failed", exc)) from exc

        sensitive = sensitive_columns(columns)
        rows = [
            {
                column: "[REDACTED]" if column in sensitive else safe_value(value)
                for column, value in zip(columns, row, strict=True)
            }
            for row in raw_rows[:row_limit]
        ]
        return QueryResult(
            query_name=query.name,
            columns=columns,
            rows=rows,
            returned_rows=len(rows),
            truncated=len(raw_rows) > row_limit,
            redacted_columns=sensitive,
        )

    def _read_procedure(self, query: DataQuery) -> QueryResult:
        request = query.procedure
        page_units = 500 * min(query.max_rows, self.max_rows, 8)
        try:
            with closing(self._connect()) as connection:
                connection.timeout = self.query_timeout_seconds
                cursor = connection.cursor()
                row = cursor.execute(_PROCEDURE_PAGE, request.anchor, request.offset,
                                     request.schema_name, request.name, page_units * 2).fetchone()
        except pyodbc.Error as exc:
            raise ReadOnlyQueryError(self._safe_error("过程定义目录查询失败", exc)) from exc
        if not row:
            raise ReadOnlyQueryError(
                "此连接未看到指定过程，请核对当前数据库、Schema、过程名及对象可见性。")
        object_id, modified, total, anchor_pos, start, fragment = row
        if total is None or fragment is None:
            raise ReadOnlyQueryError("过程对象可见，但 SQL 定义不可读。请核对 VIEW DEFINITION、"
                                     "对象加密状态或是否为非 T-SQL 过程。")
        revision = f"{object_id}/{modified}/{total}"
        if request.revision and revision != request.revision:
            raise ReadOnlyQueryError("两次读取间过程版本已变化，请从头或按锚点重新读取。")
        if request.anchor and not anchor_pos:
            raise ReadOnlyQueryError("过程定义可读，未找到指定锚点。请换用实际标识或从开头读取。")
        if start > total:
            raise ReadOnlyQueryError("读取位置超出过程定义范围，请使用上次返回的 next_offset。")
        data = bytes(fragment)
        # 如果页边界恰好位于扩展汉字等代理对中间，把整字符交给下一页。
        if (start + len(data) // 2 < total
                and 0xD800 <= int.from_bytes(data[-2:], "little") <= 0xDBFF):
            data = data[:-2]
        if data and 0xDC00 <= int.from_bytes(data[:2], "little") <= 0xDFFF:
            if not request.anchor:
                raise ReadOnlyQueryError(
                    "读取位置位于 UTF-16 字符中间，请使用上次返回的 next_offset。")
            start, data = start + 1, data[2:]
        body = data.decode("utf-16-le")
        end = start + len(data) // 2
        # 每个普通结果单元仍最多 500 字；上下页以原定义偏移对齐。
        rows = [{"part": i // 500 + 1, "definition_chunk": body[i:i + 500]}
                for i in range(0, len(body), 500)]
        return QueryResult(
            query_name=query.name, columns=["part", "definition_chunk"], rows=rows,
            returned_rows=len(rows), truncated=end < total,
            definition_info={"schema_name": request.schema_name, "name": request.name,
                             "object_id": object_id, "revision": revision, "start_offset": start,
                             "next_offset": end if end < total else None, "total_length": total,
                             "end_offset": end, "end_of_definition": end == total},
        )

    def _connect(self) -> Any:
        try:
            return self._connector(
                self._connection_string(),
                autocommit=True,
                timeout=self.config.connection_timeout_seconds,
            )
        except pyodbc.Error as exc:
            raise ReadOnlyQueryError(self._safe_error("SQL Server connection failed", exc)) from exc

    def _connection_string(self) -> str:
        family = sqlserver_driver_family(self.config.driver)
        server = self.config.server
        # A named instance resolves its port through SQL Browser; appending one makes
        # the target invalid for both old and new drivers.
        if "\\" not in server and "," not in server:
            server = f"{server},{self.config.port}"
        if family == "odbc" and "\\" not in server:
            server = f"tcp:{server}"
        parts = [
            f"DRIVER={_odbc_value(self.config.driver)}",
            f"SERVER={_odbc_value(server)}",
            f"DATABASE={_odbc_value(self.config.database)}",
        ]
        if family in {"odbc", "native_client"}:
            parts.append(f"Encrypt={'yes' if self.config.encrypt else 'no'}")
            if self.config.encrypt:
                parts.append(
                    "TrustServerCertificate="
                    + ("yes" if self.config.trust_server_certificate else "no")
                )
        if _application_intent_supported(self.config.driver, family):
            parts.append("ApplicationIntent=ReadOnly")
        if self.config.authentication == SQLServerAuthentication.WINDOWS:
            parts.append("Trusted_Connection=yes")
        else:
            parts.extend(
                [
                    f"UID={_odbc_value(self.config.username or '')}",
                    f"PWD={_odbc_value(self._password or '')}",
                ]
            )
        return ";".join(parts)

    def _safe_error(self, prefix: str, error: Exception) -> str:
        detail = " ".join(str(error).split())
        if self._password:
            detail = detail.replace(self._password, "[REDACTED]")
        detail = re.sub(r"(?i)(PWD|password)\s*=\s*[^;\s]+", r"\1=[REDACTED]", detail)
        return f"{prefix}: {detail[:800]}"


def _odbc_value(value: str) -> str:
    return "{" + value.replace("}", "}}") + "}"


def _bind_named_parameters(
    sql: str,
    parameters: dict[str, str | int | float | bool | None],
) -> tuple[str, list[str | int | float | bool | None]]:
    values: list[str | int | float | bool | None] = []
    used: set[str] = set()
    rendered: list[str] = []
    index = 0
    quote: str | None = None
    while index < len(sql):
        character = sql[index]
        if quote is not None:
            rendered.append(character)
            if quote == "]" and character == "]":
                if index + 1 < len(sql) and sql[index + 1] == "]":
                    rendered.append(sql[index + 1])
                    index += 2
                    continue
                quote = None
            elif quote in {"'", '"'} and character == quote:
                if index + 1 < len(sql) and sql[index + 1] == quote:
                    rendered.append(sql[index + 1])
                    index += 2
                    continue
                quote = None
            index += 1
            continue
        if character in {"'", '"', "["}:
            quote = "]" if character == "[" else character
            rendered.append(character)
            index += 1
            continue
        if character in {":", "@"} and index + 1 < len(sql):
            # Preserve SQL Server system variables. Exact structured parameters are still
            # converted to pyodbc `?`, so values are never interpolated into SQL text.
            if character == "@" and sql[index + 1] == "@":
                rendered.append("@@")
                index += 2
                continue
            match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", sql[index + 1 :])
            if match:
                name = match.group(0)
                if name not in parameters:
                    raise ReadOnlyQueryError(f"Missing query parameter: {name}")
                used.add(name)
                values.append(parameters[name])
                rendered.append("?")
                index += len(name) + 1
                continue
        rendered.append(character)
        index += 1
    unused = set(parameters) - used
    if unused:
        raise ReadOnlyQueryError(f"Unused query parameters: {', '.join(sorted(unused))}")
    return "".join(rendered), values
