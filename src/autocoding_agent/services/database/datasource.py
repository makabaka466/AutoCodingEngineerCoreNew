"""项目数据源目录与任务只读路由；连接凭据继续由系统凭据管理器保管。"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from uuid import uuid4

from autocoding_agent.adapters.resource_lock import resource_lock
from autocoding_agent.config import Settings
from autocoding_agent.model.database.datasource import (
    DataSourceCatalog,
    DataSourceDefinition,
    ProjectDataSources,
    TaskDataSources,
)
from autocoding_agent.model.database.query import DataQuery, QueryResult, QuerySource
from autocoding_agent.oracle_config import OracleConfigStore, OracleConnectionConfig
from autocoding_agent.oracle_service import OracleConnectionService
from autocoding_agent.sqlserver_config import (
    KeyringSecretStore,
    SQLServerAuthentication,
    SQLServerConfigStore,
    SQLServerConnectionConfig,
)
from autocoding_agent.sqlserver_service import SQLServerConnectionService


def database_resource_key(
    database_type: str, config: SQLServerConnectionConfig | OracleConnectionConfig,
) -> str:
    """按实际配置目标合并数据源别名，不把来源ID、账号、凭据或业务值写入锁文件。"""
    target = (
        database_type.casefold(), config.server.strip().rstrip(".").casefold(), config.port,
        config.database.strip().casefold(), getattr(config, "identifier_type", "database"),
    )
    return hashlib.sha256(json.dumps(target, ensure_ascii=False).encode()).hexdigest()


class DataSourceService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.path = settings.data_dir / "database" / "datasources.json"

    def load(self) -> DataSourceCatalog:
        if not self.path.exists():
            return DataSourceCatalog()
        return DataSourceCatalog.model_validate_json(self.path.read_text(encoding="utf-8"))

    def _save(self, catalog: DataSourceCatalog) -> None:
        # 先完整校验，再原子替换，避免断电留下半份 JSON。
        catalog = DataSourceCatalog.model_validate(catalog.model_dump())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{uuid4().hex}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(catalog.model_dump_json(indent=2))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def connection(self, source_id: str, database_type: str | None = None):
        # 先验证 ID，不能让外部输入拼接成任意文件路径或凭据名。
        if not source_id.startswith("ds-") or not all(
            c.isascii() and (c.isalnum() or c in "-_") for c in source_id
        ):
            raise ValueError("无效数据源 ID")
        if database_type is None:
            definition = self.load().sources.get(source_id)
            database_type = definition.database_type if definition else "sqlserver"
        if database_type not in {"sqlserver", "oracle"}:
            raise ValueError("不支持的数据源类型")
        store_type = OracleConfigStore if database_type == "oracle" else SQLServerConfigStore
        store = store_type(
            self.settings.data_dir, secrets=KeyringSecretStore(source_id),
        )
        store.path = self.path.parent / "connections" / f"{source_id}.json"
        service_type = (
            OracleConnectionService if database_type == "oracle" else SQLServerConnectionService
        )
        return service_type(self.settings, store)

    def save_source(
        self, definition: DataSourceDefinition,
        config: SQLServerConnectionConfig | OracleConnectionConfig,
        password: str = "",
    ) -> None:
        expected_type = (
            OracleConnectionConfig if definition.database_type == "oracle"
            else SQLServerConnectionConfig
        )
        if not isinstance(config, expected_type):
            raise ValueError("连接参数与数据库类型不一致")
        catalog = self.load()
        old = catalog.sources.get(definition.datasource_id)
        if old is not None and old.database_type != definition.database_type:
            raise ValueError("已有数据源不能改变数据库类型，请新增数据源")
        self.connection(definition.datasource_id, definition.database_type).save(config, password)
        catalog.sources[definition.datasource_id] = definition
        catalog.connection_fingerprints[definition.datasource_id] = hashlib.sha256(
            config.model_dump_json().encode(),
        ).hexdigest()
        self._save(catalog)

    def bind_project(self, project: str, binding: ProjectDataSources) -> None:
        if not project.strip():
            raise ValueError("请先保存并选择项目")
        catalog = self.load()
        catalog.projects[project] = binding
        self._save(catalog)

    def snapshot(self, project: str) -> TaskDataSources | None:
        # 没有启用目录时兼容旧单连接；启用后，新任务不得回落到全局连接。
        if not self.path.exists():
            return None
        catalog = self.load()
        binding = catalog.projects.get(project, ProjectDataSources())
        sources = {key: catalog.sources[key] for key in binding.source_ids}
        return TaskDataSources(
            project=project, binding=binding, sources=sources,
            fingerprints={
                key: self._configuration(value, catalog.connection_fingerprints.get(key))[1]
                for key, value in sources.items()
            },
        )

    def _configuration(
        self, source: DataSourceDefinition, expected: str | None,
    ) -> tuple[SQLServerConnectionConfig | OracleConnectionConfig, str]:
        # 不读取密码；包含连接目标、Schema、环境及用途，配置变化不能静默影响旧任务。
        connection = self.connection(source.datasource_id, source.database_type)
        path = connection.store.path
        if not path.is_file():
            raise ValueError("数据源连接配置不存在，请重新保存")
        config = connection.store.config_model.model_validate_json(path.read_text(encoding="utf-8"))
        if hashlib.sha256(config.model_dump_json().encode()).hexdigest() != expected:
            raise ValueError("数据源连接与目录不一致，可能保存中断，请重新保存该数据源")
        payload = {"source": source.model_dump(), "connection": config.model_dump(mode="json")}
        return config, hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def execute(
        self, snapshot: TaskDataSources, query: DataQuery, stage: str | None,
        *, stop_requested: Callable[[], bool] | None = None,
    ) -> QueryResult:
        catalog = self.load()
        current = catalog.projects.get(snapshot.project, ProjectDataSources())
        if current != snapshot.binding:
            raise ValueError("任务的数据源授权或默认值已变化，请核对配置后新建任务")
        source_id = query.datasource_id
        if source_id is None:
            source_id = snapshot.binding.default_for(stage)
        if source_id is None:
            raise ValueError("数据源不明确：请依据子项目和环境指定 datasource_id，必要时询问用户")
        if source_id not in snapshot.binding.source_ids:
            raise ValueError("查询数据源不属于当前任务绑定的项目")
        source = catalog.sources.get(source_id)
        if source is None:
            raise ValueError("任务绑定的数据源已被移除")
        if query.procedure and (source.database_type != "sqlserver"
                                or stage not in {None, "business_data"}):
            raise ValueError("读取过程定义仅适用于项目业务查询中的 SQL Server 数据源")
        config, fingerprint = self._configuration(
            source, catalog.connection_fingerprints.get(source_id),
        )
        if fingerprint != snapshot.fingerprints.get(source_id):
            raise ValueError("任务绑定的数据源配置已变化，请核对环境后新建任务")
        query.datasource_id = source_id
        lock_path = (self.settings.data_dir / "runtime" / "datasource-locks"
                     / f"{database_resource_key(source.database_type, config)}.lock")
        with resource_lock(lock_path, stop_requested=stop_requested):
            # 排队期间配置也可能变更；先复核快照，再创建本次独立连接和启动查询超时。
            if self.snapshot(snapshot.project) != snapshot:
                raise ValueError("等待期间数据源授权或配置已变化，请核对后新建任务")
            connection = self.connection(source_id, source.database_type)
            password = connection.store.password_for(config)
            if config.authentication == SQLServerAuthentication.SQL_PASSWORD and not password:
                raise ValueError("数据源凭据不可用，请检查当前运行账户的连接配置")
            # 使用刚刚核验过的配置对象，不能重新读取文件后意外连接到另一个目标。
            reader = connection._reader(config, password)
            result = reader.execute(query)
        result.source = QuerySource.model_validate(source.model_dump())
        return result
