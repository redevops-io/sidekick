"""Canary secrets planted in sidekick's environment never reach a child process.

Every child type is covered: Claude Code sub-agent sessions and the planner (through a fake
`claude` binary that records its argv and environment), `run_bash` and acceptance checks
(through a command that prints its whole environment). The canaries are synthetic. The
tests use only interfaces that existed before the allowlist, so they also run against the
old code, where they fail.
"""

import json
import os
import stat
import sys
import uuid

import pytest

from sidekick import agent_session, cli, orchestrator, planner
from sidekick import llm_session as K
from sidekick.approval import ApprovalPolicy
from sidekick.config import APPROVAL_ACCEPT_EDITS_ALLOWLIST, APPROVAL_BYPASS, Config
from sidekick.repo_context import RepoContext

# Secrets a user's shell typically exports; none of them may reach any child.
SECRET_NAMES = (
    "SIDEKICK_API_KEY",
    "OPENAI_API_KEY",
    "MOONSHOT_API_KEY",
    "GEMINI_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "SLACK_BOT_TOKEN",
    "GITHUB_TOKEN",
    "AWS_SECRET_ACCESS_KEY",
    "DATABASE_URL",
    "SIDEKICK_TEST_UNRELATED_SECRET",
)
# Reaches the Claude Code child (it calls Anthropic) and nothing else.
ANTHROPIC = "ANTHROPIC_API_KEY"

PRINT_ENV = "python -c \"print(__import__('json').dumps(dict(__import__('os').environ)))\""


@pytest.fixture
def canaries(monkeypatch):
    values = {}
    for name in (*SECRET_NAMES, ANTHROPIC):
        values[name] = f"canary-{name.lower()}-{uuid.uuid4().hex}"
        monkeypatch.setenv(name, values[name])
    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_USE_VERTEX", raising=False)
    monkeypatch.delenv("SIDEKICK_CHILD_ENV_PASS", raising=False)
    return values


FAKE_CLAUDE = r'''#!{python}
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "record-%d.json" % os.getpid()), "w") as f:
    json.dump({{"argv": sys.argv, "env": dict(os.environ)}}, f)
if "stream-json" in sys.argv:
    print(json.dumps({{"type": "result", "subtype": "success", "is_error": False,
                      "result": "done", "num_turns": 1}}))
else:
    plan = {{"subtasks": [{{"id": "a", "title": "A", "description": "do a"}}]}}
    print(json.dumps({{"type": "result", "result": json.dumps(plan)}}))
'''


@pytest.fixture
def fake_claude(tmp_path):
    d = tmp_path / "fakebin"
    d.mkdir()
    exe = d / "claude"
    exe.write_text(FAKE_CLAUDE.format(python=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)

    def records():
        return [json.loads(p.read_text()) for p in sorted(d.glob("record-*.json"))]

    return exe, records


def _assert_no_secret(text: str, canaries: dict, *, allow_anthropic: bool):
    for name, value in canaries.items():
        if name == ANTHROPIC and allow_anthropic:
            continue
        assert value not in text, f"{name} canary reached the child"


def _cfg(tmp_path, exe, provider="claude"):
    cfg = Config(repo_root=tmp_path)
    cfg.claude_bin = str(exe)
    cfg.provider = provider
    cfg.agent_timeout_s = 60
    return cfg


# --- Claude Code sub-agent sessions ---------------------------------------------------------

def test_claude_agent_child_gets_no_secrets(tmp_path, canaries, fake_claude):
    exe, records = fake_claude
    cfg = _cfg(tmp_path, exe)
    res = agent_session.run_agent_sync(cfg, ApprovalPolicy(APPROVAL_ACCEPT_EDITS_ALLOWLIST), "a", "do it", tmp_path)
    assert res.error is None, res.error
    (rec,) = records()
    _assert_no_secret(json.dumps(rec["env"]), canaries, allow_anthropic=True)
    # The process that calls Anthropic keeps its own credential and the basics.
    assert rec["env"].get(ANTHROPIC) == canaries[ANTHROPIC]
    assert rec["env"].get("PATH") == os.environ["PATH"]
    assert rec["env"].get("HOME") == os.environ["HOME"]
    _assert_no_secret(json.dumps(rec["argv"]), canaries, allow_anthropic=False)


def test_claude_agent_child_uses_strict_empty_mcp_config(tmp_path, canaries, fake_claude):
    exe, records = fake_claude
    cfg = _cfg(tmp_path, exe)
    agent_session.run_agent_sync(cfg, ApprovalPolicy(APPROVAL_BYPASS), "a", "do it", tmp_path)
    (rec,) = records()
    argv = rec["argv"]
    assert "--strict-mcp-config" in argv
    assert json.loads(argv[argv.index("--mcp-config") + 1]) == {"mcpServers": {}}
    assert argv[argv.index("--setting-sources") + 1] == "project"


# --- planner (Claude Code) ------------------------------------------------------------------

def test_planner_child_gets_no_secrets_and_strict_mcp(tmp_path, canaries, fake_claude):
    exe, records = fake_claude
    cfg = _cfg(tmp_path, exe)
    plan = planner.make_plan(cfg, RepoContext(root=tmp_path), "task")
    assert [s.id for s in plan.subtasks] == ["a"]  # parsed from the fake's reply
    (rec,) = records()
    _assert_no_secret(json.dumps(rec["env"]), canaries, allow_anthropic=True)
    _assert_no_secret(json.dumps(rec["argv"]), canaries, allow_anthropic=False)
    argv = rec["argv"]
    assert "--strict-mcp-config" in argv
    assert json.loads(argv[argv.index("--mcp-config") + 1]) == {"mcpServers": {}}
    assert argv[argv.index("--setting-sources") + 1] == "project"


# --- run_bash (LiteLLM loop) ----------------------------------------------------------------

@pytest.mark.parametrize("level", [APPROVAL_ACCEPT_EDITS_ALLOWLIST, APPROVAL_BYPASS])
def test_run_bash_child_gets_no_secrets(tmp_path, canaries, level):
    out = K._exec_tool("run_bash", {"command": PRINT_ENV}, tmp_path, ApprovalPolicy(level))
    assert out.startswith("[exit 0]"), out
    child = json.loads(out.split("\n", 1)[1])
    assert "PATH" in child
    _assert_no_secret(out, canaries, allow_anthropic=False)


# --- acceptance checks ----------------------------------------------------------------------

def test_acceptance_check_child_gets_no_secrets(tmp_path, canaries):
    ok, out = orchestrator.run_checks([PRINT_ENV], tmp_path)
    assert ok, out
    assert '"PATH"' in out
    _assert_no_secret(out, canaries, allow_anthropic=False)


def test_acceptance_check_shell_chaining_cannot_print_env(tmp_path, canaries):
    for check in ("ls && env", "ls; printenv", "echo $SIDEKICK_API_KEY", "ls $(env)", "env | cat"):
        ok, out = orchestrator.run_checks([check], tmp_path)
        assert not ok, check
        _assert_no_secret(out, canaries, allow_anthropic=False)


# --- no key in argv -------------------------------------------------------------------------

def test_api_key_flag_is_refused(tmp_path, canaries):
    args = cli.build_parser().parse_args(["--repo", str(tmp_path), "run", "t", "--api-key", "sk-canary"])
    with pytest.raises(SystemExit) as e:
        cli._mk_config(args)
    assert "sk-canary" not in str(e.value)


def test_planner_argv_carries_no_secret_even_when_key_configured(tmp_path, canaries, fake_claude):
    exe, records = fake_claude
    cfg = _cfg(tmp_path, exe)
    cfg.api_key = canaries["SIDEKICK_API_KEY"]
    planner.make_plan(cfg, RepoContext(root=tmp_path), "task")
    agent_session.run_agent_sync(cfg, ApprovalPolicy(), "a", "do it", tmp_path)
    for rec in records():
        _assert_no_secret(json.dumps(rec["argv"]), canaries, allow_anthropic=False)
        _assert_no_secret(json.dumps(rec["env"]), canaries, allow_anthropic=True)
