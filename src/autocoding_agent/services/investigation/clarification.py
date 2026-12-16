"""区分技术缺口、业务歧义与系统限制，避免把内部困难转嫁给用户。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class GapKind(StrEnum):
    TECHNICAL = "technical"
    BUSINESS = "business"
    SYSTEM = "system"


@dataclass(frozen=True)
class Classification:
    kind: GapKind
    reason: str


_BUSINESS_HINTS = (
    "软失效", "物理删除", "删除", "历史数据", "是否影响", "以哪个为准",
    "部署环境", "生产环境", "测试环境", "哪个入口", "实际操作", "业务规则",
    "是否允许", "允许", "不允许", "清空", "保留", "迁移", "回滚", "审批",
)
_TECHNICAL_HINTS = (
    "现场日志", "异常记录", "补充日志", "日志", "截图", "页面截图", "复现",
    "字段名", "字段含义", "表结构", "数据表", "存储过程", "接口地址",
    "页面路径", "文件路径", "源码", "sql", "报错", "调用关系", "数据源",
)
_SYSTEM_HINTS = (
    "查询额度", "查询预算", "搜索预算", "模型调用", "超时", "上下文",
    "工具不可用", "输出上限",
)


def classify_questions(questions: list[str] | tuple[str, ...] | None) -> Classification | None:
    """按问题内容分类；无法判断时保留为业务澄清，避免误拦真实选择。"""

    if not questions:
        return None
    joined = " ".join(str(item) for item in questions if item).casefold()
    if not joined.strip():
        return None
    if any(hint.casefold() in joined for hint in _SYSTEM_HINTS):
        return Classification(GapKind.SYSTEM, "问题来自系统能力或预算限制。")
    has_business = any(hint.casefold() in joined for hint in _BUSINESS_HINTS)
    has_technical = any(hint.casefold() in joined for hint in _TECHNICAL_HINTS)
    if has_technical and not has_business:
        return Classification(GapKind.TECHNICAL, "问题可由 ACE 通过代码、数据或工具自主补齐。")
    if has_business:
        return Classification(GapKind.BUSINESS, "问题涉及只有用户能决定的业务选择。")
    return Classification(GapKind.BUSINESS, "未识别为技术缺口，保留必要澄清。")


def technical_gap_repair_prompt(questions: list[str] | tuple[str, ...]) -> str:
    listed = "\n".join(f"- {item}" for item in questions if item)
    return (
        "ACE 判断以下问题属于可以由你自行补齐的技术缺口，不需要向用户索取：\n"
        f"{listed}\n"
        "请使用当前只读工具读取源码、搜索入口、查询表结构或数据后自行核对；"
        "不得因为没有现成日志或截图就暂停询问。只有确实存在用户才能决定的业务选择时，"
        "才返回 needs_input 并只提出该业务问题。若受系统预算或工具限制无法继续，"
        "请明确说明已经查到哪一步、缺少什么能力、为什么无法继续，而不是笼统要求用户补充资料。"
    )
