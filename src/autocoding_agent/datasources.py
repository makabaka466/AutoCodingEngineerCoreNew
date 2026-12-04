"""项目数据源服务的兼容入口。"""

from autocoding_agent.model.database.datasource import (
    DataSourceCatalog,
    DataSourceDefinition,
    ProjectDataSources,
    TaskDataSources,
)
from autocoding_agent.model.database.query import DataQuery, QueryResult, QuerySource
from autocoding_agent.services.database.datasource import DataSourceService, database_resource_key
from autocoding_agent.services.database.task_access import TaskDatabaseAccess, query_source

__all__ = [
    "DataQuery", "DataSourceCatalog", "DataSourceDefinition", "DataSourceService",
    "ProjectDataSources", "QueryResult", "QuerySource", "TaskDatabaseAccess",
    "TaskDataSources", "database_resource_key", "query_source",
]
