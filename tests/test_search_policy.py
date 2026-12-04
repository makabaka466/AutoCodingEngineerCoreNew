"""Host boundary tests for native Glob/Grep source discovery."""

from __future__ import annotations

from pathlib import Path

from autocoding_agent.core.search_policy import (
    MAX_SEARCH_CALLS_PER_TURN,
    BoundedSearchGuard,
)


def test_filename_inventory_inside_project_uses_normal_search_budget(tmp_path: Path) -> None:
    guard = BoundedSearchGuard(str(tmp_path))

    assert guard.inspect("Glob", {"pattern": "**/FCModelUpload.cs"}) is None
    assert guard.inspect("Glob", {"pattern": "**/*"}) is None
    assert guard.calls == 2
    outside = {"path": str(tmp_path.parent), "pattern": "**/*"}
    for _ in range(2):
        assert guard.inspect("Glob", outside, tool_use_id="replayed-denial") is not None


def test_recursive_extension_only_glob_is_allowed(tmp_path: Path) -> None:
    guard = BoundedSearchGuard(str(tmp_path))

    assert guard.inspect("Glob", {"pattern": "**/*.cs"}) is None
    assert guard.inspect("Glob", {"pattern": "../**/*.cs"}) is not None


def test_extension_glob_inside_explicit_candidate_subtree_is_allowed(tmp_path: Path) -> None:
    guard = BoundedSearchGuard(str(tmp_path))

    assert guard.inspect("Glob", {"pattern": "**/CKClient/**/*.cs"}) is None


def test_grep_requires_bounded_output_and_file_scope(tmp_path: Path) -> None:
    guard = BoundedSearchGuard(str(tmp_path))

    no_limit = guard.inspect(
        "Grep",
        {"pattern": "FCModelUpload", "path": ".", "glob": "*.cs"},
    )
    no_filter = guard.inspect(
        "Grep",
        {"pattern": "FCModelUpload", "path": ".", "head_limit": 50},
    )
    allowed = guard.inspect(
        "Grep",
        {
            "pattern": "FCModelUpload",
            "path": "CKClient",
            "glob": "*.cs",
            "head_limit": 50,
        },
    )

    assert no_limit is not None and "head_limit" in no_limit.reason
    assert no_filter is None
    assert no_limit.retryable is True
    assert allowed is None


def test_grep_head_limit_allows_a_reasonable_page_and_rejects_unbounded_output(
    tmp_path: Path,
) -> None:
    guard = BoundedSearchGuard(str(tmp_path))

    allowed = guard.inspect(
        "Grep",
        {"pattern": "GetTestModData", "path": ".", "glob": "*.cs", "head_limit": 120},
    )
    too_big = guard.inspect(
        "Grep",
        {"pattern": "GetTestModData", "path": ".", "glob": "*.cs", "head_limit": 251},
    )

    assert allowed is None
    assert too_big is not None and "1..250" in too_big.reason


def test_exact_file_grep_does_not_require_extension_filter(tmp_path: Path) -> None:
    source = tmp_path / "FCModelUpload.cs"
    source.touch()
    guard = BoundedSearchGuard(str(tmp_path))

    assert (
        guard.inspect(
            "Grep",
            {
                "pattern": "Load",
                "path": str(source),
                "head_limit": 20,
            },
        )
        is None
    )


def test_search_path_cannot_escape_authorized_roots(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    guard = BoundedSearchGuard(str(workspace))

    violation = guard.inspect(
        "Grep",
        {
            "pattern": "secret",
            "path": str(tmp_path),
            "glob": "*.txt",
            "head_limit": 10,
        },
    )

    assert violation is not None
    assert "超出项目" in violation.reason
    assert violation.retryable  # 允许回到原工作区重试，越界调用本身始终被拒绝。
    assert guard.inspect("Glob", {"pattern": "*.txt"}) is None


def test_missing_explicit_file_is_not_reported_as_unfiltered_directory(tmp_path: Path) -> None:
    guard = BoundedSearchGuard(str(tmp_path))
    violation = guard.inspect("Grep", {"path": "Client/Missing.csproj", "pattern": "Compile"})
    assert violation.retryable
    assert "指定文件不存在" in violation.reason
    assert "Client/Missing.csproj" in violation.reason
    assert "过滤器" not in violation.reason


def test_known_file_limit_correction_preserves_scope(tmp_path: Path) -> None:
    (tmp_path / "Page.cs").touch()
    guard = BoundedSearchGuard(str(tmp_path))
    arguments = {"path": "Page.cs", "pattern": "Save"}
    violation = guard.inspect("Grep", arguments)
    assert "保留当前精确文件和 pattern" in violation.reason
    assert "50" in violation.reason
    assert arguments == {"path": "Page.cs", "pattern": "Save"}  # 不伪造已执行工具的参数。


def test_combined_search_call_budget_is_enforced(tmp_path: Path) -> None:
    guard = BoundedSearchGuard(str(tmp_path))

    for index in range(MAX_SEARCH_CALLS_PER_TURN):
        assert guard.inspect("Glob", {"pattern": f"**/Page{index}.cs"}) is None

    violation = guard.inspect("Glob", {"pattern": "**/OneMorePage.cs"})

    assert violation is not None
    assert "调用超过" in violation.reason
    assert violation.budget_exhausted
    assert not violation.retryable


def test_directories_share_total_budget_and_exact_file_reads_are_free(tmp_path):
    guard = BoundedSearchGuard(str(tmp_path))
    for directory in ("Business", "DAO"):
        folder = tmp_path / directory
        folder.mkdir()
        (folder / "Binding.cs").touch()
    for i in range(50):
        directory = "Business" if i % 2 else "DAO"
        assert guard.inspect("Read", {"file_path": f"{directory}/Binding.cs"}) is None
        assert guard.inspect("Grep", {
            "path": f"{directory}/Binding.cs", "pattern": "Save", "head_limit": 20,
        }, tool_use_id=f"search-{i}") is None
    assert guard.directory_calls == {"dao": 25, "business": 25}
    assert guard.progress_data()["repeat_count"] == 25
    assert guard.progress_data()["review_due"]
    assert guard.inspect("Glob", {"pattern": "**/Other.cs"}).budget_exhausted


def test_same_tool_event_is_not_double_counted_and_path_aliases_share_directory(tmp_path):
    (tmp_path / "Business").mkdir()
    guard = BoundedSearchGuard(str(tmp_path))
    for path in ("Business", "./Business", str(tmp_path / "Business")):
        assert guard.inspect("Glob", {"path": path, "pattern": "Binding.cs"},
                             tool_use_id=path) is None
    assert guard.inspect("Glob", {"path": "Business", "pattern": "Binding.cs"},
                         tool_use_id="Business") is None
    assert guard.calls == 3
    assert guard.directory_calls == {"business": 3}
    assert guard.last_repeat_count == 3
    assert not guard.progress_data()["review_due"]
    violation = guard.inspect("Glob", {"pattern": "../**/*"}, tool_use_id="Business")
    assert violation is not None
    assert "授权目录" in violation.reason


def test_root_grep_allows_distinctive_clue_across_project(tmp_path):
    guard = BoundedSearchGuard(str(tmp_path))
    assert guard.inspect("Glob", {"pattern": "*.sln"}) is None
    assert guard.inspect("Grep", {
        "pattern": "Order", "path": ".", "glob": "*.cs", "head_limit": 20,
    }) is None
    assert guard.inspect("Grep", {
        "pattern": "Order", "path": ".", "glob": "**/OrderController.cs", "head_limit": 20,
    }) is None
