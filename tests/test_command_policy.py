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


def test_non_bash_tools_are_ignored() -> None:
    guard = BashCommandGuard(["Bash(git log:*)"])

    assert guard.inspect("Read", {"command": "anything"}) is None
