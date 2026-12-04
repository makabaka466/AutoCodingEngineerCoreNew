"""供人工审阅的数据修复草案。"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from autocoding_agent.model.database.query import QuerySource

PlanText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)]


PlanSQL = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=6000)]


class DataRepairPlan(BaseModel):
    """参数化修复草案，不是数据库写授权，也不交给查询执行器。"""

    datasource_id: str = Field(description="当前项目明确绑定的业务数据源ID，不沿用菜单库。")
    dialect: Literal["oracle", "sqlserver"] = Field(
        description="与绑定源一致的SQL方言；模板占位符Oracle为:name，SQL Server为@name。",
    )
    summary: PlanText = Field(description="修复目标及预期数据变化。")
    table: PlanText = Field(description="带Schema/Owner的目标表；一份方案只处理一个目标表。")
    scope: PlanText = Field(description="主键范围、旧值条件及排除项，禁止笼统描述全部数据。")
    expected_rows: int | None = Field(
        default=None, ge=1, description="预期受影响行数；未知则为空。",
    )
    parameters: dict[str, PlanText] = Field(
        default_factory=dict, max_length=20, description="占位符名称及业务含义，不保存实际业务值。",
    )
    evidence_queries: list[PlanText] = Field(
        default_factory=list, max_length=6, description="本周期在此数据源成功执行的业务查询名称。",
    )
    precheck_sql: PlanSQL = Field(description="修复前SELECT模板，核对主键、旧值、预期影响行数。")
    repair_sql: PlanSQL = Field(description="参数化INSERT/UPDATE/DELETE模板；仅展示，禁止执行。")
    verify_sql: PlanSQL = Field(description="修复后SELECT模板，核对目标值及影响边界。")
    rollback_sql: PlanSQL = Field(description="基于留存旧值/主键的回退模板，不凭空编造旧值。")
    backup: PlanText = Field(description="执行前旧值和主键的留存办法，不在对话保存原始行。")
    transaction: PlanText = Field(description="事务及行数断言策略；异常回滚，禁止默认自动提交。")
    rollback_conditions: PlanText = Field(description="回退条件、并发变化核对和提交后回退限制。")
    risks: list[PlanText] = Field(
        min_length=1, max_length=6, description="业务、锁、并发及关联数据风险。",
    )
    source: QuerySource | None = Field(default=None, description="宿主从任务快照填入的来源。")
    review_notes: list[str] = Field(
        default_factory=list, description="宿主核对缺口，不代表SQL已验证。",
    )
