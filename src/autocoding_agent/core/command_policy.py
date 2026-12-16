"""只读 Bash 命令白名单；宿主在工具执行前复核模型提出的命令。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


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


def read_only_command_rules(allowed_tools: Sequence[str]) -> str:
    """只列出本轮实际授权的命令前缀。完整命令可能带参数，不回显给模型。"""
    _, prefixes = _allowed_commands(allowed_tools)
    if not prefixes:
        return "Use Read, Glob and Grep. No Bash commands.\n"
    commands = ", ".join(sorted(prefixes))
    return (
        f"Use Read, Glob and Grep. Bash only for: {commands}. "
        "Use one command from the workspace root with authorized paths. "
        "Avoid cd, chaining, pipes, redirection and shell substitution.\n"
    )


def _split_args(command: str) -> list[str]:
    """按空白切分，保留引号内内容；调用前已拒绝引号外的控制符。"""

    args: list[str] = []
    current: list[str] = []
    quote: str | None = None
    for character in command:
        if quote is not None:
            if character == quote:
                quote = None
            else:
                current.append(character)
        elif character in "'\"":
            quote = character
        elif character.isspace():
            if current:
                args.append("".join(current))
                current = []
        else:
            current.append(character)
    if current:
        args.append("".join(current))
    return args


def _git_read_only_target(command: str) -> tuple[str | None, str | None]:
    """跳过 git 全局选项，返回 (子命令, -C 目录)；无子命令时返回 None。"""

    args = _split_args(command)
    if not args or args[0] != "git":
        return None, None
    index, chdir = 1, None
    while index < len(args):
        token = args[index]
        if token == "-C":
            if index + 1 >= len(args):
                return None, None
            chdir = args[index + 1]
            index += 2
            continue
        if token in {"-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token, chdir
    return None, None


@dataclass(frozen=True)
class _FileCommandSpec:
    """只读文件命令的选项形态；参数必须逐个落在工作区内。"""

    flags: frozenset[str]
    value_flags: frozenset[str] = frozenset()


# 只放宽「读取工作区内文件」的命令；路径由守卫逐个校验，不做通配放行。
_READ_ONLY_FILE_COMMANDS = {
    "wc": _FileCommandSpec(frozenset({"-l", "-w", "-c", "-m", "-L"})),
    "head": _FileCommandSpec(frozenset({"-q", "-v", "-n", "-c"}), frozenset({"-n", "-c"})),
    "tail": _FileCommandSpec(frozenset({"-q", "-v", "-n", "-c"}), frozenset({"-n", "-c"})),
}


def _cd_compound(command: str) -> tuple[str, str] | None:
    """识别 `cd <工作区内目录> && <单条命令>`；其余组合仍按 shell 控制符拒绝。"""

    if not command.startswith("cd "):
        return None
    head, separator, tail = command.partition("&&")
    if not separator:
        return None
    directory = head[3:].strip().strip('"').strip("'")
    remainder = tail.strip()
    if not directory or not remainder:
        return None
    # 余下部分仍含组合符时交回通用规则拒绝，不在这里放宽。
    if "&&" in remainder or _unsafe_shell_operator(remainder) is not None:
        return None
    return directory, remainder


def _resolved_root(value: str) -> Path | None:
    if not value:
        return None
    try:
        return Path(value).expanduser().resolve()
    except (OSError, ValueError):
        return None


def _within_roots(path: str, roots: Sequence[Path]) -> bool:
    if not roots:
        return True
    try:
        candidate = Path(path).expanduser()
        # 相对路径与 `_path_within_workspace` 一致：相对工作区根解析，而不是宿主进程目录。
        if not candidate.is_absolute():
            candidate = roots[0] / candidate
        resolved = candidate.resolve()
    except (OSError, ValueError):
        return False
    return any(resolved.is_relative_to(root) for root in roots)


class BashCommandGuard:
    """只接受白名单内的单条命令，不允许用 shell 组合绕过前缀规则。"""

    def __init__(
        self, allowed_tools: Sequence[str], *, workspace_roots: Sequence[str] = (),
    ) -> None:
        self.exact, self.prefixes = _allowed_commands(allowed_tools)
        self.roots = tuple(
            root for root in (_resolved_root(value) for value in workspace_roots) if root
        )

    def _path_within_workspace(self, value: str) -> bool:
        if not self.roots:
            # 没有工作区根就无法证明读取是授权的，按拒绝处理。
            return False
        try:
            candidate = Path(value).expanduser()
            if not candidate.is_absolute():
                candidate = self.roots[0] / candidate
            resolved = candidate.resolve()
        except (OSError, ValueError):
            return False
        return any(resolved.is_relative_to(root) for root in self.roots)

    def _inspect_read_only_file_command(
        self, command: str, name: str,
    ) -> BashPolicyViolation | None:
        """放行只读文件命令，但每个路径参数都必须在工作区内。"""

        spec = _READ_ONLY_FILE_COMMANDS[name]
        args = _split_args(command)
        paths: list[str] = []
        index = 1
        while index < len(args):
            token = args[index]
            if token.startswith("-") and token != "-":
                flag = token.split("=", 1)[0]
                if flag not in spec.flags and flag not in spec.value_flags:
                    return BashPolicyViolation(command, f"{name} 不支持选项 {flag}。")
                if flag in spec.value_flags and "=" not in token:
                    if index + 1 >= len(args):
                        return BashPolicyViolation(command, f"{name} 选项 {flag} 缺少取值。")
                    index += 2
                    continue
                index += 1
                continue
            paths.append(token)
            index += 1
        if not paths:
            return BashPolicyViolation(command, f"{name} 至少需要一个工作区内的文件路径。")
        for path in paths:
            if not self._path_within_workspace(path):
                return BashPolicyViolation(command, f"{name} 的参数超出当前工作区授权范围。")
        return None

    def _inspect_git(self, command: str) -> BashPolicyViolation | None:
        """`git -C <dir> status` 这类带全局选项的只读命令也应被接受。"""

        subcommand, chdir = _git_read_only_target(command)
        if subcommand is None:
            return BashPolicyViolation(
                command, "git 命令缺少可识别的只读子命令。",
            )
        if f"git {subcommand}" not in self.prefixes and f"git {subcommand}" not in self.exact:
            return BashPolicyViolation(
                command,
                "当前调查未授权这个 git 子命令，请使用本轮工具清单中的命令。",
            )
        if chdir and not _within_roots(chdir, self.roots):
            return BashPolicyViolation(command, "git -C 目录超出当前工作区授权范围。")
        return None

    def inspect(self, tool_name: str, raw_input: object) -> BashPolicyViolation | None:
        if tool_name.casefold() != "bash":
            return None
        command = str(raw_input.get("command") or "").strip() if isinstance(raw_input, dict) else ""
        return self._inspect_command(command)

    def _inspect_command(self, command: str) -> BashPolicyViolation | None:
        if not command:
            return BashPolicyViolation(command, "Bash 命令为空。")
        compound = _cd_compound(command)
        if compound is not None:
            directory, remainder = compound
            if not self._path_within_workspace(directory):
                return BashPolicyViolation(command, "cd 目标目录超出当前工作区授权范围。")
            violation = self._inspect_command(remainder)
            if violation is not None:
                return BashPolicyViolation(command, violation.reason)
            return None
        control = _unsafe_shell_operator(command)
        if control:
            return BashPolicyViolation(
                command,
                f"只读调查不允许 shell 控制符 {control!r}；请一次只运行一条白名单命令。",
            )
        if command in self.exact:
            return None
        name = command.split(maxsplit=1)[0]
        if name in _READ_ONLY_FILE_COMMANDS and name in self.prefixes:
            return self._inspect_read_only_file_command(command, name)
        for prefix in sorted(self.prefixes, key=len, reverse=True):
            if command == prefix or command.startswith(prefix + " "):
                return None
        if command == "git" or command.startswith("git "):
            return self._inspect_git(command)
        return BashPolicyViolation(
            command,
            "该命令不在本轮只读白名单内，请按当前工具清单选择命令。",
        )


def command_policy_repair_prompt(reason: str, blocked_command: str = "") -> str:
    """给模型一次纠正机会，不暴露宿主环境或安全实现细节。"""

    detail = f" 被拦截的命令（已脱敏）：{blocked_command}。" if blocked_command else ""
    return (
        "ACE 拦截了一条不在只读白名单内的 Bash 命令，未采纳其结果。"
        "按本轮工具清单选择一个获准的命令，不要串联命令或重定向。"
        "工作目录已经是项目根目录，不需要 `cd`；"
        "查看或搜索代码优先使用 Read、Grep、Glob。"
        f"{detail}"
        f"原因：{reason[:300]}"
    )


def command_policy_wrapup_prompt(reason: str, blocked_command: str = "") -> str:
    """多次拦截后关闭 Bash，要求模型基于已有证据给出决策而不是暂停对话。"""

    detail = f" 被拦截的命令（已脱敏）：{blocked_command}。" if blocked_command else ""
    return (
        "ACE 已多次拦截不在只读白名单内的 Bash 命令，本轮后续已关闭 Bash 工具。"
        "请仅使用 Read、Glob、Grep 基于已核对证据继续调查并尽快提交结构化决策；"
        "仍缺少的信息请在决策中向用户说明，不要重复请求被拦截的命令。"
        f"{detail}"
        f"原因：{reason[:300]}"
    )
