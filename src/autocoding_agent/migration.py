"""区域与项目配置的迁移包：只搬配置，不搬凭据和模型 Token。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from autocoding_agent.model.database.datasource import (
    DataSourceCatalog,
    ProjectDataSources,
)
from autocoding_agent.workspace_config import (
    WorkspaceArea,
    WorkspaceConfigError,
    WorkspaceConfigStore,
    WorkspaceProject,
)

BUNDLE_VERSION = 1
_EXCLUDED = ("tokens", "secrets", "connection_passwords", "connection_fingerprints")


@dataclass(frozen=True)
class MigrationReport:
    imported_project_ids: tuple[str, ...] = ()
    remapped_project_ids: tuple[str, ...] = ()
    disabled_project_ids: tuple[str, ...] = ()
    kept_area_ids: tuple[str, ...] = ()
    dropped_bindings: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    backup_dir: str | None = None


def _atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def export_bundle(destination: str | Path, workspace_store: WorkspaceConfigStore) -> Path:
    """导出项目、区域和数据源引用；连接密码、Token 与连接指纹不进入迁移包。"""
    target = Path(destination).expanduser().resolve()
    if target.exists() and any(target.iterdir()):
        raise WorkspaceConfigError("迁移目标目录必须为空。")
    target.mkdir(parents=True, exist_ok=True)
    projects = workspace_store.list_projects()
    areas = workspace_store.list_areas()
    _atomic_json(target / "projects.json", [item.model_dump(mode="json") for item in projects])
    _atomic_json(target / "areas.json", [item.model_dump(mode="json") for item in areas])
    datasource_path = workspace_store.path.parent.parent / "database" / "datasources.json"
    if datasource_path.is_file():
        catalog = DataSourceCatalog.model_validate_json(
            datasource_path.read_text(encoding="utf-8"),
        )
        _atomic_json(target / "datasources.json", {
            "sources": {
                key: value.model_dump(mode="json") for key, value in catalog.sources.items()
            },
            "projects": {
                key: value.model_dump(mode="json") for key, value in catalog.projects.items()
            },
        })
    _atomic_json(target / "manifest.json", {
        "version": BUNDLE_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "project_ids": [item.id for item in projects],
        "area_ids": [item.id for item in areas],
        "datasources": "references-only",
        "excluded": list(_EXCLUDED),
        "knowledge": "repository-owned; not packaged",
    })
    return target


def import_bundle(
    source: str | Path,
    data_dir: str | Path,
    *,
    path_map: dict[str, str] | None = None,
    backup: bool = True,
) -> MigrationReport:
    """导入迁移包；无法确认的路径停用并保留区域，凭据需要重新保存。"""
    bundle = Path(source).expanduser().resolve()
    manifest = _read_json(bundle / "manifest.json")
    if manifest.get("version") != BUNDLE_VERSION:
        raise WorkspaceConfigError("迁移包版本不受支持。")
    projects = [
        WorkspaceProject.model_validate(item)
        for item in _read_json(bundle / "projects.json")
    ]
    areas = [
        WorkspaceArea.model_validate(item)
        for item in _read_json(bundle / "areas.json")
    ]
    if len({item.id for item in projects}) != len(projects):
        raise WorkspaceConfigError("迁移包包含重复项目 ID。")
    if len({item.id for item in areas}) != len(areas):
        raise WorkspaceConfigError("迁移包包含重复区域 ID。")

    store = WorkspaceConfigStore(data_dir)
    backup_dir = _backup_existing(store) if backup else None
    path_map = path_map or {}
    remapped: list[str] = []
    disabled: list[str] = []
    resolved_paths: dict[str, str] = {}
    for project in projects:
        mapped = path_map.get(project.id) or path_map.get(project.path)
        candidate = Path(mapped or project.path).expanduser()
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            resolved = None
        if resolved is not None and resolved.is_dir():
            key = str(resolved)
            previous = resolved_paths.get(key)
            if previous is not None and previous != project.id:
                raise WorkspaceConfigError(
                    f"项目 {previous} 与 {project.id} 映射到同一路径：{key}"
                )
            resolved_paths[key] = project.id
            project.path = key
            project.disabled = False
            if mapped:
                remapped.append(project.id)
        else:
            project.disabled = True
            disabled.append(project.id)

    known = {item.id for item in projects}
    dropped: list[str] = []
    for area in areas:
        kept = [binding for binding in area.bindings if binding.project_id in known]
        dropped.extend(
            f"{area.id}:{binding.project_id}"
            for binding in area.bindings if binding.project_id not in known
        )
        area.bindings = kept

    warnings = [
        "连接密码、Token 与连接指纹不会迁移；请重新保存各数据源连接。",
        "仓库内的知识文档随代码仓库迁移，迁移包不复制正文。",
    ]
    warnings.extend(f"项目 {project_id} 的目录不可用，已停用。" for project_id in disabled)

    catalog: DataSourceCatalog | None = None
    datasource_path = bundle / "datasources.json"
    if datasource_path.is_file():
        payload = _read_json(datasource_path)
        raw_projects = payload.get("projects") or {}
        catalog = DataSourceCatalog.model_validate({
            "sources": payload.get("sources") or {},
            "projects": {},
            "connection_fingerprints": {},
        })
        valid_projects: dict[str, ProjectDataSources] = {}
        for key, value in raw_projects.items():
            if key not in known:
                dropped.append(f"datasource-project:{key}")
                continue
            try:
                binding = ProjectDataSources.model_validate(value)
            except (TypeError, ValueError):
                warnings.append(f"项目 {key} 的数据源绑定无效，已跳过。")
                continue
            filtered = [item for item in binding.source_ids if item in catalog.sources]
            if len(filtered) != len(binding.source_ids):
                warnings.append(f"项目 {key} 引用了不存在的数据源，已移除该引用。")
            if not filtered:
                dropped.append(f"datasource-project:{key}")
                continue
            valid_projects[key] = ProjectDataSources(
                source_ids=filtered,
                menu_default=(
                    binding.menu_default if binding.menu_default in filtered else None
                ),
                business_default=(
                    binding.business_default if binding.business_default in filtered else None
                ),
            )
        catalog.projects = valid_projects
    else:
        # 迁移包未携带数据源配置：保留当前设备绑定，避免新项目意外继承或丢失旧库。
        warnings.append("迁移包未包含数据源配置，已保留当前设备上的数据源绑定。")

    targets = [
        (store.path.with_name("projects.json"),
         [item.model_dump(mode="json") for item in projects]),
        (store.path.with_name("areas.json"),
         [item.model_dump(mode="json") for item in areas]),
    ]
    if catalog is not None:
        targets.append((
            Path(data_dir).expanduser().resolve() / "database" / "datasources.json",
            catalog.model_dump(mode="json"),
        ))
    try:
        for path, payload in targets:
            _atomic_json(path, payload)
    except Exception:
        # 三份配置必须一起生效；中断时恢复导入前的版本，避免版本错配。
        _restore_targets(targets, backup_dir)
        raise
    warnings.extend(_connection_warnings(projects, data_dir))

    return MigrationReport(
        imported_project_ids=tuple(item.id for item in projects),
        remapped_project_ids=tuple(remapped),
        disabled_project_ids=tuple(disabled),
        kept_area_ids=tuple(item.id for item in areas),
        dropped_bindings=tuple(dict.fromkeys(dropped)),
        warnings=tuple(dict.fromkeys(warnings)),
        backup_dir=str(backup_dir) if backup_dir else None,
    )


def _connection_warnings(projects: list[WorkspaceProject], data_dir: str | Path) -> list[str]:
    """导入后做一次轻量可用性检查；连接文件缺失时提示重新保存，不阻断导入。"""
    database_dir = Path(data_dir).expanduser().resolve() / "database"
    if not (database_dir / "datasources.json").is_file():
        return []
    try:
        from autocoding_agent.config import Settings
        from autocoding_agent.services.database.datasource import DataSourceService

        service = DataSourceService(Settings(_env_file=None, data_dir=database_dir.parent))
    except Exception:
        return []
    warnings = []
    for project in projects:
        if project.disabled:
            continue
        try:
            service.snapshot(project.id)
        except Exception:
            warnings.append(
                f"项目 {project.id} 的数据源连接不可用，请在新设备重新保存连接。"
            )
    return warnings


def _restore_targets(targets: list[tuple[Path, Any]], backup_dir: Path | None) -> None:
    for path, _ in targets:
        source = Path(backup_dir) / path.name if backup_dir else None
        if source is not None and source.is_file():
            temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                temporary.write_bytes(source.read_bytes())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        else:
            path.unlink(missing_ok=True)


def rollback_import(data_dir: str | Path, backup_dir: str | Path) -> tuple[str, ...]:
    """一键切回上一次导入前的配置；只恢复备份中存在的文件。"""
    directory = Path(backup_dir).expanduser().resolve()
    if not directory.is_dir():
        raise WorkspaceConfigError("回退目录不存在。")
    store = WorkspaceConfigStore(data_dir)
    pairs = [
        (directory / "projects.json", store.path.with_name("projects.json")),
        (directory / "areas.json", store.path.with_name("areas.json")),
        (
            directory / "datasources.json",
            Path(data_dir).expanduser().resolve() / "database" / "datasources.json",
        ),
    ]
    prepared: list[tuple[Path, Any]] = []
    for source, target in pairs:
        if source.is_file():
            try:
                payload = json.loads(source.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise WorkspaceConfigError(f"备份文件损坏：{source.name}") from exc
            prepared.append((target, payload))
    if not prepared:
        raise WorkspaceConfigError("备份中没有可恢复的配置。")
    # 全部校验通过后再动手：先移除导入新增的配置，再写入备份版本，避免删掉现有配置后才发现备份损坏。
    for source, target in pairs:
        if not source.is_file():
            target.unlink(missing_ok=True)
    for target, payload in prepared:
        _atomic_json(target, payload)
    return tuple(target.name for target, _ in prepared)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkspaceConfigError(f"迁移包内容无效：{path.name}") from exc


def main(argv: list[str] | None = None) -> int:
    """命令行迁移入口：export 生成配置包，import 导入并自动备份。"""
    parser = argparse.ArgumentParser(description="ACE 区域与项目配置迁移")
    sub = parser.add_subparsers(dest="command", required=True)
    export = sub.add_parser("export")
    export.add_argument("--data-dir", required=True)
    export.add_argument("--destination", required=True)
    import_ = sub.add_parser("import")
    import_.add_argument("--bundle", required=True)
    import_.add_argument("--data-dir", required=True)
    import_.add_argument(
        "--map", action="append", default=[],
        help="旧路径或项目 ID=新路径；可重复。",
    )
    rollback = sub.add_parser("rollback")
    rollback.add_argument("--data-dir", required=True)
    rollback.add_argument("--backup", required=True)
    args = parser.parse_args(argv)
    if args.command == "rollback":
        restored = rollback_import(args.data_dir, args.backup)
        sys.stdout.write(json.dumps(list(restored), ensure_ascii=False) + "\n")
        return 0
    if args.command == "export":
        destination = export_bundle(
            args.destination, WorkspaceConfigStore(args.data_dir),
        )
        sys.stdout.write(str(destination) + "\n")
        return 0
    path_map = {}
    for item in args.map:
        key, separator, value = item.partition("=")
        if not separator or not key.strip() or not value.strip():
            parser.error("--map 必须使用 旧路径或项目ID=新路径")
        path_map[key.strip()] = value.strip()
    report = import_bundle(args.bundle, args.data_dir, path_map=path_map)
    sys.stdout.write(json.dumps(report.__dict__, ensure_ascii=False) + "\n")
    return 0


def _backup_existing(store: WorkspaceConfigStore) -> Path | None:
    targets = [
        store.path.with_name("projects.json"),
        store.path.with_name("areas.json"),
        store.path.parent.parent / "database" / "datasources.json",
    ]
    existing = [path for path in targets if path.is_file()]
    if not existing:
        return None
    directory = (
        store.path.parent.parent / "migration"
        / f"backup-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')}"
    )
    directory.mkdir(parents=True, exist_ok=True)
    for path in existing:
        (directory / path.name).write_bytes(path.read_bytes())
    return directory


if __name__ == "__main__":
    raise SystemExit(main())
