"""从本轮真实工具权限生成调查指引，避免两条流程各自维护命令和 SQL 规则。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from autocoding_agent.core.command_policy import read_only_command_rules
from autocoding_agent.services.database.db_toolkit import TOOL_RULE


def database_tool_rules(
    remaining_queries: int, *, multiple_projects: bool = False,
) -> str:
    """仅给实际挂载的工具提供用法，保留两条流程共用的原调用入口。"""
    project = (
        "Use --project <id> for each target project. " if multiple_projects else ""
    )
    return f"""Use ace-db first for schema and business facts.
{project}Remaining queries: {remaining_queries}.
- ace-db sources
- ace-db tables --datasource <id> [--schema <schema>] [--like '%name%']
- ace-db describe --datasource <id> --schema <schema> --table <table>
- ace-db query --datasource <id> --name <unique> --sql "SELECT ..." --param k=v --max-rows 20
"""


def implementation_tool_rules(allowed_tools: Sequence[str]) -> str:
    """实施阶段只说明本轮真实提供的受控自检能力，不宣称禁止所有命令。"""

    return (
        "\n## Implementation self-check tools\n"
        + read_only_command_rules(allowed_tools)
        + "Edit/Write are limited to files listed in the approved snapshot. "
        "If a required file is outside that scope, stop before writing and request a "
        "scoped modify proposal. Host file fingerprints and patches are authoritative for "
        "what changed.\n"
    )


def investigation_tool_rules(    session: Any, allowed_tools: Sequence[str], remaining_queries: int,
    *, database_available: bool, incident: bool = False,
) -> str:
    """工具可用、仅可提交查询计划、无数据源三种情况互斥。额度耗尽不能换通道重试。"""
    rules = "\n## Investigation tools\n" + read_only_command_rules(allowed_tools)
    if not database_available:
        return rules + "No database tools this turn. Use other evidence and state gaps.\n"

    entry = getattr(session, "investigation_entry", None)
    page_possible = not entry or entry.kind in {"page", "unknown"} or entry.state == "excluded"
    if TOOL_RULE in allowed_tools and remaining_queries > 0:
        rules += database_tool_rules(
            remaining_queries, multiple_projects=len(session.project_bindings) > 1,
        )
        rules += "Reserve query_required for host-specific reads. "
    elif remaining_queries <= 0:
        return rules + "Query budget exhausted. Use existing evidence. Do not request more SQL.\n"
    else:
        rules += "Use query_required for related reads in one batch (up to five queries).\n"

    if page_possible:
        rules += """Only for unresolved pages without a plausible source path, use the configured
catalog first. Request menu_catalog separately without SQL or parameters. Refresh only if stale.
For legacy mappings only, try exact or prefix matches, then one fuzzy lookup (max 20 candidates).
"""
    if incident:
        stage = "page_lookup or business_data" if page_possible else "business_data"
        rules += f"For query_required use {stage}. "
    return rules + """SQL Server procedure_definition reads metadata only.
Use unique query names across projects and sources. In assessment.evidence cite project_id and
the query name as reference. The host binds the source from the execution record.
Only bounded SELECT/WITH, explicit nonsecret columns, :name binds, no comments or semicolons.
Start with max_rows=20 if size is unknown. Do not repeat completed reads or bypass limits.
Never ask the user to run SQL. Never print SQL as an instruction to the user.
data_repair is review-only. Bind business DB and keys/old values, verify rows and plan rollback
(SQL Server XACT_ABORT, Oracle no DDL). Never execute repair SQL via tools or queries.
"""
