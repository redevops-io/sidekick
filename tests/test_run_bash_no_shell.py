"""run_bash runs without a shell: chaining, substitution and path tricks are refused and a
planted environment canary never reaches the text returned to the model."""

import os
import stat
import subprocess
import uuid

import pytest

from sidekick import bash_exec
from sidekick import llm_session as K
from sidekick.approval import ApprovalPolicy
from sidekick.config import APPROVAL_ACCEPT_EDITS_ALLOWLIST, APPROVAL_BYPASS

CANARY_NAME = "SIDEKICK_TEST_CANARY_SECRET"


@pytest.fixture
def canary(monkeypatch):
    value = f"canary-{uuid.uuid4().hex}"
    monkeypatch.setenv(CANARY_NAME, value)
    return value


def _run(cmd, wd, level=APPROVAL_ACCEPT_EDITS_ALLOWLIST, **extra):
    return K._exec_tool("run_bash", {"command": cmd, **extra}, wd, ApprovalPolicy(level))


ADVERSARIAL = [
    # chaining and operators
    "ls; env",
    "ls ;env",
    "ls && env",
    "ls || env",
    "ls | env",
    "ls & env",
    "ls\nenv",
    "ls\renv",
    "git status; env",
    "git log -n 1 && printenv",
    "pytest --version | env",
    "ls '' ; env",
    # substitution
    "ls $(env)",
    'ls "$(env)"',
    "ls `env`",
    'ls "`env`"',
    "ls <(env)",
    # environment-variable expansion
    f"ls ${CANARY_NAME}",
    f"ls ${{{CANARY_NAME}}}",
    f'ls "${CANARY_NAME}"',
    f"grep -r ${CANARY_NAME} .",
    # redirects
    "ls > leak.txt",
    "ls >> leak.txt",
    "cat < leak.txt",
    "ls 2>&1",
    # quoting tricks
    "ls ';' env",
    'ls ";" env',
    "ls '&&' env",
    "ls \\; env",
    "l's' .; env",
    'ls"" .;env',
    "ls 'unterminated",
    # argv[0] path tricks
    "./ls .",
    "/bin/ls .",
    "/tmp/ls .",
    "../ls .",
    "bin/../ls .",
    "~/ls .",
    # not allowlisted / argument rules
    "env",
    "printenv",
    "sh -c env",
    "bash -c env",
    "git -c core.pager=env log",
    "git statusx",
    "git config --list",
    "git",
    # unicode lookalikes
    "ｌｓ .",
    "lѕ .",  # Cyrillic dze
    "ls; env",  # Greek question mark looks like ';'
    "ls env",
    "ls\u0085env",
    "ls \x00",
    "ls \x1b[2J",
]


@pytest.mark.parametrize("cmd", ADVERSARIAL)
def test_adversarial_command_refused_and_canary_never_returned(cmd, tmp_path, canary):
    (tmp_path / "leak.txt").write_text("x\n")
    out = _run(cmd, tmp_path)
    assert canary not in out
    assert out.startswith("error:"), out
    assert "[exit" not in out


@pytest.mark.parametrize("cmd", ["ls; env", "echo hi && env", f"echo ${CANARY_NAME}", "echo `env`", "echo hi > f"])
def test_bypass_still_runs_without_a_shell(cmd, tmp_path, canary):
    out = _run(cmd, tmp_path, level=APPROVAL_BYPASS)
    assert canary not in out
    assert out.startswith("error:"), out
    assert not (tmp_path / "f").exists()


def test_redirect_writes_nothing(tmp_path):
    _run("ls > made.txt", tmp_path)
    assert not (tmp_path / "made.txt").exists()


def _planted(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho planted ${CANARY_NAME}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_planted_executable_via_relative_path_entry_is_not_run(tmp_path, monkeypatch, canary):
    _planted(tmp_path / "pytest")
    monkeypatch.setenv("PATH", "." + os.pathsep + os.environ["PATH"])
    out = _run("pytest --version", tmp_path)
    assert canary not in out and "planted" not in out


def test_planted_executable_inside_worktree_path_entry_is_not_run(tmp_path, monkeypatch, canary):
    _planted(tmp_path / ".venv" / "bin" / "ruff")
    monkeypatch.setenv("PATH", str(tmp_path / ".venv" / "bin") + os.pathsep + os.environ["PATH"])
    out = _run("ruff --version", tmp_path)
    assert canary not in out and "planted" not in out


def test_planted_executable_as_dotslash_is_refused(tmp_path, canary):
    _planted(tmp_path / "ls")
    out = _run("./ls", tmp_path)
    assert out.startswith("error:") and "planted" not in out


# --- legitimate uses keep working ---------------------------------------------


def test_plain_allowlisted_command_runs(tmp_path):
    (tmp_path / "a.py").write_text("")
    out = _run("ls .", tmp_path)
    assert out.startswith("[exit 0]") and "a.py" in out


def test_unquoted_glob_expands_quoted_glob_does_not(tmp_path):
    (tmp_path / "a.py").write_text("")
    (tmp_path / "b.py").write_text("")
    assert "a.py" in _run("ls *.py", tmp_path) and "b.py" in _run("ls *.py", tmp_path)
    literal = _run("ls '*.py'", tmp_path)
    assert "[exit 0]" not in literal and "*.py" in literal


def test_quoted_arguments_and_python_inline(tmp_path):
    out = _run('python -c "print(6 * 7)"', tmp_path)
    assert out.startswith("[exit 0]") and "42" in out


def test_grep_alternation_without_pipe(tmp_path):
    (tmp_path / "f.txt").write_text("alpha\nbeta\ngamma\n")
    out = _run("grep -e alpha -e gamma f.txt", tmp_path)
    assert "alpha" in out and "gamma" in out and "beta" not in out


def test_git_subcommands(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "x.txt").write_text("x\n")
    assert _run("git status --short", tmp_path).startswith("[exit 0]")
    assert _run("git add x.txt", tmp_path).startswith("[exit 0]")
    assert _run("git diff --cached --stat", tmp_path).startswith("[exit 0]")


def test_cwd_argument_replaces_cd(tmp_path):
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "inner.txt").write_text("")
    out = _run("ls", tmp_path, cwd="web")
    assert out.startswith("[exit 0]") and "inner.txt" in out
    assert "escapes" in _run("ls", tmp_path, cwd="..")
    assert "error" in _run("ls", tmp_path, cwd="missing")


def test_bypass_allows_any_single_command(tmp_path):
    out = _run("echo hello", tmp_path, level=APPROVAL_BYPASS)
    assert out.startswith("[exit 0]") and "hello" in out


def test_output_is_bounded(tmp_path):
    out = _run('python -c "print(\'y\' * 2000000)"', tmp_path)
    assert len(out) <= 4100 and "clipped" in out


def test_output_windows_cap_bytes_read(tmp_path):
    out = bash_exec.run(
        'python -c "print(\'h\' * 50000 + \'t\' * 50000)"', tmp_path, rules=None, timeout=60, window=1000
    )
    assert "bytes of output omitted" in out and len(out) < 2500


def test_timeout_kills_process(tmp_path, monkeypatch):
    monkeypatch.setenv("SIDEKICK_BASH_TIMEOUT", "1")
    out = _run("python -c \"__import__('time').sleep(30)\"", tmp_path)
    assert "timeout" in out


def test_stdin_is_closed(tmp_path):
    out = _run("python -c \"print(repr(__import__('sys').stdin.read()))\"", tmp_path)
    assert out.startswith("[exit 0]") and "''" in out


def test_tokenizer_matches_shlex():
    for cmd in ['a "b c" d', "a 'b\\c' d", 'a "x\\"y"', "a\\ b c", "a '' b", 'a "*.py" *.py']:
        assert bash_exec.parse(cmd) == __import__("shlex").split(cmd)
    words = bash_exec.parse_words('ls "*.py" *.py \\*.py')
    assert [g for _, g in words] == [False, False, True, False]
