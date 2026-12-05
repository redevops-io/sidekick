"""Allowlisted environments for the processes sidekick starts.

Sidekick holds model provider keys, chat channel tokens and whatever else the user's shell
exported. None of that is passed on by default: every child gets an environment built from
an explicit list of names, and nothing else.

Two kinds of child:

* ``CLAUDE`` — a Claude Code session (sub-agent or planner). It calls Anthropic (or
  Bedrock/Vertex/Foundry when Claude Code is configured for them), so it gets the base names
  plus Claude Code's own configuration: names starting with ``ANTHROPIC_`` or ``CLAUDE_``,
  proxy and CA settings, and the cloud credentials of the third-party provider only when
  ``CLAUDE_CODE_USE_BEDROCK`` / ``CLAUDE_CODE_USE_VERTEX`` selects it.
* ``TOOL`` — a command run on a model's behalf (``run_bash`` in the LiteLLM loop, and the
  planner-written acceptance checks). Its output goes back to a model, so it gets the base
  names only: no provider key, no channel token, no proxy credentials.

Base names: ``PATH``, ``HOME``, user and shell identity, locale (``LANG``, ``LC_*``), time
zone, temporary directory, terminal, common toolchain locations (``VIRTUAL_ENV``,
``JAVA_HOME``, ``GOPATH``…) and the Windows system names that programs need to start.

``SIDEKICK_CHILD_ENV_PASS`` (comma-separated names) adds named variables to every child,
for a build or test that needs one. Names only; values are taken from sidekick's own
environment.

What this does not do: the child still runs as the same user, with the same ``HOME``, and
can read any file that user can read (``~/.aws``, ``~/.ssh``, shell profiles, the Claude Code
login). This removes secrets that live only in sidekick's environment from what children
inherit; it is not a sandbox.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

CLAUDE = "claude"
TOOL = "tool"

PASS_VAR = "SIDEKICK_CHILD_ENV_PASS"

BASE_NAMES = frozenset({
    # Identity, shell, terminal.
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "COLORTERM", "NO_COLOR",
    # Locale and time zone.
    "LANG", "LANGUAGE", "TZ",
    # Temporary directory.
    "TMPDIR", "TMP", "TEMP",
    # XDG base directories (locations, not credentials).
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
    # Toolchain locations used by builds and tests.
    "VIRTUAL_ENV", "CONDA_PREFIX", "PYENV_ROOT", "UV_CACHE_DIR", "PIP_CACHE_DIR",
    "JAVA_HOME", "GOPATH", "GOROOT", "GOCACHE", "CARGO_HOME", "RUSTUP_HOME",
    "NVM_DIR", "NODE_PATH", "DEVELOPER_DIR", "SDKROOT",
    # Windows: needed for programs to start and find their profile.
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "USERNAME",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PROGRAMW6432", "COMMONPROGRAMFILES", "HOMEDRIVE", "HOMEPATH", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS",
})
BASE_PREFIXES = ("LC_",)

# Claude Code's own configuration (auth, model, base URL, provider switches, feature flags).
CLAUDE_PREFIXES = ("ANTHROPIC_", "CLAUDE_")
CLAUDE_NAMES = frozenset({
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING", "DISABLE_AUTOUPDATER",
})
# Third-party provider credentials, passed only when Claude Code is configured for that provider.
BEDROCK_NAMES = frozenset({
    "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE",
})
VERTEX_NAMES = frozenset({
    "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT", "CLOUD_ML_REGION",
})
VERTEX_PREFIXES = ("VERTEX_REGION_",)

_TRUE = {"1", "true", "yes", "on"}


def _on(environ: Mapping[str, str], name: str) -> bool:
    return environ.get(name, "").strip().lower() in _TRUE


def passthrough_names(environ: Mapping[str, str]) -> set[str]:
    """Names listed in SIDEKICK_CHILD_ENV_PASS."""
    raw = environ.get(PASS_VAR, "")
    return {n.strip() for n in raw.split(",") if n.strip()}


def child_env(
    kind: str,
    environ: Mapping[str, str] | None = None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The environment for a child of `kind` (CLAUDE or TOOL), built from `environ`
    (default: this process's environment). `extra` entries are added last and win."""
    if kind not in (CLAUDE, TOOL):
        raise ValueError(f"unknown child kind {kind!r}")
    src = os.environ if environ is None else environ
    names = set(BASE_NAMES) | passthrough_names(src)
    prefixes: tuple[str, ...] = BASE_PREFIXES
    if kind == CLAUDE:
        names |= CLAUDE_NAMES
        prefixes += CLAUDE_PREFIXES
        if _on(src, "CLAUDE_CODE_USE_BEDROCK"):
            names |= BEDROCK_NAMES
        if _on(src, "CLAUDE_CODE_USE_VERTEX"):
            names |= VERTEX_NAMES
            prefixes += VERTEX_PREFIXES
    out = {k: v for k, v in src.items() if k in names or k.startswith(prefixes)}
    if extra:
        out.update(extra)
    return out
