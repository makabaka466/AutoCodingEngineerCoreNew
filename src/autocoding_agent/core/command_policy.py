"""只读 Bash 命令白名单；宿主在工具执行前复核模型提出的命令。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


def _unsafe_shell_operator(command: str) -> str | None:
    """找出引号外的 shell 控制符；SQL 的 `>=`/`<>` 在参数引号内是安全的。"""

    quote: str | None = None
    escaped = False
    index = 0
    while index < len(command):
        character = command[index]
        if character in "\n\r":
            return character
        if escaped:
            escaped = False
            index += 1
            continue
        if character == "\\":
            escaped = True
            index += 1
            continue
        if quote is not None:
            if character == quote:
                quote = None
            elif quote == '"' and character in "`$":
                return character
            index += 1
            continue
        if character in "'\"":
            quote = character
            index += 1
            continue
        if character in ";&|<>`":
            return character
        if character == "$" and index + 1 < len(command):
            following = command[index + 1]
            if following == "(" or following.isalnum() or following in "_{":
                return "$"
        index += 1
    return None


@dataclass(frozen=True)
class BashPolicyViolation:
    command: str
    reason: str
    retryable: bool = True


def _allowed_commands(allowed_tools: Sequence[str]) -> tuple[set[str], set[str]]:
    exact: set[str] = set()
    prefixes: set[str] = set()
    for rule in allowed_tools:
        if not rule.startswith("Bash(") or not rule.endswith(")"):
            continue
        body = rule[5:-1].strip()
        if not body:
            continue
        if body.endswith(":*"):
            prefixes.add(body[:-2].strip())
        elif body.endswith(" *"):
            prefixes.add(body[:-2].strip())
        elif "*" in body:
            prefixes.add(body.split("*", 1)[0].strip())
        else:
            exact.add(body)
    return exact, prefixes


class BashCommandGuard:
    """只接受白名单内的单条命令，不允许用 shell 组合绕过前缀规则。"""

    def __init__(self, allowed_tools: Sequence[str]) -> None:
        self.exact, self.prefixes = _allowed_commands(allowed_tools)

    def inspect(self, tool_name: str, raw_input: object) -> BashPolicyViolation | None:
        if tool_name.casefold() != "bash":
            return None
        command = str(raw_input.get("command") or "").strip() if isinstance(raw_input, dict) else ""
        if not command:
            return BashPolicyViolation(command, "Bash 命令为空。")
        control = _unsafe_shell_operator(command)
        if control:
            return BashPolicyViolation(
                command,
                f"只读调查不允许 shell 控制符 {control!r}；请一次只运行一条白名单命令。",
            )
        if command in self.exact:
            return None
        for prefix in sorted(self.prefixes, key=len, reverse=True):
            if command == prefix or command.startswith(prefix + " "):
                return None
        return BashPolicyViolation(
            command,
            "该命令不在只读白名单内。仅允许 ace-db 和只读 git 命令。",
        )


def command_policy_repair_prompt(reason: str, blocked_command: str = "") -> str:
    """给模型一次纠正机会，不暴露宿主环境或安全实现细节。"""

    detail = f" 被拦截的命令（已脱敏）：{blocked_command}。" if blocked_command else ""
    return (
        "ACE 拦截了一条不在只读白名单内的 Bash 命令，未采纳其结果。"
        "只允许 `ace-db ...` 查询工具和 `git status/diff/log/show/blame/ls-files/rev-parse`。"
        "不要使用管道、重定向、分号、`&&`、命令替换或其它 shell 命令。"
        f"{detail}"
        f"原因：{reason[:300]}"
    )
