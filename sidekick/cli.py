"""sidekick command-line interface.

  sidekick run "<task>"     decompose, fan out auto-approved agents, merge, report
  sidekick plan "<task>"    print the subtask plan only
  sidekick metrics          print the objective table from metrics.jsonl
  sidekick status           show the last run's working memory
  sidekick bench            run the seed benchmark (serial baseline vs orchestrated)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from . import metrics as M
from . import voice as V
from .approval import ApprovalPolicy
from .config import Config
from .orchestrator import Orchestrator
from .planner import check_label, load_plan, make_plan, save_plan
from .repo_context import gather

try:
    from rich.console import Console
    from rich.table import Table

    _console = Console()
except Exception:  # pragma: no cover
    _console = None


def _print(msg: str = "") -> None:
    if _console:
        _console.print(msg)
    else:  # pragma: no cover
        print(msg)


def render_objectives(objs: list[M.Objective]) -> None:
    if _console:
        table = Table(title="sidekick objectives", expand=False)
        for col in ("id", "objective", "value", "target", "status"):
            table.add_column(col)
        for o in objs:
            if o.value is None:
                val, status, style = "—", "no data", "dim"
            else:
                val = f"{o.value:,.1f}{o.unit}" if o.unit != "x" else f"{o.value:.2f}x"
                if o.passed is None:
                    status, style = "info", "cyan"
                elif o.passed:
                    status, style = "PASS", "green"
                else:
                    status, style = "MISS", "red"
            table.add_row(o.id, o.name, val, o.target, f"[{style}]{status}[/{style}]")
        _console.print(table)
    else:  # pragma: no cover
        for o in objs:
            print(f"{o.id} {o.name}: {o.value} (target {o.target})")


def _mk_config(args) -> Config:
    cfg = Config(repo_root=Path(args.repo).resolve())
    if getattr(args, "concurrency", None):
        cfg.concurrency = args.concurrency
    if getattr(args, "approval", None):
        cfg.approval = args.approval
    if getattr(args, "model", None):
        # One flag for both backends: LiteLLM model string and the native Claude --model.
        cfg.model = args.model
        cfg.agent_model = args.model
    if getattr(args, "vscode", None) is not None:
        cfg.vscode = args.vscode
    if getattr(args, "provider", None):
        cfg.provider = args.provider
    if getattr(args, "api_base", None):
        cfg.api_base = args.api_base
    if getattr(args, "api_key_argv", None):
        # A key on the command line is visible to every local user in the process list and
        # lands in shell history; refuse it and say what to use instead.
        raise SystemExit(
            "sidekick: --api-key is no longer accepted (a key in argv is visible in the process "
            "list and shell history). Use --api-key-env NAME, --api-key-file PATH (mode 0600), "
            "SIDEKICK_API_KEY, or the provider's key variable."
        )
    if getattr(args, "api_key_env", None):
        cfg.api_key = _key_from_env(args.api_key_env)
    if getattr(args, "api_key_file", None):
        cfg.api_key = _key_from_file(args.api_key_file)
    if getattr(args, "temperature", None) is not None:
        cfg.temperature = args.temperature
    return cfg


def _key_from_env(name: str) -> str:
    import os

    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"sidekick: --api-key-env {name}: the variable is not set or empty")
    return value


def _key_from_file(path: str) -> str:
    """Read an API key from a file that only its owner can read (POSIX mode check)."""
    import os
    import stat

    p = Path(path).expanduser()
    try:
        st = p.stat()
    except OSError as e:
        raise SystemExit(f"sidekick: --api-key-file {path}: {e.strerror or e}") from e
    if not stat.S_ISREG(st.st_mode):
        raise SystemExit(f"sidekick: --api-key-file {path}: not a regular file")
    if os.name == "posix" and st.st_mode & 0o077:
        raise SystemExit(
            f"sidekick: --api-key-file {path}: readable by group or others "
            f"(mode {stat.S_IMODE(st.st_mode):04o}); run chmod 600 on it"
        )
    value = p.read_text(encoding="utf-8").strip()
    if not value:
        raise SystemExit(f"sidekick: --api-key-file {path}: the file is empty")
    return value


def _ensure_endpoint_reachable(cfg) -> None:
    """Warn (don't fail) if a *local* OpenAI-compatible server isn't answering.

    Only probes providers that point at a local api_base (local-cpu / local-metal /
    selfhosted). Hosted providers (openai/anthropic/…) and the native Claude backend are
    skipped. Never exits: the probe may be blocked while the chat call still works, and
    planning falls back gracefully."""
    from .providers import is_claude

    if is_claude(cfg.provider):
        return
    settings = cfg.llm()
    if not settings.reachable_check or not settings.api_base:
        return
    import urllib.error
    import urllib.request

    url = f"{settings.api_base.rstrip('/')}/models"
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {settings.api_key or 'EMPTY'}"}, method="GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=3):
            return
    except (urllib.error.URLError, OSError) as e:
        _print(
            f"[warn] local model server not reachable at {settings.api_base} ({e}).\n"
            f"       Start one, e.g.:  llama-server -m model.gguf --port 8080  (add -ngl 99 for "
            f"Metal/GPU),\n"
            f"       or point elsewhere with --api-base / SIDEKICK_API_BASE. Continuing anyway."
        )


def cmd_plan(args) -> int:
    cfg = _mk_config(args)
    ctx = gather(cfg.repo_root)
    plan = make_plan(cfg, ctx, args.task, max_subtasks=args.max_subtasks)
    _print(json.dumps(plan.to_dict(), indent=2))
    return 0


def _confirm_plan(plan) -> bool:
    _print(f"\n[bold]Plan for:[/bold] {plan.task}" if _console else f"\nPlan for: {plan.task}")
    for s in plan.subtasks:
        deps = f" (after {', '.join(s.deps)})" if s.deps else ""
        _print(f"  • [{s.id}]{deps} {s.title}")
        if s.acceptance_checks:
            _print(f"      checks: {'; '.join(check_label(c) for c in s.acceptance_checks)}")
    if not sys.stdin.isatty():
        return True
    try:
        resp = input("\nProceed? [Y/n] ").strip().lower()
    except EOFError:
        return True
    return resp in ("", "y", "yes")


def _build_notifier(args):
    """Build a channels.Notifier from --notify (or SIDEKICK_CHANNELS); None if disabled."""
    if not getattr(args, "notify", False):
        return None
    from .channels import make_notifier

    names = None
    sel = getattr(args, "channels", None)
    if sel:
        names = [n.strip() for n in sel.split(",") if n.strip()]
    notifier = make_notifier(names)
    if not notifier.active:
        _print(
            "[warn] --notify set but no channels are configured (set SIDEKICK_TELEGRAM_TOKEN, "
            "SIDEKICK_SLACK_BOT_TOKEN, …). Continuing without notifications."
            if _console
            else "[warn] --notify set but no channels configured; continuing without notifications."
        )
        return None
    return notifier


def _orchestrate(cfg: Config, ctx, plan, *, emit_json: bool = False, notifier=None) -> int:
    """Run a plan to completion, print the result + objective table.

    When `emit_json=True`, replaces the human-friendly output with a
    single JSON envelope on stdout — suitable for callers (e.g. another
    Claude Code session that delegated to sidekick via `sidekick run
    --json`) that need to parse the outcome programmatically.
    """
    policy = ApprovalPolicy(level=cfg.approval)
    backend = (
        f"claude:{cfg.agent_model or 'default'}"
        if cfg.provider == "claude"
        else f"{cfg.provider}:{cfg.llm().model}"
    )
    if not emit_json:
        _print(
            f"[dim]Running {len(plan.subtasks)} subtask(s) · backend={backend} · "
            f"concurrency={cfg.concurrency} · approval={policy.describe()}[/dim]"
            if _console
            else f"Running {len(plan.subtasks)} subtask(s) · backend={backend} · concurrency={cfg.concurrency}"
        )
    report = asyncio.run(Orchestrator(cfg, policy, notifier=notifier).run(plan, ctx, mode="orchestrated"))
    exit_code = 0 if report.n_accepted == len(report.outcomes) else 2

    if emit_json:
        # Single JSON object on stdout. Stable; documented in
        # examples/delegate-to-sidekick.SKILL.md — please keep
        # backwards-compatible. The shape matches the `claude` branch's
        # envelope; the `backend` field tells the caller which sub-agent
        # runtime was actually used (selfhosted vs claude).
        envelope = {
            "schema_version": 1,
            "ok": exit_code == 0,
            "exit_code": exit_code,
            "task": report.task,
            "run_id": report.run_id,
            "repo_root": str(cfg.repo_root),
            "wall_ms": report.wall_ms,
            "concurrency": cfg.concurrency,
            "approval": policy.describe(),
            "backend": backend,
            "n_accepted": report.n_accepted,
            "n_total": len(report.outcomes),
            "n_merged": report.n_merged,
            "progress_path": report.progress_path or None,
            "outcomes": [
                {
                    "subtask_id":  o.subtask.id,
                    "title":       o.subtask.title,
                    "deps":        list(o.subtask.deps),
                    "branch":      o.branch,
                    "accepted":    o.accepted,
                    "first_attempt": o.first_attempt,
                    "attempts":    o.attempts,
                    "merged":      o.merged,
                    "merge_attempted": o.merge_attempted,
                    "check_output_tail": (o.check_output[-2000:] if o.check_output else ""),
                }
                for o in report.outcomes
            ],
        }
        print(json.dumps(envelope, indent=2))
        return exit_code

    _print(
        f"\n[bold]Done:[/bold] {report.n_accepted}/{len(report.outcomes)} accepted, "
        f"{report.n_merged} merged, wall {report.wall_ms/1000:.1f}s"
        if _console
        else f"\nDone: {report.n_accepted}/{len(report.outcomes)} accepted, "
        f"{report.n_merged} merged, wall {report.wall_ms/1000:.1f}s"
    )
    for o in report.outcomes:
        flag = "✓" if o.accepted else "✗"
        _print(f"  {flag} [{o.subtask.id}] attempts={o.attempts} merged={o.merged}")
    if report.progress_path:
        _print(
            f"[dim]live progress doc: {report.progress_path}[/dim]"
            if _console
            else f"progress: {report.progress_path}"
        )
    render_objectives(M.compute(M.load(cfg.metrics_path)))
    return exit_code


def cmd_run(args) -> int:
    cfg = _mk_config(args)
    _ensure_endpoint_reachable(cfg)
    ctx = gather(cfg.repo_root)
    emit_json = bool(getattr(args, "json", False))
    if args.plan_file:
        plan = load_plan(Path(args.plan_file))
    else:
        if not emit_json:
            _print("[dim]planning…[/dim]" if _console else "planning…")
        plan = make_plan(cfg, ctx, args.task, max_subtasks=args.max_subtasks)
    cfg.ensure_dirs()
    save_plan(plan, cfg.state_dir / "last_plan.json")

    # --json implies --yes: the caller is non-interactive and can't
    # answer a confirmation prompt. Skip _confirm_plan entirely.
    if not (args.yes or emit_json) and not _confirm_plan(plan):
        _print("Aborted.")
        return 1
    return _orchestrate(cfg, ctx, plan, emit_json=emit_json, notifier=_build_notifier(args))


def cmd_gateway(args) -> int:
    """Run the chat gateway: receive coding tasks over Telegram/Slack/WhatsApp/iMessage,
    orchestrate them, and reply with the result."""
    from .channels import load_channels
    from .channels.gateway import Gateway

    cfg = _mk_config(args)
    cfg.ensure_dirs()
    _ensure_endpoint_reachable(cfg)
    names = [n.strip() for n in args.channels.split(",") if n.strip()] if args.channels else None
    channels = load_channels(names)
    if not channels:
        _print(
            "No channels configured. Set at least one channel's credentials, e.g. "
            "SIDEKICK_TELEGRAM_TOKEN, then retry."
        )
        return 2
    gw = Gateway(
        cfg, channels, max_subtasks=args.max_subtasks,
        http_host=args.http_host, http_port=args.http_port,
    )
    enabled = ", ".join(c.name for c in gw.channels)
    access = "OPEN (anyone)" if gw.open_access else (f"allowlist={sorted(gw.allow) or 'EMPTY → closed'}")
    _print(
        f"[bold cyan]sidekick gateway[/bold cyan] · channels: {enabled} · access: {access}\n"
        f"webhook server on {args.http_host}:{args.http_port} (Slack/WhatsApp). Ctrl-C to stop."
        if _console
        else f"sidekick gateway · channels: {enabled} · access: {access}"
    )
    if not gw.open_access and not gw.allow:
        _print(
            "[warn] no SIDEKICK_GATEWAY_ALLOW set and not SIDEKICK_GATEWAY_OPEN=1 — the "
            "gateway will refuse every request. Set one to accept tasks."
            if _console
            else "[warn] gateway is closed: set SIDEKICK_GATEWAY_ALLOW or SIDEKICK_GATEWAY_OPEN=1."
        )
    try:
        gw.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_repl(args) -> int:
    """Interactive loop: type a coding task, sidekick fans it out. Auto-launchable on
    VSCode folder-open so sidekick is your default coding workflow."""
    cfg = _mk_config(args)
    cfg.ensure_dirs()
    banner = (
        f"sidekick repl · repo={cfg.repo_root.name} · concurrency={cfg.concurrency} · "
        f"approval={ApprovalPolicy(cfg.approval).describe()}\n"
        "Type a coding task and press Enter (sidekick plans → fans out → merges). "
        "Ctrl-D or 'exit' to quit."
    )
    _print(f"[bold cyan]{banner}[/bold cyan]" if _console else banner)
    while True:
        if getattr(args, "voice", False):
            task = _capture_task_voice(args.seconds)
            if task is None:
                _print("(no input — Ctrl-C again to exit)")
                continue
            task = task.strip()
        else:
            try:
                task = input("\nsidekick> ").strip()
            except (EOFError, KeyboardInterrupt):
                _print("\nbye.")
                return 0
        if not task:
            continue
        if task in ("exit", "quit"):
            return 0
        ctx = gather(cfg.repo_root)
        _print("[dim]planning…[/dim]" if _console else "planning…")
        plan = make_plan(cfg, ctx, task, max_subtasks=args.max_subtasks)
        save_plan(plan, cfg.state_dir / "last_plan.json")
        if not args.yes and not _confirm_plan(plan):
            _print("skipped.")
            continue
        _orchestrate(cfg, ctx, plan)


def _capture_task_voice(seconds: int | None) -> str | None:
    """Record a spoken task and return the transcript, or None on error/empty."""
    if not V.available():
        _print("voice unavailable: need ffmpeg/arecord + an STT key (e.g. OPENAI_API_KEY).")
        return None
    try:
        input("[voice] press Enter, then speak your task…")
    except (EOFError, KeyboardInterrupt):
        return None
    _print("[dim]listening…[/dim]" if _console else "listening…")
    try:
        task = V.listen(seconds)
    except V.VoiceError as e:
        _print(f"voice error: {e}")
        return None
    _print(f"[bold]heard:[/bold] {task}" if _console else f"heard: {task}")
    return task or None


def cmd_voice(args) -> int:
    cfg = _mk_config(args)
    _ensure_endpoint_reachable(cfg)
    cfg.ensure_dirs()
    task = _capture_task_voice(args.seconds)
    if not task:
        return 1
    if args.transcribe_only:
        return 0
    ctx = gather(cfg.repo_root)
    _print("[dim]planning…[/dim]" if _console else "planning…")
    plan = make_plan(cfg, ctx, task, max_subtasks=args.max_subtasks)
    save_plan(plan, cfg.state_dir / "last_plan.json")
    if not args.yes and not _confirm_plan(plan):
        _print("Aborted.")
        return 1
    return _orchestrate(cfg, ctx, plan)


def cmd_metrics(args) -> int:
    cfg = _mk_config(args)
    render_objectives(M.compute(M.load(cfg.metrics_path)))
    return 0


def cmd_status(args) -> int:
    cfg = _mk_config(args)
    runs = sorted(cfg.runs_dir.glob("*/working_memory.json")) if cfg.runs_dir.exists() else []
    if not runs:
        _print("No runs yet.")
        return 0
    data = json.loads(runs[-1].read_text())
    _print(f"[bold]Last run:[/bold] {runs[-1].parent.name}" if _console else f"Last run: {runs[-1].parent.name}")
    _print(f"  task: {data.get('task','')}")
    _print(f"  done: {', '.join(data.get('done_subtasks', [])) or '—'}")
    _print(f"  open: {', '.join(data.get('open_subtasks', [])) or '—'}")
    return 0


def cmd_bench(args) -> int:
    from experiments.bench import run_bench

    return run_bench(repo=args.repo, concurrency=args.concurrency or 3, keep=args.keep)


# --- Sidekick Test / Audit / Benchmark — UI capabilities over the ui-agent engine ---------------
def _ui_envelope(mode: str, out: dict) -> int:
    """Print a JSON envelope (schema_version 1) and return the engine exit code."""
    print(json.dumps({"schema_version": 1, "mode": mode,
                      "returncode": out["returncode"], "result": out.get("result")}, indent=2))
    return out["returncode"]


def cmd_test(args) -> int:
    from . import ui
    try:
        out = ui.run_test(args.url, args.goal, args.expect, steps=args.step or None,
                          max_steps=args.max_steps, headed=args.headed,
                          engine=getattr(args, "engine", None), video_dir=getattr(args, "video_dir", None),
                          capture_dir=getattr(args, "capture_dir", None))
    except ui.EngineUnavailable as e:
        _print(f"[warn] {e}" if _console else f"[warn] {e}")
        return 0
    if getattr(args, "json", False):
        return _ui_envelope("test", out)
    _print(out["stdout"].rstrip())
    return out["returncode"]


def cmd_audit(args) -> int:
    from . import ui
    try:
        out = ui.run_audit(url=args.url, service_type=args.type, product=args.product,
                          all_targets=args.all, assert_regressions=args.assert_regressions,
                          video_dir=getattr(args, "video_dir", None),
                          capture_dir=getattr(args, "capture_dir", None))
    except ui.EngineUnavailable as e:
        _print(f"[warn] {e}")
        return 0
    if getattr(args, "json", False):
        return _ui_envelope("audit", out)
    _print(out["stdout"].rstrip())
    if out["stderr"].strip():
        _print(out["stderr"].rstrip())
    return out["returncode"]


def cmd_benchmark(args) -> int:
    from . import ui
    try:
        out = ui.run_benchmark(args.capability, targets=args.target or None)
    except ui.EngineUnavailable as e:
        _print(f"[warn] {e}")
        return 0
    if getattr(args, "json", False):
        return _ui_envelope("benchmark", out)
    _print(out["stdout"].rstrip())
    return out["returncode"]


def cmd_deploy_audit(args) -> int:
    from . import ui
    try:
        out = ui.run_deploy_audit(host=args.host, public_host=args.public_host,
                                  llm_base_url=args.llm_base_url, llm_model=args.llm_model,
                                  strict=args.strict, keep=args.keep,
                                  video_dir=getattr(args, "video_dir", None),
                          capture_dir=getattr(args, "capture_dir", None))
    except ui.EngineUnavailable as e:
        _print(f"[warn] {e}")
        return 0
    if getattr(args, "json", False):
        return _ui_envelope("deploy-audit", out)
    _print(out["stdout"].rstrip())
    if out["stderr"].strip():
        _print(out["stderr"].rstrip())
    return out["returncode"]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sidekick", description="Local coding-agent orchestrator.")
    p.add_argument("--repo", default=".", help="Target repository root (default: cwd)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_agent_opts(sp):
        sp.add_argument("--concurrency", type=int, help="Max parallel agents")
        sp.add_argument("--approval", help="accept_edits_allowlist | bypass | edits_no_bash")
        sp.add_argument("--model", help="Model override (LiteLLM string, or native Claude model)")
        sp.add_argument("--max-subtasks", type=int, default=6, dest="max_subtasks")
        sp.add_argument(
            "--provider",
            help="Backend preset: claude (native CLI) | openai | anthropic | kimi | gemini | "
                 "grok | local-cpu | local-metal | selfhosted | ollama | <raw litellm model>. "
                 "Default: local-cpu.",
        )
        sp.add_argument("--api-base", dest="api_base", help="OpenAI-compatible base URL (local servers)")
        sp.add_argument(
            "--api-key-env", dest="api_key_env", metavar="NAME",
            help="Name of the environment variable holding the API key (overrides the provider key env)",
        )
        sp.add_argument(
            "--api-key-file", dest="api_key_file", metavar="PATH",
            help="File holding the API key; must be readable only by its owner (chmod 600)",
        )
        # Refused with a message: a key value in argv is visible in the process list.
        sp.add_argument("--api-key", dest="api_key_argv", help=argparse.SUPPRESS)
        sp.add_argument("--temperature", type=float, help="Sampling temperature (default: per provider)")
        sp.add_argument(
            "--vscode", dest="vscode", action="store_true", default=None,
            help="Open the live progress doc + changed files in VSCode (default: auto-detect)",
        )
        sp.add_argument(
            "--no-vscode", dest="vscode", action="store_false",
            help="Disable VSCode integration",
        )

    rp = sub.add_parser("run", help="Decompose and run a task")
    rp.add_argument("task", nargs="?", default="", help="High-level task")
    rp.add_argument("--plan-file", help="Run a saved plan JSON instead of planning")
    rp.add_argument("-y", "--yes", action="store_true", help="Skip plan confirmation")
    rp.add_argument(
        "--json", action="store_true", dest="json",
        help="Emit a single JSON envelope on stdout instead of human-friendly "
             "output. Implies --yes. Intended for non-interactive callers — "
             "another Claude Code session, CI, scripted delegation. The "
             "envelope shape is documented in examples/delegate-to-sidekick.SKILL.md "
             "(schema_version 1).",
    )
    rp.add_argument(
        "--notify", action="store_true",
        help="Push run start/progress/result to configured chat channels (Telegram/Slack/"
             "WhatsApp/iMessage). Select a subset with --channels.",
    )
    rp.add_argument(
        "--channels", help="Comma-separated channel subset for --notify (default: all configured)",
    )
    add_agent_opts(rp)
    rp.set_defaults(func=cmd_run)

    gp = sub.add_parser(
        "gateway", help="Receive tasks over chat (Telegram/Slack/WhatsApp/iMessage), run, reply"
    )
    gp.add_argument("--channels", help="Comma-separated channel subset (default: all configured)")
    gp.add_argument("--http-host", default="127.0.0.1", dest="http_host",
                    help="Webhook bind host (loopback by default; put a TLS proxy or tunnel in front for Slack/WhatsApp)")
    gp.add_argument("--http-port", type=int, default=8787, dest="http_port", help="Webhook bind port")
    add_agent_opts(gp)
    gp.set_defaults(func=cmd_gateway)

    rep = sub.add_parser("repl", help="Interactive task loop (auto-launch on VSCode open)")
    rep.add_argument("-y", "--yes", action="store_true", help="Skip plan confirmation per task")
    rep.add_argument("--voice", action="store_true", help="Speak each task instead of typing")
    rep.add_argument("--seconds", type=int, default=None, help="Voice clip length (default 8)")
    add_agent_opts(rep)
    rep.set_defaults(func=cmd_repl)

    from . import provider_cmd
    provider_cmd.add_parser(sub)

    vp = sub.add_parser("voice", help="Speak one coding task and run it")
    vp.add_argument("--seconds", type=int, default=None, help="Recording length (default 8)")
    vp.add_argument("-y", "--yes", action="store_true", help="Skip plan confirmation")
    vp.add_argument(
        "--transcribe-only", dest="transcribe_only", action="store_true",
        help="Just print the transcript; don't run it",
    )
    add_agent_opts(vp)
    vp.set_defaults(func=cmd_voice)

    pp = sub.add_parser("plan", help="Print the subtask plan only")
    pp.add_argument("task", help="High-level task")
    add_agent_opts(pp)
    pp.set_defaults(func=cmd_plan)

    mp = sub.add_parser("metrics", help="Print the objective table")
    mp.set_defaults(func=cmd_metrics)

    stp = sub.add_parser("status", help="Show the last run's state")
    stp.set_defaults(func=cmd_status)

    bp = sub.add_parser("bench", help="Run the seed benchmark")
    bp.add_argument("--concurrency", type=int, default=3)
    bp.add_argument("--keep", action="store_true", help="Keep the scratch bench repo")
    bp.set_defaults(func=cmd_bench)

    # UI product surface (needs the `ui` extra: the ui-agent engine + a browser).
    tp = sub.add_parser("test", help="Goal-based UI test that PROVES the outcome (Sidekick Test)")
    tp.add_argument("url", help="app under test")
    tp.add_argument("goal", help="what a user should be able to do, in plain language")
    tp.add_argument("--expect", required=True,
                    help="deterministic success signal (the agent can't grade itself): "
                         "usable_state:N | selector:CSS | selector_text:CSS=TEXT | url_contains:V")
    tp.add_argument("--step", action="append", default=[], help="explicit sub-step (repeatable)")
    tp.add_argument("--max-steps", type=int, default=25, dest="max_steps")
    tp.add_argument("--headed", action="store_true")
    tp.add_argument("--engine", choices=["browser-use", "playwright"], default=None,
                    help="agentic driver; the video capture needs the playwright engine")
    tp.add_argument("--video-dir", default=None, dest="video_dir", metavar="DIR",
                     help="save a short .webm screen capture of every page the run drives into DIR")
    tp.add_argument("--capture-dir", default=None, dest="capture_dir", metavar="DIR",
                     help="videos (DIR/video) and step screenshots (DIR/screenshots) in one flag")
    tp.add_argument("--json", action="store_true", dest="json", help="emit a JSON envelope (schema_version 1)")
    tp.set_defaults(func=cmd_test)

    ap2 = sub.add_parser("audit", help="Deterministic WCAG / Core Web Vitals / health audit (Sidekick Audit)")
    ap2.add_argument("url", nargs="?", default=None, help="one target URL (omit for --product/--all)")
    ap2.add_argument("--type", default=None, help="service_type for the URL (e.g. Landing/Marketing)")
    ap2.add_argument("--product", default=None, help="a product key from the engine's recipe pack")
    ap2.add_argument("--all", action="store_true", help="audit the whole registered portfolio")
    ap2.add_argument("--assert-regressions", default=None, dest="assert_regressions", metavar="STORE",
                     help="fail if any persisted fixed-signature reappears")
    ap2.add_argument("--json", action="store_true", dest="json", help="emit a JSON envelope (schema_version 1)")
    ap2.add_argument("--video-dir", default=None, dest="video_dir", metavar="DIR",
                     help="save a short .webm screen capture of every page the run drives into DIR")
    ap2.add_argument("--capture-dir", default=None, dest="capture_dir", metavar="DIR",
                     help="videos (DIR/video) and step screenshots (DIR/screenshots) in one flag")
    ap2.set_defaults(func=cmd_audit)

    bmp = sub.add_parser("benchmark", help="Time-to-Capability head-to-head across targets (Sidekick Benchmark)")
    bmp.add_argument("--capability", required=True, help="capability key (e.g. cost_audit)")
    bmp.add_argument("--target", action="append", default=[], help="limit to these targets (repeatable)")
    bmp.add_argument("--json", action="store_true", dest="json", help="emit a JSON envelope (schema_version 1)")
    bmp.set_defaults(func=cmd_benchmark)

    dap = sub.add_parser("deploy-audit",
                         help="Deploy the apps stack per redevops.io/projects (isolated), then audit + journey every surface (Sidekick Deploy-Audit)")
    dap.add_argument("--host", default="proxmox", help="ssh alias or 'local' where docker compose runs")
    dap.add_argument("--public-host", default="192.168.40.105", dest="public_host",
                     help="host/ip a browser uses to reach the stack")
    dap.add_argument("--llm-base-url", default=None, dest="llm_base_url",
                     help="OpenAI-compatible model endpoint (or $STACK_LLM_BASE_URL)")
    dap.add_argument("--llm-model", default="qwen3.8-27b", dest="llm_model")
    dap.add_argument("--strict", action="store_true", help="non-zero exit on any confirmed audit blocker")
    dap.add_argument("--keep", action="store_true", help="leave the ephemeral stack running (debug)")
    dap.add_argument("--json", action="store_true", dest="json", help="emit a JSON envelope (schema_version 1)")
    dap.add_argument("--video-dir", default=None, dest="video_dir", metavar="DIR",
                     help="save a short .webm screen capture of every page the run drives into DIR")
    dap.add_argument("--capture-dir", default=None, dest="capture_dir", metavar="DIR",
                     help="videos (DIR/video) and step screenshots (DIR/screenshots) in one flag")
    dap.set_defaults(func=cmd_deploy_audit)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "run" and not args.task and not args.plan_file:
        _print("error: provide a task or --plan-file")
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
