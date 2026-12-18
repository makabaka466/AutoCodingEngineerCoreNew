from autocoding_agent.core.command_policy import BashCommandGuard


def test_read_only_git_and_ace_db_are_allowed() -> None:
    guard = BashCommandGuard([
        "Read", "Bash(git log:*)", "Bash(git status:*)", "Bash(ace-db:*)",
    ])

    assert guard.inspect("Bash", {"command": "git log --oneline -5"}) is None
    assert guard.inspect("Bash", {"command": "git status --short"}) is None
    assert guard.inspect("Bash", {"command": "ace-db sources"}) is None
    assert guard.inspect("Bash", {"command": "ace-db query --name q --sql 'SELECT 1'"}) is None
    assert guard.inspect(
        "Bash",
        {"command": 'ace-db query --name q --sql "SELECT * FROM t WHERE d >= :d AND s != :s"'},
    ) is None
    assert guard.inspect(
        "Bash",
        {"command": 'git log --grep="fix|incident" --oneline'},
    ) is None


def test_other_commands_and_shell_composition_are_blocked() -> None:
    guard = BashCommandGuard(["Bash(git log:*)", "Bash(ace-db:*)"])

    for command in (
        "python -m pytest",
        "git push",
        "git log; rm -rf .",
        "git log && echo done",
        "ace-db sources | head",
        "ace-db sources > out.txt",
        "echo $(whoami)",
        "ace-db query --name q --sql $SECRET",
        'ace-db query --name q --sql "$SECRET"',
    ):
        violation = guard.inspect("Bash", {"command": command})
        assert violation is not None, command
        assert violation.retryable


def test_git_global_options_keep_read_only_commands_allowed() -> None:
    """`git -C <dir> status` 仍是只读命令，不能因为全局选项被误拦。"""

    guard = BashCommandGuard(["Bash(git status:*)", "Bash(git log:*)"])

    assert guard.inspect("Bash", {"command": 'git -C "D:/repo" status --short'}) is None
    assert guard.inspect("Bash", {"command": "git --no-pager log -3"}) is None
    assert guard.inspect("Bash", {"command": "git -c core.quotepath=false log -1"}) is None
    # 子命令必须仍在白名单内。
    assert guard.inspect("Bash", {"command": "git -C D:/repo push"}) is not None
    assert guard.inspect("Bash", {"command": "git -C D:/repo status && rm -rf ."}) is not None


def test_git_chdir_outside_workspace_is_blocked(tmp_path) -> None:
    inside = tmp_path / "repo"
    inside.mkdir()
    outside = tmp_path / "other"
    outside.mkdir()
    guard = BashCommandGuard(
        ["Bash(git status:*)"], workspace_roots=[str(inside)],
    )

    assert guard.inspect("Bash", {"command": f'git -C "{inside}" status'}) is None
    violation = guard.inspect("Bash", {"command": f'git -C "{outside}" status'})
    assert violation is not None
    assert "授权范围" in violation.reason


def test_git_chdir_relative_subdirectory_resolves_from_workspace_root(tmp_path) -> None:
    inside = tmp_path / "repo"
    (inside / "qtmes").mkdir(parents=True)
    outside = tmp_path / "other"
    outside.mkdir()
    guard = BashCommandGuard(
        ["Bash(git log:*)", "Bash(git status:*)"], workspace_roots=[str(inside)],
    )

    assert guard.inspect("Bash", {"command": "git -C qtmes log -5 --oneline"}) is None
    assert guard.inspect("Bash", {"command": 'git -C "qtmes" status'}) is None
    violation = guard.inspect("Bash", {"command": "git -C ../other log -1"})
    assert violation is not None
    assert "授权范围" in violation.reason


def test_read_only_file_commands_stay_inside_the_workspace(tmp_path) -> None:
    inside = tmp_path / "repo"
    inside.mkdir()
    (inside / "a.cs").write_text("x\n" * 3, encoding="utf-8")
    guard = BashCommandGuard(
        ["Bash(wc:*)", "Bash(head:*)", "Bash(tail:*)"],
        workspace_roots=[str(inside)],
    )

    assert guard.inspect("Bash", {"command": "wc -l a.cs"}) is None
    assert guard.inspect("Bash", {"command": "wc -l a.cs b.cs"}) is None
    assert guard.inspect("Bash", {"command": "head -n 20 a.cs"}) is None
    assert guard.inspect("Bash", {"command": "tail -n 5 a.cs"}) is None

    for command in (
        "wc -l C:/Windows/win.ini",
        "wc -l ../escape.cs",
        "wc -x a.cs",
        "wc",
        "head -n 10 C:/Windows/win.ini",
    ):
        assert guard.inspect("Bash", {"command": command}) is not None, command


def test_read_only_file_commands_need_an_authorized_root() -> None:
    """没有工作区根时无法证明读取已授权，按拒绝处理。"""

    guard = BashCommandGuard(["Bash(wc:*)"])

    assert guard.inspect("Bash", {"command": "wc -l a.cs"}) is not None


def test_cd_into_the_workspace_then_one_allowed_command(tmp_path) -> None:
    inside = tmp_path / "repo"
    inside.mkdir()
    outside = tmp_path / "other"
    outside.mkdir()
    guard = BashCommandGuard(
        ["Bash(wc:*)", "Bash(git status:*)"], workspace_roots=[str(inside)],
    )

    assert guard.inspect(
        "Bash", {"command": f'cd "{inside}" && wc -l a.cs b.cs'},
    ) is None
    assert guard.inspect("Bash", {"command": f'cd "{inside}" && git status'}) is None

    for command in (
        f'cd "{outside}" && wc -l a.cs',
        f'cd "{inside}" && rm -rf .',
        f'cd "{inside}" && wc -l a.cs && rm x',
        f'cd "{inside}" && wc -l C:/Windows/win.ini',
    ):
        assert guard.inspect("Bash", {"command": command}) is not None, command


def test_non_bash_tools_are_ignored() -> None:
    guard = BashCommandGuard(["Bash(git log:*)"])

    assert guard.inspect("Read", {"command": "anything"}) is None


def test_git_output_options_and_outside_paths_are_blocked(tmp_path) -> None:
    inside = tmp_path / "repo"
    inside.mkdir()
    (inside / "service.py").write_text("x\n", encoding="utf-8")
    guard = BashCommandGuard(
        ["Bash(git diff:*)", "Bash(git log:*)", "Bash(git status:*)"],
        workspace_roots=[str(inside)],
    )

    assert guard.inspect("Bash", {"command": "git diff -- service.py"}) is None
    assert guard.inspect("Bash", {"command": "git diff --stat"}) is None
    for command in (
        "git diff --output=out.patch service.py",
        "git diff --output out.patch service.py",
        "git diff --ext-diff",
        "git diff --no-index a.py b.py",
        "git log --output=log.txt",
        "git diff -- ../outside.py",
        "git diff C:/Windows/win.ini",
        "git diff --unknown-option",
        "git log --exec=rm",
        "git status --output=x",
    ):
        violation = guard.inspect("Bash", {"command": command})
        assert violation is not None, command
