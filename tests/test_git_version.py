"""Real local Git repositories exercise the update and publish boundaries."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from autocoding_agent.git_version import GitTarget, GitVersionError, GitVersionService


def test_application_git_uses_each_project_target(repositories, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from autocoding_agent.application import AgentApplication
    from autocoding_agent.incident.application import IncidentApplication
    from autocoding_agent.workspace_config import WorkspaceConfigStore

    first, second, remote = repositories
    state = tmp_path / "state"
    store = WorkspaceConfigStore(state)
    store.save_project("first", first, str(remote), "main")
    store.save_project("second", second, "origin", "main")
    calls = []
    monkeypatch.setattr(GitVersionService, "sync", lambda self: calls.append(self) or "head")
    engine = SimpleNamespace(start=lambda *args, **kwargs: args, _stop_requested=lambda task: False)
    development = AgentApplication(engine, data_dir=state)
    incident = IncidentApplication(engine, data_dir=state)
    development.start(second, "inspect")
    incident.start(first, "diagnose")
    assert len(calls) == 2
    assert calls[0].target.workspace == second
    assert calls[0].target.remote == "origin"
    assert calls[1].target.workspace == first
    assert calls[1].target.remote == str(remote)
    # 两个项目均能找到配置，不能退回第一个项目的远端配置。
    assert development.git(second) is not None
    assert development.git(first) is not None


def git(where: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=where, capture_output=True, text=True,
        encoding="utf-8", check=True,
    )
    return result.stdout.strip()


@pytest.fixture
def repositories(tmp_path: Path) -> tuple[Path, Path, Path]:
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare")
    first = tmp_path / "first"
    first.mkdir()
    git(first, "init", "-b", "main")
    git(first, "config", "user.name", "Test User")
    git(first, "config", "user.email", "test@example.invalid")
    (first / "file.txt").write_text("one", encoding="utf-8")
    git(first, "add", "--all")
    git(first, "commit", "-m", "initial")
    git(first, "remote", "add", "origin", str(remote))
    git(first, "push", "origin", "HEAD:refs/heads/main")
    second = tmp_path / "second"
    git(tmp_path, "clone", "-b", "main", str(remote), str(second))
    git(second, "config", "user.name", "Test User")
    git(second, "config", "user.email", "test@example.invalid")
    return first, second, remote


def test_sync_fast_forwards_and_refuses_dirty_checkout(repositories):
    first, second, remote = repositories
    service = GitVersionService(GitTarget(second, str(remote), "main"))
    (first / "file.txt").write_text("two", encoding="utf-8")
    git(first, "add", "--all")
    git(first, "commit", "-m", "remote change")
    git(first, "push", "origin", "HEAD:refs/heads/main")
    assert service.sync() == git(first, "rev-parse", "HEAD")
    assert (second / "file.txt").read_text(encoding="utf-8") == "two"
    (second / "local.txt").write_text("untracked", encoding="utf-8")
    with pytest.raises(GitVersionError, match="未提交"):
        service.sync()


def test_publish_requires_reviewed_snapshot_and_current_remote(repositories):
    first, second, remote = repositories
    service = GitVersionService(GitTarget(second, str(remote), "main"))
    (second / "new.txt").write_text("new", encoding="utf-8")
    preview = service.preview()
    assert preview["files"] == ["new.txt"]
    (second / "new.txt").write_text("newer", encoding="utf-8")
    with pytest.raises(GitVersionError, match="文件已变化"):
        service.publish("add file", preview["fingerprint"])
    preview = service.preview()
    with pytest.raises(GitVersionError, match="已变化"):
        service.publish("add file", "0" * 64)
    (first / "remote.txt").write_text("remote", encoding="utf-8")
    git(first, "add", "--all")
    git(first, "commit", "-m", "other work")
    git(first, "push", "origin", "HEAD:refs/heads/main")
    with pytest.raises(GitVersionError, match="远端代码已变化"):
        service.publish("add file", preview["fingerprint"])
    assert git(second, "status", "--porcelain").startswith("?? new.txt")


def test_publish_pushes_one_reviewed_commit(repositories):
    _, second, remote = repositories
    service = GitVersionService(GitTarget(second, str(remote), "main"))
    (second / "new.txt").write_text("new", encoding="utf-8")
    preview = service.preview()
    result = service.publish("add new file", preview["fingerprint"])
    assert result["commit"] == git(second, "rev-parse", "HEAD")
    assert result["commit"] == git(remote, "rev-parse", "refs/heads/main")
    assert git(second, "status", "--porcelain") == ""


def test_reviewed_local_commit_can_retry_push(repositories):
    _, second, remote = repositories
    service = GitVersionService(GitTarget(second, str(remote), "main"))
    (second / "new.txt").write_text("new", encoding="utf-8")
    git(second, "add", "--all")
    git(second, "commit", "-m", "add new file")
    pending = service.preview()
    assert pending["pending_push"] is True
    assert pending["files"] == ["new.txt"]
    with pytest.raises(GitVersionError, match="待推送提交已变化"):
        service.publish("different summary", pending["fingerprint"])
    result = service.publish("add new file", pending["fingerprint"])
    assert result["commit"] == git(remote, "rev-parse", "refs/heads/main")


def test_publish_can_be_limited_to_approved_task_files(repositories):
    _, second, remote = repositories
    service = GitVersionService(GitTarget(second, str(remote), "main"))
    (second / "new.txt").write_text("new", encoding="utf-8")
    (second / "other.txt").write_text("other", encoding="utf-8")
    preview = service.preview()
    assert set(preview["files"]) == {"new.txt", "other.txt"}

    with pytest.raises(GitVersionError, match="未审阅"):
        service.publish("add file", preview["fingerprint"], files=["missing.txt"])

    result = service.publish("add file", preview["fingerprint"], files=["new.txt"])
    assert result["commit"] == git(second, "rev-parse", "HEAD")
    committed = git(second, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert committed == ["new.txt"]
    assert git(second, "status", "--porcelain").strip() == "?? other.txt"
