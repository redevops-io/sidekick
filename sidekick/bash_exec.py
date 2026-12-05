"""Shell-free execution for the LiteLLM loop's `run_bash` tool.

`run_bash` output is returned to the model provider, so the command must run exactly as
vetted. The command string is split with `shlex` into argv and run with `shell=False`:

* shell operators and substitutions (``; & | ` $ > <``, newlines, control characters) are
  refused anywhere in the string, quoted or not, with a message telling the model what to
  do instead (one command per call, the `cwd` argument instead of ``cd dir &&``);
* argv[0] must be a bare command name (no ``/``) that is on the allowlist, matched
  exactly, then resolved on ``PATH`` with relative entries and entries inside the working
  directory skipped, so ``./pytest`` or a planted ``.venv/bin/pytest`` never runs in its place;
* allowlist entries with a subcommand (``git status``, ``git diff``…) require that exact
  argv[1];
* unquoted ``*``/``?``/``[`` patterns in arguments are expanded relative to the working
  directory (as the shell did); ``~`` and environment variables are not expanded.

The child gets no stdin, closed file descriptors, its own process group (killed on
timeout), and its combined output is read back in bounded head/tail windows. Its
environment is the allowlisted TOOL environment from `child_env` (no provider keys or
channel tokens) unless the caller passes another one.

The same executor runs `run_bash` (LiteLLM loop) and the planner-written acceptance checks
(`orchestrator.run_checks`).

This is a policy check, not isolation: allowlisted interpreters and build tools (python,
node, uv, make, npm…) still run code as the host user and can read that user's files.
"""

from __future__ import annotations

import glob
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import child_env

# Refused anywhere in the command string. With no shell these would be passed through as
# literal text, but refusing them keeps the model's intent and the executed argv identical,
# and tools such as make or just expand `$(...)` in their own arguments.
SHELL_METACHARS = (";", "&", "|", "`", "$", ">", "<", "\n", "\r")

_GLOB_CHARS = ("*", "?", "[")

# Bytes kept from the start and the end of a command's combined output.
OUTPUT_WINDOW_BYTES = 64 * 1024

REFUSAL_HINT = (
    "run_bash runs one command without a shell. Shell operators, pipes, redirects and "
    "substitutions (; & | ` $ > < and newlines) are refused, even inside quotes. Run one "
    "command per call; pass `cwd` instead of `cd dir &&`; use the tool's own options instead "
    "of pipes (`git log -n 20`, `grep -c`, `grep -e A -e B` instead of `A|B`)."
)


class CommandRefused(ValueError):
    """The command is not runnable under the policy; the message is shown to the model."""


@dataclass(frozen=True)
class Rule:
    name: str
    subcommand: str | None = None  # required argv[1], or None for any arguments


def rules_from_prefixes(prefixes: list[str]) -> list[Rule]:
    """Turn allowlist prefixes ('uv ', 'git status') into exact argv rules."""
    rules = []
    for pre in prefixes:
        parts = pre.split()
        if not parts:
            continue
        rules.append(Rule(parts[0], parts[1] if len(parts) > 1 else None))
    return rules


def _tokenize(command: str) -> list[tuple[str, bool]]:
    """POSIX-style split into (word, has_unquoted_glob) pairs.

    Same quoting rules as `shlex.split(posix=True)` (the result is cross-checked against
    it); the flag records whether a glob character appeared outside quotes and unescaped,
    which is when the shell would have expanded it.
    """
    words: list[tuple[str, bool]] = []
    buf: list[str] = []
    in_word = globbable = False
    quote: str | None = None
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if quote == "'":
            if c == "'":
                quote = None
            else:
                buf.append(c)
        elif quote == '"':
            if c == '"':
                quote = None
            elif c == "\\" and i + 1 < n and command[i + 1] in ('"', "\\"):
                i += 1
                buf.append(command[i])
            else:
                buf.append(c)
        elif c in " \t":
            if in_word:
                words.append(("".join(buf), globbable))
                buf, in_word, globbable = [], False, False
        else:
            in_word = True
            if c in ("'", '"'):
                quote = c
            elif c == "\\":
                if i + 1 >= n:
                    raise ValueError("No escaped character")
                i += 1
                buf.append(command[i])
            else:
                if c in _GLOB_CHARS:
                    globbable = True
                buf.append(c)
        i += 1
    if quote is not None:
        raise ValueError("No closing quotation")
    if in_word:
        words.append(("".join(buf), globbable))
    return words


def parse_words(command: str) -> list[tuple[str, bool]]:
    """Split `command` into (argv word, expand-glob) pairs, refusing shell syntax."""
    if not command or not command.strip():
        raise CommandRefused("empty command")
    bad = sorted({c for c in SHELL_METACHARS if c in command})
    if bad:
        shown = " ".join("newline" if c == "\n" else "CR" if c == "\r" else c for c in bad)
        raise CommandRefused(f"shell syntax refused ({shown}). {REFUSAL_HINT}")
    if any((ord(c) < 0x20 and c != "\t") or 0x7F <= ord(c) <= 0x9F for c in command):
        raise CommandRefused(f"control characters refused. {REFUSAL_HINT}")
    try:
        words = _tokenize(command)
        reference = shlex.split(command, posix=True)
    except ValueError as e:
        raise CommandRefused(f"cannot parse command ({e}). {REFUSAL_HINT}") from e
    if [w for w, _ in words] != reference:
        raise CommandRefused(f"ambiguous quoting refused. {REFUSAL_HINT}")
    if not words:
        raise CommandRefused("empty command")
    return words


def parse(command: str) -> list[str]:
    """argv for `command`, refusing shell syntax."""
    return [w for w, _ in parse_words(command)]


def check_allowed(argv: list[str], rules: list[Rule] | None) -> None:
    """Match argv against the allowlist rules (None = no allowlist, bypass level)."""
    name = argv[0]
    if rules is None:
        return
    if "/" in name or "\\" in name:
        raise CommandRefused(
            f"command '{name}' is a path; use the bare allowlisted command name. {REFUSAL_HINT}"
        )
    matching = [r for r in rules if r.name == name]
    if not matching:
        allowed = ", ".join(sorted({r.name for r in rules}))
        raise CommandRefused(f"command '{name}' is not on the auto-approve allowlist ({allowed})")
    if any(r.subcommand is None for r in matching):
        return
    sub = argv[1] if len(argv) > 1 else None
    subs = sorted(r.subcommand for r in matching if r.subcommand)
    if sub not in subs:
        raise CommandRefused(
            f"'{name}' is allowed only as: " + ", ".join(f"{name} {s}" for s in subs)
        )


def _search_path(cwd: Path) -> list[str]:
    out = []
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue  # '' and relative entries mean "the working directory"
        real = Path(os.path.realpath(entry))
        if real == cwd or cwd in real.parents:
            continue
        out.append(entry)
    return out


def resolve(name: str, cwd: Path, *, allow_paths: bool) -> str:
    """Absolute path of the executable argv[0] names."""
    if "/" in name:
        if not allow_paths:
            raise CommandRefused(f"command '{name}' is a path. {REFUSAL_HINT}")
        exe = name if os.path.isabs(name) else str(cwd / name)
        if os.path.isfile(exe) and os.access(exe, os.X_OK):
            return exe
        raise CommandRefused(f"command not found: {name}")
    found = shutil.which(name, path=os.pathsep.join(_search_path(cwd)))
    if not found:
        raise CommandRefused(f"command not found: {name}")
    return found


def expand_globs(words: list[tuple[str, bool]], cwd: Path) -> list[str]:
    """Expand unquoted glob patterns relative to cwd, as the shell did; a pattern with no
    match is passed through unchanged (the shell default)."""
    out: list[str] = []
    for word, globbable in words:
        if globbable:
            matches = sorted(glob.glob(word, root_dir=str(cwd)))
            if matches:
                out.extend(matches)
                continue
        out.append(word)
    return out


def _read_windows(fh, window: int) -> tuple[str, int]:
    fh.seek(0, os.SEEK_END)
    size = fh.tell()
    fh.seek(0)
    if size <= 2 * window:
        data = fh.read()
        return data.decode("utf-8", errors="replace"), size
    head = fh.read(window)
    fh.seek(size - window)
    tail = fh.read(window)
    omitted = size - 2 * window
    text = (
        head.decode("utf-8", errors="replace")
        + f"\n... [{omitted} bytes of output omitted] ...\n"
        + tail.decode("utf-8", errors="replace")
    )
    return text, size


def execute(
    command: str,
    cwd: Path,
    *,
    rules: list[Rule] | None,
    timeout: float,
    subdir: str | None = None,
    window: int = OUTPUT_WINDOW_BYTES,
    env: Mapping[str, str] | None = None,
) -> tuple[int | None, str]:
    """Vet and run `command`; return (exit code, output), exit code None on timeout.

    `env` defaults to the allowlisted TOOL environment. Raises CommandRefused."""
    cwd = Path(cwd).resolve()
    run_dir = cwd
    if subdir not in (None, "", "."):
        run_dir = (cwd / subdir).resolve()
        if run_dir != cwd and cwd not in run_dir.parents:
            raise CommandRefused(f"cwd '{subdir}' escapes the working directory")
        if not run_dir.is_dir():
            raise CommandRefused(f"cwd '{subdir}' is not a directory")
    words = parse_words(command)
    argv = [w for w, _ in words]
    check_allowed(argv, rules)
    exe = resolve(argv[0], cwd, allow_paths=rules is None)
    args = expand_globs(words[1:], run_dir)
    child = dict(env) if env is not None else child_env.child_env(child_env.TOOL)
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen(
                [exe, *args],
                cwd=str(run_dir),
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                close_fds=True,
                start_new_session=True,
                env=child,
            )
        except (OSError, ValueError) as e:
            raise CommandRefused(f"cannot start '{argv[0]}': {e}") from e
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
            proc.wait()
            text, _ = _read_windows(out, window)
            return None, text
        text, _ = _read_windows(out, window)
    return rc, text


def run(
    command: str,
    cwd: Path,
    *,
    rules: list[Rule] | None,
    timeout: float,
    subdir: str | None = None,
    window: int = OUTPUT_WINDOW_BYTES,
    env: Mapping[str, str] | None = None,
) -> str:
    """Vet and run `command`; return '[exit N]\\n<output>'. Raises CommandRefused."""
    rc, text = execute(command, cwd, rules=rules, timeout=timeout, subdir=subdir, window=window, env=env)
    if rc is None:
        return f"[timeout after {timeout:g}s; process group killed]\n{text}"
    return f"[exit {rc}]\n{text}"
