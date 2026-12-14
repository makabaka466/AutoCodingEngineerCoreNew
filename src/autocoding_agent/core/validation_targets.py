"""按验证命令的实际目标绑定证据，供宿主执行与 Claude Code 事件解析共用。"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from autocoding_agent.services.investigation.project_scope import ProjectScope, ScopeEntry

# 同一个短参数在不同工具里含义不同，例如 pytest 的 -c 需要配置文件，go 的 -c 不取值。
_OPTION_VALUES = {
    "pytest": {
        "-c", "--config-file", "-p", "-k", "-m", "-o", "--override-ini", "--rootdir",
        "--junitxml", "--junit-xml", "--log-file", "--basetemp", "--ignore", "--ignore-glob",
        "--deselect", "--html", "--cov-config", "--cov-report", "--capture", "--tb",
        "--maxfail", "--durations", "--color", "--import-mode", "-n", "--dist", "--timeout",
    },
    "ruff": {
        "--config", "--output-file", "--output-format", "--cache-dir", "--exclude",
        "--extend-exclude", "--select", "--extend-select", "--ignore", "--extend-ignore",
        "--target-version", "--line-length", "--stdin-filename",
    },
    "dotnet": {
        "-c", "--configuration", "-f", "--framework", "-o", "--output", "--artifacts-path",
        "-s", "--settings", "--results-directory", "-l", "--logger", "--filter", "--collect",
        "-r", "--runtime", "--arch", "--os", "-v", "--verbosity", "--test-adapter-path",
    },
    "go": {
        "-run", "-bench", "-count", "-timeout", "-o", "-outputdir", "-coverprofile",
        "-coverpkg", "-covermode", "-p", "-vet", "-tags", "-parallel", "-modfile",
    },
}
_TARGET_OPTIONS = {
    "npm": {"--prefix", "--workspace", "-w"},
    "cargo": {"--manifest-path"},
    "dotnet": {"--project", "--solution"},
}
_INFO_ONLY = {
    "--help", "-h", "/?", "--version", "-V", "--list", "--list-tests", "--collect-only",
    "--co", "--show-files", "--show-settings", "--no-run", "--dry-run",
}
_SWITCHES = {
    "pytest": {"--disable-warnings", "--no-header", "--no-summary", "--lf", "--ff", "--fail-fast"},
    "ruff": {"--check", "--diff", "--no-cache", "--isolated", "--quiet", "-q", "-v"},
    "dotnet": {"--no-build", "--no-restore", "--nologo", "--no-incremental", "--no-dependencies"},
    "go": {"-v", "-c", "-race", "-cover", "-json", "-short", "-failfast"},
}


def split_command(command: str) -> list[str]:
    """解析一条命令的参数边界。保留 Windows 反斜线，不做 shell 变量或通配符展开。"""
    if any(char in command for char in "\r\n\0"):
        raise ValueError("验证命令必须是单行文本。")
    lexer = shlex.shlex(command, posix=True)
    lexer.whitespace_split = True
    lexer.escape = lexer.commenters = ""
    args = list(lexer)
    if not args or not args[0]:
        raise ValueError("验证命令不能为空。")
    return args


def _targets(args: list[str]) -> list[str]:
    """只取项目选择参数和验证对象。无法区分参数值与目标时保留未归属状态。"""
    tool = Path(args[0].replace("\\", "/")).name.casefold().removesuffix(".exe")
    rest = args[1:]
    if _INFO_ONLY.intersection(rest):
        raise ValueError("查看帮助、版本或列出测试不能证明验证成功。")
    if tool in {"python", "pythonw"} and rest[:1] == ["-m"] and len(rest) > 1:
        tool, rest = rest[1], rest[2:]
    if tool == "npm" and rest[:1] == ["run"]:
        rest = rest[1:]
    if tool != "pytest":
        subcommands = {
            "ruff": {"check", "format"}, "dotnet": {"build", "test"},
            "npm": {"test", "lint", "typecheck"}, "go": {"test"}, "cargo": {"test"},
        }
        if not rest or rest[0] not in subcommands.get(tool, set()):
            raise ValueError("没有可归属的验证目标。")
        rest = rest[1:]

    targets: list[str] = []
    options = _TARGET_OPTIONS.get(tool, set())
    tokens = iter(rest)
    for token in tokens:
        if token == "--" or (tool == "go" and token == "-args"):
            # dotnet、cargo、npm 会把分隔符后的参数转交测试运行器。
            if tool in {"pytest", "ruff"}:
                targets.extend(tokens)
            break
        key, equal, value = token.partition("=")
        if key in options:
            target = value if equal else next(tokens, "")
            if key in {"--workspace", "-w"} and not {"/", "\\"}.intersection(target):
                raise ValueError("npm 工作区名称不能直接作为项目路径。")
            targets.append(target)
        elif tool in {"cargo", "npm"}:
            # 包名、脚本名及测试过滤词都不是文件路径。
            continue
        elif key in _OPTION_VALUES[tool]:
            if not equal and not next(tokens, ""):
                raise ValueError("缺少验证选项值。")
        elif token.startswith("-"):
            if equal or key in _SWITCHES[tool]:
                continue
            if tool == "pytest" and re.fullmatch(r"-[qvsx]+", token):
                continue
            raise ValueError("验证参数无法准确归属。")
        elif tool == "dotnet" and re.match(r"/(?:p|property|logger|verbosity):", token, re.I):
            continue
        else:
            targets.append(token)
    if tool == "pytest":
        targets = [item.partition("::")[0] for item in targets]
    return targets


def command_project(
    command: str, workspace: str, root_projects: dict[str, str] | None,
) -> str | None:
    """逐个目标按最长授权根匹配。混合项目、越界或有歧义时不认领整条命令。"""
    if not root_projects:
        return None
    try:
        targets = _targets(split_command(command))
        cwd = Path(workspace).resolve()
        scope = ProjectScope(str(cwd), tuple(
            ScopeEntry(project, str(Path(root).resolve()))
            for root, project in root_projects.items()
        ))
        if not targets:
            return scope.project_for_root(str(cwd)) if len(scope.entries) == 1 else None
        projects = set()
        for target in targets:
            if not target or target.startswith("@"):
                return None
            entry, _ = scope.entry_for_path(cwd / target.replace("\\", "/"))
            projects.add(entry.project_id)
        return projects.pop() if len(projects) == 1 else None
    except (ValueError, OSError, RuntimeError):
        return None
