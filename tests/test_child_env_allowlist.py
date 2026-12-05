"""The child environment allowlist, acceptance checks with `cwd`, and API keys from a
variable or a 0600 file."""

import json
import os
import sys

import pytest

from sidekick import child_env, cli, orchestrator, planner
from sidekick.approval import ApprovalPolicy
from sidekick.config import APPROVAL_BYPASS, APPROVAL_EDITS_NO_BASH

PARENT = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/home/u",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "TMPDIR": "/tmp/u",
    "ANTHROPIC_API_KEY": "anth-canary",
    "ANTHROPIC_BASE_URL": "https://example.invalid",
    "CLAUDE_CONFIG_DIR": "/home/u/.claude",
    "HTTPS_PROXY": "http://proxy.invalid:3128",
    "OPENAI_API_KEY": "openai-canary",
    "SIDEKICK_API_KEY": "sk-canary",
    "TELEGRAM_BOT_TOKEN": "tg-canary",
    "AWS_SECRET_ACCESS_KEY": "aws-canary",
    "AWS_REGION": "us-east-1",
    "GOOGLE_APPLICATION_CREDENTIALS": "/home/u/gcp.json",
}


def test_tool_child_gets_base_names_only():
    env = child_env.child_env(child_env.TOOL, PARENT)
    assert env == {
        "PATH": "/usr/bin:/bin", "HOME": "/home/u", "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8", "TMPDIR": "/tmp/u",
    }


def test_claude_child_gets_claude_settings_but_no_other_provider_keys():
    env = child_env.child_env(child_env.CLAUDE, PARENT)
    assert env["ANTHROPIC_API_KEY"] == "anth-canary"
    assert env["ANTHROPIC_BASE_URL"] == "https://example.invalid"
    assert env["CLAUDE_CONFIG_DIR"] == "/home/u/.claude"
    assert env["HTTPS_PROXY"] == "http://proxy.invalid:3128"
    for name in ("OPENAI_API_KEY", "SIDEKICK_API_KEY", "TELEGRAM_BOT_TOKEN",
                 "AWS_SECRET_ACCESS_KEY", "AWS_REGION", "GOOGLE_APPLICATION_CREDENTIALS"):
        assert name not in env


def test_claude_child_gets_cloud_credentials_only_for_the_selected_provider():
    bedrock = child_env.child_env(child_env.CLAUDE, {**PARENT, "CLAUDE_CODE_USE_BEDROCK": "1"})
    assert bedrock["AWS_SECRET_ACCESS_KEY"] == "aws-canary" and bedrock["AWS_REGION"] == "us-east-1"
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in bedrock
    vertex = child_env.child_env(child_env.CLAUDE, {**PARENT, "CLAUDE_CODE_USE_VERTEX": "true"})
    assert vertex["GOOGLE_APPLICATION_CREDENTIALS"] == "/home/u/gcp.json"
    assert "AWS_SECRET_ACCESS_KEY" not in vertex
    # Tool children never get them, whatever Claude Code is configured for.
    tool = child_env.child_env(child_env.TOOL, {**PARENT, "CLAUDE_CODE_USE_BEDROCK": "1"})
    assert "AWS_SECRET_ACCESS_KEY" not in tool


def test_named_passthrough_and_extra():
    parent = {**PARENT, "SIDEKICK_CHILD_ENV_PASS": " DATABASE_URL , ,FOO", "DATABASE_URL": "pg://x", "FOO": "1"}
    env = child_env.child_env(child_env.TOOL, parent, extra={"X": "y"})
    assert env["DATABASE_URL"] == "pg://x" and env["FOO"] == "1" and env["X"] == "y"
    assert "SIDEKICK_API_KEY" not in env and "SIDEKICK_CHILD_ENV_PASS" not in env


def test_unknown_kind_is_an_error():
    with pytest.raises(ValueError):
        child_env.child_env("other", PARENT)


# --- acceptance checks ----------------------------------------------------------------------

def test_check_with_cwd_runs_in_that_directory(tmp_path):
    (tmp_path / "web").mkdir()
    check = {"command": "python -c \"print(__import__('os').getcwd())\"", "cwd": "web"}
    ok, out = orchestrator.run_checks([check], tmp_path)
    assert ok, out
    assert str((tmp_path / "web").resolve()) in out
    assert out.startswith("$ python -c")
    assert "(in web)" in out


def test_check_cwd_cannot_escape_the_worktree(tmp_path):
    ok, out = orchestrator.run_checks([{"command": "ls", "cwd": "../"}], tmp_path)
    assert not ok and "[refused]" in out and "escapes" in out


def test_check_command_must_be_on_the_allowlist_unless_bypass(tmp_path):
    exe = sys.executable
    ok, out = orchestrator.run_checks(["true"], tmp_path)
    assert not ok and "not on the auto-approve allowlist" in out
    ok, out = orchestrator.run_checks(["true"], tmp_path, policy=ApprovalPolicy(APPROVAL_EDITS_NO_BASH))
    assert not ok
    ok, out = orchestrator.run_checks([f'{exe} -c "print(1)"'], tmp_path, policy=ApprovalPolicy(APPROVAL_BYPASS))
    assert ok, out


def test_failing_and_timed_out_checks(tmp_path):
    ok, out = orchestrator.run_checks(['python -c "raise SystemExit(3)"'], tmp_path)
    assert not ok and "[exit 3] FAIL" in out
    ok, out = orchestrator.run_checks(["python -c \"__import__('time').sleep(5)\""], tmp_path, timeout=1)
    assert not ok and "[timeout after 1s] FAIL" in out


def test_plan_parses_string_and_object_checks():
    plan = planner._parse_plan("t", {"subtasks": [{
        "id": "a", "description": "d",
        "acceptance_checks": ["pytest -q", {"command": "npm test", "cwd": "web"},
                              {"command": "ruff check .", "cwd": "."}, {"cwd": "x"}, None],
    }]})
    checks = plan.subtasks[0].acceptance_checks
    assert checks == ["pytest -q", {"command": "npm test", "cwd": "web"}, "ruff check ."]
    assert [planner.check_label(c) for c in checks] == ["pytest -q", "npm test (in web)", "ruff check ."]
    assert json.loads(json.dumps(plan.to_dict()))["subtasks"][0]["acceptance_checks"] == checks


def test_planner_prompt_describes_no_shell_checks():
    from sidekick.prompts import planner_prompt

    text = planner_prompt("t", "ws", 3)
    assert "without a shell" in text and '"cwd": "web"' in text and "pytest" in text


# --- API key sources ------------------------------------------------------------------------

def _cfg_from(tmp_path, *flags):
    args = cli.build_parser().parse_args(["--repo", str(tmp_path), "run", "t", *flags])
    return cli._mk_config(args)


def test_api_key_from_named_variable(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_KEY_VAR", "from-env")
    assert _cfg_from(tmp_path, "--api-key-env", "MY_KEY_VAR").api_key == "from-env"
    monkeypatch.delenv("MY_KEY_VAR")
    with pytest.raises(SystemExit):
        _cfg_from(tmp_path, "--api-key-env", "MY_KEY_VAR")


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
def test_api_key_from_owner_only_file(tmp_path):
    f = tmp_path / "key"
    f.write_text("from-file\n")
    f.chmod(0o600)
    assert _cfg_from(tmp_path, "--api-key-file", str(f)).api_key == "from-file"
    f.chmod(0o644)
    with pytest.raises(SystemExit) as e:
        _cfg_from(tmp_path, "--api-key-file", str(f))
    assert "chmod 600" in str(e.value) and "from-file" not in str(e.value)
