"""验证目标的项目归属必须与实际执行参数一致，不能被配置或产物路径冒领。"""

import subprocess
from pathlib import Path

import pytest

from autocoding_agent.adapters.claude_code import _safe_tool_data
from autocoding_agent.core.validation_targets import command_project, split_command


def test_windows_argv_keeps_backslashes_and_spaces():
    args = [r"C:\Program Files\Python\python.exe", "-m", "pytest", "-k", "a and b",
            r"..\backend v2\check_repair.py::test_case"]
    assert split_command(subprocess.list2cmdline(args)) == args
    assert split_command(r"pytest --junitxml='..\output dir\result.xml' #case.py") == [
        "pytest", r"--junitxml=..\output dir\result.xml", "#case.py",
    ]


@pytest.mark.parametrize("command", ["", "   ", 'pytest "a.py', "pytest 'b", "a\nb", "a\0"])
def test_malformed_command_is_not_executable(command):
    with pytest.raises(ValueError):
        split_command(command)


@pytest.mark.parametrize(("command", "expected"), [
    ("python -m pytest -q -p no:cacheprovider ../backend/check_repair.py", "B"),
    ("pytest --junitxml ../backend/result.xml test_a.py", "A"),
    ("pytest -c pytest.ini ../backend/check_repair.py", "B"),
    ('pytest "../backend v2/check_repair.py"', "C"),
    (r"pytest -k 'run and not skip' '..\backend v2\check_repair.py::test_row[1]'", "C"),
    ("python -m ruff check --config ./ruff.toml ../backend", "B"),
    ('ruff format --check "nested project"', "D"),
    ('dotnet test --settings test.runsettings "../backend v2/Test.csproj" --no-build', "C"),
    ('dotnet build "../backend v2/Test.sln" -c Release -o ../backend/bin', "C"),
    ("dotnet test --project=../backend/Tests.csproj --results-directory ./output", "B"),
    ("npm test --prefix ../backend -- --runInBand", "B"),
    ('npm run typecheck --prefix="../backend v2"', "C"),
    ("cargo test --target-dir ../backend/out --manifest-path ./Cargo.toml", "A"),
    ("go test -coverprofile ./cover.out ../backend/...", "B"),
    ("pytest ../backend/check_a.py ../backend/check_b.py", "B"),
    ("pytest ./check_a.py ../backend/check_b.py", None),
    ('pytest . "./nested project/check_b.py"', None),
    ("pytest ../outside/check.py", None),
    ("pytest ./test.py ../outside/check.py", None),
    ("pytest -q -p no:cacheprovider", None),
    ("pytest --junitxml ../backend/report.xml", None),
    ("pytest --unknown-option ../backend/report.xml", None),
    ("pytest --collect-only ../backend/check.py", None),
    ("pytest --help ./test.py", None),
    ("ruff check --version ../backend", None),
    ("dotnet test --list-tests ../backend", None),
    ('pytest "../backend v2', None),
    ("git status", None),
])
def test_verification_command_attribution(tmp_path: Path, command: str, expected: str | None):
    first = tmp_path / "mes"
    roots = {
        str(first): "A", str(tmp_path / "backend"): "B", str(tmp_path / "backend v2"): "C",
        str(first / "nested project"): "D",
    }
    for root in roots:
        Path(root).mkdir()
    assert command_project(command, str(first), roots) == expected
    data = _safe_tool_data("Bash", {"command": command}, str(first), list(roots), roots)
    assert data.get("project_id") == expected


def test_single_project_implicit_cwd_does_not_override_explicit_external_path(tmp_path: Path):
    roots = {str(tmp_path): "A"}
    assert command_project("pytest -q", str(tmp_path), roots) == "A"
    assert command_project("pytest ../outside/test.py", str(tmp_path), roots) is None
