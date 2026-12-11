"""区域与项目的多对多绑定；删除区域不影响项目本身。"""

from pathlib import Path

import pytest

from autocoding_agent.workspace_config import (
    AreaProjectBinding,
    WorkspaceConfigError,
    WorkspaceConfigStore,
)


def make_store(tmp_path):
    store = WorkspaceConfigStore(tmp_path / "data")
    interface = tmp_path / "interface"
    mes = tmp_path / "mes"
    interface.mkdir()
    mes.mkdir()
    first = store.save_project("接口项目", interface)
    second = store.save_project("MES 客户端", mes)
    return store, first, second


def test_one_project_can_belong_to_multiple_areas(tmp_path):
    store, first, second = make_store(tmp_path)

    vehicle = store.save_area("车载", [first.id, second.id])
    biology = store.save_area("生物", [second.id])

    assert store.areas_for_project(second.id) == [vehicle, biology]
    assert store.areas_for_project(first.id) == [vehicle]
    assert vehicle.project_ids == [first.id, second.id]
    assert biology.project_ids == [second.id]


def test_updating_an_area_preserves_binding_metadata(tmp_path):
    store, first, second = make_store(tmp_path)
    area = store.save_area("车载", [first.id, second.id])
    area.bindings[0].alias = "写入方"
    area.bindings[0].priority = 5
    store._save_areas([area])

    updated = store.save_area(
        "车载（新）", [first.id], "只保留接口项目", area_id=area.id,
    )

    assert updated.id == area.id
    assert updated.description == "只保留接口项目"
    assert updated.bindings[0].alias == "写入方"
    assert updated.bindings[0].priority == 5
    assert updated.project_ids == [first.id]


def test_deleting_an_area_keeps_projects_and_other_bindings(tmp_path):
    store, first, second = make_store(tmp_path)
    vehicle = store.save_area("车载", [first.id, second.id])
    biology = store.save_area("生物", [second.id])

    store.delete_area(biology.id)

    assert [area.id for area in store.list_areas()] == [vehicle.id]
    assert {project.id for project in store.list_projects()} == {first.id, second.id}


def test_duplicate_projects_are_deduplicated_and_unknown_ones_rejected(tmp_path):
    store, first, second = make_store(tmp_path)

    area = store.save_area("车载", [first.id, second.id, first.id])

    assert area.project_ids == [first.id, second.id]
    with pytest.raises(WorkspaceConfigError, match="不存在的项目"):
        store.save_area("生物", [first.id, "ace-missing"])


def test_area_name_and_membership_are_validated(tmp_path):
    store, first, second = make_store(tmp_path)
    store.save_area("车载", [first.id])

    with pytest.raises(WorkspaceConfigError, match="名称已存在"):
        store.save_area("车载", [second.id])
    with pytest.raises(WorkspaceConfigError, match="至少绑定一个项目"):
        store.save_area("生物", [])
    with pytest.raises(WorkspaceConfigError, match="不存在"):
        store.delete_area("ace-area-missing")


def test_area_projects_follow_binding_priority(tmp_path):
    store, first, second = make_store(tmp_path)
    area = store.save_area("车载", [first.id, second.id])
    area.bindings[0].priority = 1
    area.bindings[1].priority = 9
    store._save_areas([area])

    assert [project.id for project in store.area_projects(area.id)] == [second.id, first.id]


def test_area_roots_are_deduplicated_project_paths(tmp_path):
    store, first, second = make_store(tmp_path)
    area = store.save_area("车载", [first.id, second.id])
    area.bindings[0].priority = 1
    area.bindings[1].priority = 9
    store._save_areas([area])

    roots = store.area_roots(area.id)

    assert roots == [Path(second.path).resolve(), Path(first.path).resolve()]


def test_area_selection_keeps_empty_preference_as_auto(tmp_path):
    store, first, second = make_store(tmp_path)
    area = store.save_area("车载", [first.id, second.id])
    area.bindings[0].priority = 1
    area.bindings[1].priority = 9
    store._save_areas([area])

    projects, preferred = store.resolve_area_selection(area.id)

    assert [project.id for project in projects] == [second.id, first.id]
    assert preferred == []


def test_area_selection_rejects_projects_outside_the_area(tmp_path):
    store, first, second = make_store(tmp_path)
    area = store.save_area("车载", [first.id])

    projects, preferred = store.resolve_area_selection(area.id, [first.id])
    assert [project.id for project in projects] == [first.id]
    assert preferred == [first.id]

    with pytest.raises(WorkspaceConfigError, match="不属于该区域"):
        store.resolve_area_selection(area.id, [second.id])


def test_area_binding_metadata_is_saved_and_updated(tmp_path):
    store, first, second = make_store(tmp_path)
    area = store.save_area(
        "车载", [first.id, second.id],
        bindings=[AreaProjectBinding(
            project_id=first.id, alias="写入方", role="接口", priority=5,
            default_business_source="ds-biz", default_menu_source="ds-menu",
        )],
    )

    binding = next(item for item in area.bindings if item.project_id == first.id)
    assert binding.alias == "写入方"
    assert binding.role == "接口"
    assert binding.priority == 5
    assert binding.default_business_source == "ds-biz"
    assert binding.default_menu_source == "ds-menu"

    updated = store.save_area(
        "车载（新）", [first.id],
        bindings=[AreaProjectBinding(project_id=first.id, alias="新别名", priority=9)],
        area_id=area.id,
    )
    assert updated.id == area.id
    assert updated.bindings[0].alias == "新别名"
    assert updated.bindings[0].priority == 9
    assert updated.bindings[0].role is None


def test_available_area_projects_require_existing_directories(tmp_path):
    store, first, second = make_store(tmp_path)
    area = store.save_area("车载", [first.id, second.id])
    Path(second.path).rename(tmp_path / "mes-moved")

    available = store.available_area_projects(area.id)

    assert [project.id for project in available] == [first.id]


def test_resolve_area_start_parses_area_without_explicit_roots(tmp_path):
    from autocoding_agent.workspace_config import resolve_area_start

    store, first, second = make_store(tmp_path)
    area = store.save_area("车载", [first.id, second.id])

    root, roots, preferred, candidates, root_map = resolve_area_start(
        first.path, area.id, [first.id], None, None, None, tmp_path / "data",
    )

    assert root == str(Path(first.path).resolve())
    assert set(roots) == {str(Path(first.path).resolve()), str(Path(second.path).resolve())}
    assert preferred == [first.id]
    assert root_map[first.id] == str(Path(first.path).resolve())
    assert root_map[second.id] == str(Path(second.path).resolve())
    assert candidates[0] == first.id
