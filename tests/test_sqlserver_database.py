from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from autocoding_agent.adapters.database_safety import ReadOnlyQueryError
from autocoding_agent.adapters.sqlserver_database import (
    SQLServerDatabaseReader,
    available_sqlserver_drivers,
)
from autocoding_agent.incident.models import DataQuery
from autocoding_agent.sqlserver_config import (
    SQLServerAuthentication,
    SQLServerConfigError,
    SQLServerConfigStore,
    SQLServerConnectionConfig,
)


class FakeSecrets:
    def __init__(self, password: str | None = None) -> None:
        self.password = password

    def get(self) -> str | None:
        return self.password

    def set(self, password: str) -> None:
        self.password = password

    def delete(self) -> None:
        self.password = None


class FakeCursor:
    __slots__ = ("description", "executions", "fetch_counts")

    def __init__(self) -> None:
        self.executions: list[tuple[str, tuple[object, ...]]] = []
        self.fetch_counts: list[int] = []
        self.description = [("id",), ("email",), ("auth_token",)]

    def execute(self, sql: str, *parameters: object) -> FakeCursor:
        self.executions.append((sql, parameters))
        return self

    def fetchmany(self, count: int) -> list[tuple[object, ...]]:
        self.fetch_counts.append(count)
        return [
            (1, "one@example.com", "secret-one"),
            (2, "two@example.com", "secret-two"),
            (3, "three@example.com", "secret-three"),
        ][:count]

    def fetchone(self) -> tuple[str]:
        return ("orders",)


class FakeConnection:
    def __init__(self) -> None:
        self.cursor_value = FakeCursor()
        self.closed = False
        self.timeout = 0

    def cursor(self) -> FakeCursor:
        return self.cursor_value

    def close(self) -> None:
        self.closed = True


def _config(**overrides: Any) -> SQLServerConnectionConfig:
    values: dict[str, Any] = {
        "server": "sql.internal",
        "port": 1433,
        "database": "orders",
        "driver": "ODBC Driver 17 for SQL Server",
        "authentication": SQLServerAuthentication.WINDOWS,
        "encrypt": True,
    }
    values.update(overrides)
    return SQLServerConnectionConfig(**values)


def test_sqlserver_config_store_keeps_password_out_of_json(tmp_path: Path) -> None:
    secrets = FakeSecrets()
    store = SQLServerConfigStore(tmp_path, secrets)
    config = _config(
        authentication=SQLServerAuthentication.SQL_PASSWORD,
        username="incident_reader",
    )

    state = store.save(config, "database-secret")

    document = json.loads(store.path.read_text(encoding="utf-8"))
    assert state.configured is True
    assert state.has_password is True
    assert secrets.password == "database-secret"
    assert "password" not in document
    assert "database-secret" not in store.path.read_text(encoding="utf-8")


def test_sqlserver_config_store_preserves_existing_password_when_blank(
    tmp_path: Path,
) -> None:
    secrets = FakeSecrets("existing-secret")
    store = SQLServerConfigStore(tmp_path, secrets)
    config = _config(
        authentication=SQLServerAuthentication.SQL_PASSWORD,
        username="incident_reader",
    )

    store.save(config, "")

    assert secrets.password == "existing-secret"


def test_sqlserver_config_rolls_back_password_when_json_replace_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets = FakeSecrets()
    store = SQLServerConfigStore(tmp_path, secrets)
    original = _config(
        authentication=SQLServerAuthentication.SQL_PASSWORD,
        username="old_reader",
    )
    store.save(original, "old-secret")
    original_json = store.path.read_text(encoding="utf-8")
    replacement = _config(
        database="new_orders",
        authentication=SQLServerAuthentication.SQL_PASSWORD,
        username="new_reader",
    )
    monkeypatch.setattr(
        "autocoding_agent.sqlserver_config.os.replace",
        lambda *_args: (_ for _ in ()).throw(OSError("replace failed")),
    )

    with pytest.raises(OSError, match="replace failed"):
        store.save(replacement, "new-secret")

    assert secrets.password == "old-secret"
    assert store.path.read_text(encoding="utf-8") == original_json


def test_sqlserver_config_requires_credentials_for_sql_auth(tmp_path: Path) -> None:
    store = SQLServerConfigStore(tmp_path, FakeSecrets())
    config = _config(authentication=SQLServerAuthentication.SQL_PASSWORD)

    with pytest.raises(SQLServerConfigError, match="用户名"):
        store.save(config, "secret")


def test_sqlserver_reader_binds_parameters_bounds_rows_and_redacts() -> None:
    connection = FakeConnection()
    captured: dict[str, object] = {}

    def connector(connection_string: str, **kwargs: object) -> FakeConnection:
        captured["connection_string"] = connection_string
        captured.update(kwargs)
        return connection

    reader = SQLServerDatabaseReader(
        _config(),
        max_rows=2,
        query_timeout_seconds=7,
        connector=connector,
    )

    result = reader.execute(
        DataQuery(
            name="order_users",
            purpose="Inspect affected users.",
            sql="SELECT id, email, auth_token FROM dbo.users WHERE id >= :minimum_id",
            parameters={"minimum_id": 1},
            max_rows=10,
        )
    )

    assert "ApplicationIntent=ReadOnly" in str(captured["connection_string"])
    assert "Trusted_Connection=yes" in str(captured["connection_string"])
    assert captured["autocommit"] is True
    assert connection.cursor_value.executions == [
        (
            "SELECT id, email, auth_token FROM dbo.users WHERE id >= ?",
            (1,),
        )
    ]
    assert connection.timeout == 7
    assert result.returned_rows == 2
    assert result.truncated is True
    assert result.redacted_columns == ["auth_token"]
    assert result.rows[0]["auth_token"] == "[REDACTED]"


def test_sqlserver_reader_defaults_to_60_seconds_and_100_rows() -> None:
    connection = FakeConnection()
    reader = SQLServerDatabaseReader(
        _config(),
        connector=lambda *_args, **_kwargs: connection,
    )
    query = DataQuery(
        name="bounded_default",
        purpose="Use the shared default result boundary.",
        sql="SELECT id, email, auth_token FROM dbo.users",
    )

    reader.execute(query)

    assert query.max_rows == 100
    assert reader.max_rows == 100
    assert connection.timeout == 60
    assert connection.cursor_value.fetch_counts == [101]


def test_sqlserver_parameter_binding_ignores_colons_inside_literals() -> None:
    connection = FakeConnection()
    reader = SQLServerDatabaseReader(
        _config(),
        connector=lambda *_args, **_kwargs: connection,
    )

    reader.execute(
        DataQuery(
            name="time_format",
            purpose="Keep the format literal intact.",
            sql="SELECT FORMAT(created_at, 'HH:mm') FROM dbo.orders WHERE id = :id",
            parameters={"id": 42},
        )
    )

    assert connection.cursor_value.executions[0] == (
        "SELECT FORMAT(created_at, 'HH:mm') FROM dbo.orders WHERE id = ?",
        (42,),
    )


def test_sqlserver_reader_safely_accepts_colon_and_at_named_parameters() -> None:
    connection = FakeConnection()
    reader = SQLServerDatabaseReader(
        _config(),
        connector=lambda *_args, **_kwargs: connection,
    )

    reader.execute(
        DataQuery(
            name="compatible_parameters",
            purpose="Accept SQL Server-style model output without interpolating values.",
            sql=(
                "SELECT @@ROWCOUNT, id FROM dbo.orders "
                "WHERE id >= @minimum_id AND id <= :maximum_id "
                "AND note = '@minimum_id'"
            ),
            parameters={"minimum_id": 1, "maximum_id": 9},
        )
    )

    assert connection.cursor_value.executions[0] == (
        "SELECT @@ROWCOUNT, id FROM dbo.orders "
        "WHERE id >= ? AND id <= ? AND note = '@minimum_id'",
        (1, 9),
    )


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE dbo.orders SET status = 'done'",
        "SELECT id FROM dbo.orders; DELETE FROM dbo.orders",
        "SELECT id INTO dbo.copy FROM dbo.orders",
        "SELECT id FROM dbo.orders -- unsafe comment",
    ],
)
def test_sqlserver_reader_rejects_non_read_only_sql(sql: str) -> None:
    reader = SQLServerDatabaseReader(_config(), connector=lambda *_args, **_kwargs: None)

    with pytest.raises(ReadOnlyQueryError):
        reader.execute(DataQuery(name="unsafe", purpose="Reject it.", sql=sql))


def test_sqlserver_drivers_prefer_modern_odbc_driver() -> None:
    drivers = available_sqlserver_drivers(
        lambda: ["SQL Server", "ODBC Driver 17 for SQL Server", "Other Driver"]
    )

    assert drivers == ["ODBC Driver 17 for SQL Server", "SQL Server"]


def test_sqlserver_drivers_include_legacy_native_client() -> None:
    drivers = available_sqlserver_drivers(
        lambda: [
            "SQL Server",
            "SQL Native Client",
            "ODBC Driver 18 for SQL Server",
            "Oracle in OraDB19Home1",
        ]
    )

    assert drivers == [
        "ODBC Driver 18 for SQL Server",
        "SQL Native Client",
        "SQL Server",
    ]


def test_legacy_driver_connection_string_omits_modern_keywords() -> None:
    reader = SQLServerDatabaseReader(
        _config(
            driver="SQL Server",
            authentication=SQLServerAuthentication.SQL_PASSWORD,
            username="reader",
        ),
        password="secret",
    )

    connection_string = reader._connection_string()

    assert "SERVER={sql.internal,1433}" in connection_string
    assert "UID={reader}" in connection_string
    assert "PWD={secret}" in connection_string
    assert "Encrypt=" not in connection_string
    assert "TrustServerCertificate=" not in connection_string
    assert "ApplicationIntent=" not in connection_string


def test_native_client_10_keeps_encryption_but_omits_read_routing() -> None:
    reader = SQLServerDatabaseReader(
        _config(driver="SQL Server Native Client 10.0"),
    )

    connection_string = reader._connection_string()

    assert "SERVER={sql.internal,1433}" in connection_string
    assert "Encrypt=yes" in connection_string
    assert "ApplicationIntent=" not in connection_string


def test_named_instance_server_does_not_append_port() -> None:
    reader = SQLServerDatabaseReader(
        _config(server=r"sql.internal\MES"),
    )

    connection_string = reader._connection_string()

    assert "SERVER={sql.internal\\MES}" in connection_string
    assert ",1433" not in connection_string


def procedure(**request):
    return DataQuery(
        name="read_rule", purpose="核对实际报错分支", query_kind="procedure_definition",
        procedure={"schema_name": "dbo", "name": "Demo';", **request},
    )


def test_procedure_pages_are_bound_versioned_and_keep_surrogate_pairs(monkeypatch):
    from autocoding_agent.services.database.query_execution import query_audit

    body = "a" * 3999 + "𠮷" + "NG功能测试" + "  "
    encoded = body.encode("utf-16-le")
    total = len(encoded) // 2
    connection = FakeConnection()

    def fetchone(cursor):
        sql, (anchor, start, schema, name, size) = cursor.executions[-1]
        assert "sys.sql_modules" in sql and "Demo" not in sql and "STRING_SPLIT" not in sql
        assert (anchor, schema, name, size) == (None, "dbo", "Demo';", 8000)
        return 47, "2026-12-02", total, None, start, encoded[start * 2:start * 2 + size]

    monkeypatch.setattr(FakeCursor, "fetchone", fetchone)
    reader = SQLServerDatabaseReader(_config(), connector=lambda *_args, **_kwargs: connection)
    q = procedure()
    first = reader.execute(q)
    meta = first.definition_info
    assert first.truncated and meta["next_offset"] == 3999 and meta["total_length"] == total
    following = procedure(offset=meta["next_offset"], revision=meta["revision"])
    second = reader.execute(following)
    chunks = [r["definition_chunk"] for r in first.rows + second.rows]
    assert "".join(chunks) == body and all(len(chunk) <= 500 for chunk in chunks)
    assert not second.truncated and second.definition_info["end_of_definition"]
    assert second.definition_info["next_offset"] is None and q.fingerprint != following.fingerprint
    audit = query_audit(q, first)
    assert audit["definition_info"] == meta and "aaaaa" not in str(audit)


@pytest.mark.parametrize("row,request_args,gap", [
    (None, {}, "未看到"),
    ((3, "stamp", None, None, 0, None), {}, "定义不可读"),
    ((3, "stamp", 20, 0, 0, b""), {"anchor": "现场报错"}, "未找到指定锚点"),
    ((3, "stamp", 20, None, 2, b""), {"revision": "old", "offset": 2}, "版本已变化"),
    ((3, "stamp", 20, None, 99, b""), {"revision": "3/stamp/20", "offset": 99}, "超出"),
])
def test_procedure_read_distinguishes_visibility_range_and_version(monkeypatch, row, request_args,
                                                                  gap):
    monkeypatch.setattr(FakeCursor, "fetchone", lambda self: row)
    reader = SQLServerDatabaseReader(_config(), connector=lambda *_args, **kwargs: FakeConnection())
    with pytest.raises(ReadOnlyQueryError, match=gap):
        reader.execute(procedure(**request_args))


def test_procedure_does_not_accept_custom_sql_or_unversioned_continuation():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="自定义 SQL"):
        DataQuery.model_validate({**procedure().model_dump(), "sql": "select 1"})
    with pytest.raises(ValidationError, match="续读"):
        procedure(offset=500)


def test_anchor_can_return_the_exact_condition_from_a_long_definition(monkeypatch):
    connection = FakeConnection()
    anchor = "NG功能测试/阻抗测试"
    body = "WHERE IsValid=1 AND TestResult='OK' ELSE " + anchor
    start = 2500

    def fetchone(cursor):
        sql, values = cursor.executions[-1]
        assert anchor not in sql and values[:2] == (anchor, 0)
        return 4, "stamp", start + len(body), start + 1, start, body.encode("utf-16-le")

    monkeypatch.setattr(FakeCursor, "fetchone", fetchone)
    reader = SQLServerDatabaseReader(_config(), connector=lambda *_args, **kw: connection)
    result = reader.execute(procedure(anchor=anchor))
    assert result.rows[0]["definition_chunk"] == body
    assert result.definition_info["start_offset"] == start
    assert result.definition_info["end_of_definition"] and not result.truncated
