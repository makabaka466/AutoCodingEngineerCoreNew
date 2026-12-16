"""为一次只读调查准备临时 `ace-db` 工具与审计文件。"""

from __future__ import annotations

import json
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator
from uuid import uuid4

import autocoding_agent
from autocoding_agent.config import Settings

TOOL_NAME = "ace-db"
TOOL_RULE = f"Bash({TOOL_NAME}:*)"


@dataclass(frozen=True)
class DatabaseToolkit:
    audit_path: Path
    environment: dict[str, str]
    allowed_tools: tuple[str, ...]


def _python_executable() -> str:
    candidate = Path(sys.executable).with_name("python.exe")
    return str(candidate if candidate.is_file() else Path(sys.executable))


def _package_root() -> str:
    return str(Path(autocoding_agent.__file__).resolve().parent.parent)


def _used_names(session: Any) -> list[str]:
    names = {item.query_name for item in session.query_observations}
    # query_evidence 与 trace 只存在于异常会话；开发会话没有这两个字段。
    names.update(item.query_name for item in getattr(session, "query_evidence", []) or [])
    trace = getattr(session, "trace", None)
    if trace is not None:
        names.update(
            item.reference for item in [*trace.evidence, *trace.root_evidence]
            if item.kind == "query"
        )
    return sorted(name for name in names if name)


def _write_wrappers(
    root: Path, python: str, data_dir: Path, binding: Path, audit: Path,
    used_names: Path, max_queries: int,
) -> None:
    common = (
        '--data-dir "{data_dir}" --binding "{binding}" --audit "{audit}" '
        '--used-names "{used_names}" --max-queries "{max_queries}"'
    )
    cmd = root / f"{TOOL_NAME}.cmd"
    cmd.write_text(
        "@echo off\r\n"
        f'"{python}" -P -m autocoding_agent.services.database.db_tool '
        + common.format(
            data_dir=data_dir, binding=binding, audit=audit,
            used_names=used_names, max_queries=max_queries,
        )
        + " %*\r\n",
        encoding="utf-8",
    )
    shell = root / TOOL_NAME
    shell.write_text(
        "#!/bin/sh\n"
        f'exec "{python}" -P -m autocoding_agent.services.database.db_tool '
        + common.format(
            data_dir=data_dir, binding=binding, audit=audit,
            used_names=used_names, max_queries=max_queries,
        )
        + ' "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    try:
        shell.chmod(0o755)
    except OSError:
        pass


@contextmanager
def database_toolkit(
    session: Any, settings: Settings, *, max_queries: int,
) -> Iterator[DatabaseToolkit | None]:
    """没有绑定数据源或额度用完时不注入工具，仍保留只读 git 能力。"""

    authorized = {
        str(Path(root).expanduser().resolve())
        for root in (getattr(session, "authorized_roots", []) or [])
    }
    project_roots = getattr(session, "project_roots", {}) or {}
    bindings = {
        project_id: snapshot
        for project_id, snapshot in (getattr(session, "project_bindings", {}) or {}).items()
        if snapshot.binding.source_ids and (
            not project_roots.get(project_id)
            or not authorized
            or str(Path(project_roots[project_id]).expanduser().resolve()) in authorized
        )
    }
    legacy = session.database_binding
    legacy_project = (legacy.project if legacy is not None else None) or "primary"
    if (legacy is not None and legacy.binding.source_ids
            and legacy_project not in bindings
            and (
                not project_roots.get(legacy_project)
                or not authorized
                or str(Path(project_roots[legacy_project]).expanduser().resolve()) in authorized
            )):
        bindings.setdefault(legacy_project, legacy)
    if not bindings or max_queries <= 0:
        yield None
        return
    primary = (
        session.project if session.project in bindings
        else legacy.project if legacy is not None and legacy.project in bindings
        else next(iter(bindings))
    )
    with TemporaryDirectory(prefix="ace-db-") as directory:
        root = Path(directory)
        binding_path = root / "binding.json"
        binding_path.write_text(
            json.dumps({
                "primary_project": primary,
                "projects": {
                    project_id: snapshot.model_dump(mode="json")
                    for project_id, snapshot in bindings.items()
                },
                "query_defaults": {
                    project_id: defaults
                    for project_id, defaults in (
                        getattr(session, "query_defaults", {}) or {}
                    ).items()
                    if project_id in bindings
                },
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        # 审计写入持久目录；进程中断后恢复流程仍能补录已执行的查询。
        audit_dir = settings.data_dir / "runtime" / "db-audit"
        audit_dir.mkdir(parents=True, exist_ok=True)
        audit_path = audit_dir / f"{session.id}-{uuid4().hex}.jsonl"
        audit_path.write_text("", encoding="utf-8")
        used_names_path = root / "used-names.json"
        used_names_path.write_text(
            json.dumps(_used_names(session), ensure_ascii=False), encoding="utf-8",
        )
        python = _python_executable()
        _write_wrappers(
            root, python, settings.data_dir, binding_path, audit_path,
            used_names_path, max_queries,
        )
        existing_path = os.environ.get("PATH", "")
        existing_pythonpath = os.environ.get("PYTHONPATH", "")
        environment = {
            "PATH": str(root) + (os.pathsep + existing_path if existing_path else ""),
            "PYTHONPATH": _package_root() + (
                os.pathsep + existing_pythonpath if existing_pythonpath else ""
            ),
            "ACE_DB_PYTHON": python,
            "ACE_DB_DATA_DIR": str(settings.data_dir),
            "ACE_DB_BINDING": str(binding_path),
            "ACE_DB_AUDIT": str(audit_path),
            "ACE_DB_USED_NAMES": str(used_names_path),
            "ACE_DB_MAX_QUERIES": str(max_queries),
        }
        yield DatabaseToolkit(
            audit_path=audit_path,
            environment=environment,
            allowed_tools=(TOOL_RULE,),
        )
