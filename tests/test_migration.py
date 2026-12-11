"""区域配置迁移：重映射目录、停用失效绑定、拒绝重复 ID，且不导出凭据。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from autocoding_agent import migration
from autocoding_agent.datasource_models import DataSourceDefinition
from autocoding_agent.migration import export_bundle, import_bundle
from autocoding_agent.workspace_config import WorkspaceConfigError, WorkspaceConfigStore


def test_export_import_remaps_paths_disables_missing_and_keeps_backup(tmp_path):
    source = WorkspaceConfigStore(tmp_path / "source")
    roots = {}
    projects = {}
    for name in ("one", "two", "three"):
        (tmp_path / name).mkdir()
        projects[name] = source.save_project(name, tmp_path / name)
        roots[name] = tmp_path / name
    area = source.save_area("车载", [item.id for item in projects.values()])
    bundle = export_bundle(tmp_path / "bundle", source)

    moved = tmp_path / "moved-two"
    roots["two"].rename(moved)
    roots["three"].rename(tmp_path / "gone-three")
    target_data = tmp_path / "target"
    (target_data / "workspace").mkdir(parents=True)
    (target_data / "workspace" / "projects.json").write_text("[]", encoding="utf-8")

    report = import_bundle(
        bundle, target_data, path_map={projects["two"].id: str(moved)},
    )

    imported = {item.id: item for item in WorkspaceConfigStore(target_data).list_projects()}
    assert imported[projects["one"].id].disabled is False
    assert imported[projects["two"].id].path == str(moved.resolve())
    assert imported[projects["two"].id].disabled is False
    assert imported[projects["three"].id].disabled is True
    assert report.remapped_project_ids == (projects["two"].id,)
    assert report.disabled_project_ids == (projects["three"].id,)
    assert report.kept_area_ids == (area.id,)
    assert report.backup_dir is not None
    assert (Path(report.backup_dir) / "projects.json").is_file()
    restored_area = WorkspaceConfigStore(target_data).list_areas()[0]
    assert len(restored_area.bindings) == 3


def test_import_drops_unknown_area_and_datasource_references(tmp_path):
    source = WorkspaceConfigStore(tmp_path / "source")
    (tmp_path / "one").mkdir()
    project = source.save_project("one", tmp_path / "one")
    source.save_area("车载", [project.id])
    bundle = export_bundle(tmp_path / "bundle", source)
    areas = json.loads((bundle / "areas.json").read_text(encoding="utf-8"))
    areas[0]["bindings"].append({
        "project_id": "ace-missing", "alias": None, "role": None,
        "priority": 0, "default_business_source": None, "default_menu_source": None,
    })
    (bundle / "areas.json").write_text(json.dumps(areas, ensure_ascii=False), encoding="utf-8")
    (bundle / "datasources.json").write_text(json.dumps({
        "sources": {
            "ds-one": DataSourceDefinition(
                datasource_id="ds-one", name="库", environment="test",
            ).model_dump(mode="json"),
        },
        "projects": {
            project.id: {"source_ids": ["ds-one"]},
            "ace-missing": {"source_ids": ["ds-missing"]},
        },
    }, ensure_ascii=False), encoding="utf-8")

    report = import_bundle(bundle, tmp_path / "target")

    assert any(item.endswith(":ace-missing") for item in report.dropped_bindings)
    imported = WorkspaceConfigStore(tmp_path / "target").list_areas()[0]
    assert all(item.project_id != "ace-missing" for item in imported.bindings)
    datasources = json.loads(
        (tmp_path / "target" / "database" / "datasources.json").read_text(encoding="utf-8")
    )
    assert datasources["connection_fingerprints"] == {}
    assert "ace-missing" not in datasources["projects"]


def test_cli_exports_and_imports_with_path_mapping(tmp_path, capsys):
    source_data = tmp_path / "source"
    store = WorkspaceConfigStore(source_data)
    (tmp_path / "one").mkdir()
    project = store.save_project("one", tmp_path / "one")
    bundle = tmp_path / "bundle"

    assert migration.main([
        "export", "--data-dir", str(source_data), "--destination", str(bundle),
    ]) == 0
    assert capsys.readouterr().out.strip() == str(bundle.resolve())

    (tmp_path / "one").rename(tmp_path / "moved")
    assert migration.main([
        "import", "--bundle", str(bundle), "--data-dir", str(tmp_path / "target"),
        "--map", f"{project.id}={tmp_path / 'moved'}",
    ]) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["remapped_project_ids"] == [project.id]


def test_duplicate_project_ids_are_rejected(tmp_path):
    source = WorkspaceConfigStore(tmp_path / "source")
    (tmp_path / "one").mkdir()
    source.save_project("one", tmp_path / "one")
    bundle = export_bundle(tmp_path / "bundle", source)
    projects = json.loads((bundle / "projects.json").read_text(encoding="utf-8"))
    (bundle / "projects.json").write_text(
        json.dumps([projects[0], projects[0]], ensure_ascii=False), encoding="utf-8",
    )

    with pytest.raises(WorkspaceConfigError, match="重复"):
        import_bundle(bundle, tmp_path / "target")


def test_import_failure_restores_previous_configuration(tmp_path, monkeypatch):
    source = WorkspaceConfigStore(tmp_path / "source")
    (tmp_path / "one").mkdir()
    project = source.save_project("one", tmp_path / "one")
    source.save_area("车载", [project.id])
    bundle = export_bundle(tmp_path / "bundle", source)
    target = tmp_path / "target"
    WorkspaceConfigStore(target).save_project("keep", tmp_path / "one")
    before = (target / "workspace" / "projects.json").read_text(encoding="utf-8")

    calls = {"count": 0}
    real = migration._atomic_json

    def fail_second(path, payload):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("disk full")
        return real(path, payload)

    monkeypatch.setattr(migration, "_atomic_json", fail_second)
    with pytest.raises(OSError, match="disk full"):
        import_bundle(bundle, target)

    after = (target / "workspace" / "projects.json").read_text(encoding="utf-8")
    assert json.loads(after) == json.loads(before)


def test_rollback_switches_back_to_the_backup(tmp_path):
    source = WorkspaceConfigStore(tmp_path / "source")
    (tmp_path / "one").mkdir()
    project = source.save_project("one", tmp_path / "one")
    bundle = export_bundle(tmp_path / "bundle", source)
    target = tmp_path / "target"
    kept = WorkspaceConfigStore(target).save_project("keep", tmp_path / "one")
    report = import_bundle(bundle, target)

    imported = {item.id for item in WorkspaceConfigStore(target).list_projects()}
    assert imported == {project.id}
    assert report.backup_dir is not None
    restored = migration.rollback_import(target, report.backup_dir)

    assert "projects.json" in restored
    assert [item.id for item in WorkspaceConfigStore(target).list_projects()] == [kept.id]


def test_import_without_datasources_keeps_local_bindings_and_warns(tmp_path):
    source = WorkspaceConfigStore(tmp_path / "source")
    (tmp_path / "one").mkdir()
    project = source.save_project("one", tmp_path / "one")
    source.save_area("车载", [project.id])
    bundle = export_bundle(tmp_path / "bundle", source)
    # 源端没有保存数据源，导出包自然不含 datasources.json。

    target = tmp_path / "target"
    (target / "one").mkdir(parents=True)
    WorkspaceConfigStore(target).save_project("one", target / "one")
    datasource_path = target / "database" / "datasources.json"
    datasource_path.parent.mkdir(parents=True, exist_ok=True)
    datasource_path.write_text(json.dumps({
        "sources": {"ds-old": DataSourceDefinition(
            datasource_id="ds-old", name="旧库", environment="test",
        ).model_dump(mode="json")},
        "projects": {project.id: {"source_ids": ["ds-old"]}},
        "connection_fingerprints": {},
    }, ensure_ascii=False), encoding="utf-8")

    report = import_bundle(bundle, target)

    assert any("数据源" in w for w in report.warnings)
    datasources = json.loads(datasource_path.read_text(encoding="utf-8"))
    assert "ds-old" in datasources["sources"]
    assert datasources["projects"][project.id] == {"source_ids": ["ds-old"]}


def test_rollback_empty_backup_dir_fails_without_touching_config(tmp_path):
    target = tmp_path / "target"
    (target / "one").mkdir(parents=True)
    WorkspaceConfigStore(target).save_project("one", target / "one")
    before = (target / "workspace" / "projects.json").read_text(encoding="utf-8")
    empty = tmp_path / "empty-backup"
    empty.mkdir()

    with pytest.raises(WorkspaceConfigError, match="备份"):
        migration.rollback_import(target, empty)

    after = (target / "workspace" / "projects.json").read_text(encoding="utf-8")
    assert json.loads(after) == json.loads(before)


def test_rollback_corrupt_backup_fails_without_touching_config(tmp_path):
    target = tmp_path / "target"
    (target / "one").mkdir(parents=True)
    WorkspaceConfigStore(target).save_project("one", target / "one")
    before = (target / "workspace" / "projects.json").read_text(encoding="utf-8")
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "projects.json").write_text("{ not valid json", encoding="utf-8")

    with pytest.raises(WorkspaceConfigError, match="损坏"):
        migration.rollback_import(target, backup)

    after = (target / "workspace" / "projects.json").read_text(encoding="utf-8")
    assert json.loads(after) == json.loads(before)


def test_import_rejects_two_projects_mapped_to_same_path(tmp_path):
    source = WorkspaceConfigStore(tmp_path / "source")
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    p1 = source.save_project("one", tmp_path / "one")
    p2 = source.save_project("two", tmp_path / "two")
    bundle = export_bundle(tmp_path / "bundle", source)

    with pytest.raises(WorkspaceConfigError, match="同一路径"):
        import_bundle(
            bundle, tmp_path / "target",
            path_map={p1.id: str(tmp_path / "one"), p2.id: str(tmp_path / "one")},
        )
