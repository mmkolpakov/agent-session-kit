"""Unified CLI for agent-session-kit (session pack/restore, archive/search, handoff, convert, doctor)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import stat
import subprocess
import sys

from . import __version__
from .adapters import PACKABLE_AGENTS, SUPPORTED_AGENTS, SourceRoots, discover_session_files
from .archive import (
    DEFAULT_ARCHIVE_DIR,
    GIT_ENV,
    HANDOFF_VIEWS,
    build_handoff_markdown,
    list_archived_sessions,
    run_backup,
    search_archived_sessions,
)
from .bundle import BundleError, pack_session, restore_bundle
from .convert import CONVERTIBLE_SOURCES, CONVERTIBLE_TARGETS, convert_session
from .overnight import (
    DEFAULT_DIGEST_FILE,
    DEFAULT_HEARTBEAT_FILE,
    DEFAULT_INBOX_FILE,
    DEFAULT_TASKS_FILE,
    add_inbox_ticket,
    add_task,
    build_live_status,
    build_morning_digest,
    complete_task,
    fail_task,
    get_ready_tasks,
    init_tasks,
    load_inbox,
    load_tasks,
    resolve_inbox_ticket,
    run_sleep_loop,
)


def _cmd_pack(args: argparse.Namespace) -> int:
    roots = SourceRoots()
    res = pack_session(
        agent=args.agent,
        session_ref=args.session,
        out_path=args.out,
        roots=roots,
        source_home=args.source_home,
        source_cwd=args.source_cwd,
        include_artifacts=not args.no_artifacts,
        redact=args.redact,
    )
    print(f"Packed {res.agent} session `{res.session_id}` -> {res.bundle_path}")
    print(f"  Files: {res.files_packed} ({res.total_bytes} bytes), redacted={res.redacted}")
    if not res.redacted:
        print(
            "  Security note: raw bundles may contain secrets from transcripts. "
            "Encrypt before uploading (e.g. `age -p` or `gpg --symmetric`)."
        )
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    res = restore_bundle(
        bundle_path=args.bundle,
        target_dir=args.target_dir,
        target_home=args.target_home,
        target_cwd=args.target_cwd,
        dry_run=args.dry_run,
        force=args.force,
    )
    prefix = "[DRY-RUN] Would restore" if res.dry_run else "Restored"
    print(f"{prefix} {res.agent} session `{res.session_id}` ({len(res.files_restored)} files):")
    for path in res.files_restored:
        print(f"  - {path}")
    if res.remaps_applied:
        print("  Path remaps:")
        for src, dst in res.remaps_applied:
            print(f"    {src} -> {dst}")
    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    summary = run_backup(
        repo_dir=args.repo,
        roots=SourceRoots(),
        push=args.push,
        force=args.force,
        include_artifacts=not args.no_artifacts,
        extra_configs=args.config or [],
    )
    if summary.committed:
        print(f"Committed snapshot: {summary.commit_message}")
    elif summary.commit_message:
        print(summary.commit_message)
    else:
        print(f"No changes ({summary.total_indexed} sessions indexed in {summary.repo_dir}).")
    if args.push:
        print("Pushed to origin/main." if summary.pushed else "Warning: git push skipped or failed.")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    rows = list_archived_sessions(
        repo_dir=args.repo,
        agent=args.agent,
        limit=args.limit,
        include_empty=args.include_empty,
    )
    if not rows:
        print(f"No backed-up sessions found in {args.repo}. Run `agent-session-kit backup` first.")
        return 1
    for r in rows:
        print(f"{r['updated']:20s} | {r['rel']:52s} | {r['title'][:70]}")
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    hits = search_archived_sessions(
        query=args.query, repo_dir=args.repo, agent=args.agent, limit=args.limit
    )
    if not hits:
        print(f"No matches for {args.query!r}.")
        return 0
    for h in hits:
        print(f"- {h['rel']}\n  {h['title']}\n  > {h['snippet']}")
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    blind_warnings: list[str] = []
    _src, md = build_handoff_markdown(
        agent=args.agent,
        session_query=args.session,
        repo_dir=args.repo,
        turns=args.turns,
        refresh=not args.no_refresh,
        roots=SourceRoots(),
        ledger_path=args.ledger,
        view=args.view,
        grounding_path=args.grounding,
        artifact_path=args.artifact,
        notices_path=args.notices,
        strict_blind=args.strict_blind,
        blind_warnings=blind_warnings,
    )
    for w in blind_warnings:
        print(
            f"Warning: structural plane-isolation issue in blind world grounding: {w} "
            "(pass --strict-blind to reject).",
            file=sys.stderr,
        )
    if args.out == "-":
        sys.stdout.write(md)
    else:
        out_path = os.path.abspath(os.path.expanduser(args.out))
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(md)
        print(f"Wrote handoff brief ({len(md)} chars) to {out_path}")
    return 0


def _cmd_convert(args: argparse.Namespace) -> int:
    report = convert_session(
        source_agent=args.source_agent,
        target_agent=args.target_agent,
        input_path=args.input,
        output_path=args.out,
        redact=args.redact,
        max_turns=args.max_turns,
        model_provider=args.model_provider,
        target_cwd=args.target_cwd,
        install=args.install,
        target_home=args.target_home,
        force=args.force,
    )
    print(
        f"[EXPERIMENTAL] Converted {report.source_agent} -> {report.target_agent}: "
        f"{report.turns_converted} turns written to {report.output_path}"
    )
    if report.installed_path and report.installed_path != report.output_path:
        print(f"  Installed: {report.installed_path}")
    if report.session_id:
        print(f"  Session ID: {report.session_id}")
    if report.resume_hint:
        print(f"  Resume: {report.resume_hint}")
    if report.dropped_items:
        print("  Dropped non-portable items:")
        for kind, count in sorted(report.dropped_items.items()):
            print(f"    - {kind}: {count}")
    else:
        print("  Dropped non-portable items: none")
    for w in report.warnings:
        print(f"  Note: {w}")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    roots = SourceRoots()
    print(f"agent-session-kit {__version__}")
    print("\nLocal agent session roots:")
    for agent, path in (
        ("antigravity", roots.antigravity_dir),
        ("codex", roots.codex_dir),
        ("claude", roots.claude_dir),
        ("qwen", roots.qwen_dir),
        ("gigacode", roots.gigacode_dir),
        ("opencode", roots.opencode_db),
    ):
        exists = os.path.isfile(path) if agent == "opencode" else os.path.isdir(path)
        count = len(discover_session_files(agent, roots)) if exists else 0
        unit = "sessions" if agent == "opencode" else "transcripts"
        status = f"OK ({count} {unit})" if exists else "not found"
        print(f"  - {agent:12s} {path} -> {status}")

    repo_dir = os.path.abspath(os.path.expanduser(args.repo))
    print(f"\nArchive repo: {repo_dir}")
    if not os.path.isdir(repo_dir):
        print("  - status: not initialized yet (run `agent-session-kit backup`)")
    else:
        mode = stat.S_IMODE(os.stat(repo_dir).st_mode)
        perm_ok = "OK" if mode == 0o700 else f"WARN (expected 0700, got {oct(mode)})"
        print(f"  - permissions: {oct(mode)} -> {perm_ok}")

        hook = os.path.join(repo_dir, ".git", "hooks", "pre-commit")
        if os.environ.get("ASKIT_NO_GIT_HOOK", "").strip().lower() in ("1", "true", "yes"):
            print("  - pre-commit secret hook: DISABLED (ASKIT_NO_GIT_HOOK=1)")
        else:
            hook_ok = os.path.isfile(hook) and os.access(hook, os.X_OK)
            print(f"  - pre-commit secret hook: {'OK' if hook_ok else 'MISSING'}")

        if os.path.isdir(os.path.join(repo_dir, ".git")):
            remotes = subprocess.run(
                ["git", "-C", repo_dir, "remote"],
                env=GIT_ENV,
                capture_output=True,
                text=True,
                check=False,
            ).stdout.split()
            print(f"  - git remotes: {', '.join(remotes) if remotes else 'none (local only)'}")

    if os.path.isdir("/run/systemd/system"):
        en = subprocess.run(
            ["systemctl", "--user", "is-enabled", "agent-session-backup.timer"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        ac = subprocess.run(
            ["systemctl", "--user", "is-active", "agent-session-backup.timer"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        t_state = f"enabled={en or 'not-installed'}, active={ac or 'inactive'}"
        print(f"\nBackup timer (systemd --user): {t_state}")

    # Check Claude / Cursor hook configs for invalid JSON, removed askit prompt-hook, or missing executables
    hook_issues = check_client_hooks()
    if hook_issues:
        print("\nClient hook warnings:")
        for w in hook_issues:
            print(f"  - [WARN] {w}")
        if getattr(args, "strict", False):
            return 1
    else:
        print("\nClient hooks: OK (no broken or removed askit hooks detected)")

    return 0


_SHELL_META_RE = re.compile(r"[|&;<>()`*?\n]")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HOOK_WRAPPERS = frozenset({"env", "bash", "sh", "zsh", "fish", "exec", "command", "nohup", "timeout", "nice"})


def _check_hook_executable(cmd: str, home_base: str) -> str | None:
    """Check explicit absolute/home executable paths in a hook command; skip ambiguous shell forms."""
    if not cmd or _SHELL_META_RE.search(cmd):
        return None
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return None
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return None
    exe = tokens[idx]
    if exe in _HOOK_WRAPPERS:
        return None
    if exe.startswith("~/"):
        resolved = os.path.join(home_base, exe[2:])
    elif exe.startswith("$HOME/"):
        resolved = os.path.join(home_base, exe[6:])
    elif exe.startswith("${HOME}/"):
        resolved = os.path.join(home_base, exe[8:])
    elif exe.startswith("/"):
        resolved = exe
    else:
        # Skip relative paths (project-cwd dependent) and bare names (PATH/nvm/GUI dependent)
        return None
    if "$" in resolved:
        return None
    if not os.path.isfile(resolved):
        return f"hook executable not found ({resolved})"
    if not os.access(resolved, os.X_OK):
        return f"hook executable is not executable ({resolved}; chmod +x or fix path)"
    return None


def _extract_hook_commands(node: object) -> list[str]:
    """Recursively extract active `command` strings from JSON hook definitions."""
    cmds: list[str] = []
    if isinstance(node, dict):
        cmd = node.get("command")
        if isinstance(cmd, str) and cmd.strip():
            cmds.append(cmd.strip())
        for k, v in node.items():
            if k != "command":
                cmds.extend(_extract_hook_commands(v))
    elif isinstance(node, list):
        for item in node:
            cmds.extend(_extract_hook_commands(item))
    return cmds


def check_client_hooks(home: str | None = None) -> list[str]:
    """Parse ~/.claude/settings.json and ~/.cursor/hooks.json for broken or removed hook commands."""
    base = os.path.expanduser(home or "~")
    warnings: list[str] = []
    seen: set[tuple[str, str]] = set()
    for rel in (".claude/settings.json", ".cursor/hooks.json"):
        p = os.path.join(base, rel)
        if not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8") as fh:
                doc = json.load(fh)
        except OSError:
            continue
        except json.JSONDecodeError as exc:
            warnings.append(f"{p} contains invalid JSON ({exc})")
            continue
        if not isinstance(doc, dict):
            continue
        hooks_root = doc.get("hooks") if "hooks" in doc else doc
        for cmd in _extract_hook_commands(hooks_root):
            key = (p, cmd)
            if key in seen:
                continue
            seen.add(key)
            if "prompt-hook" in cmd and ("askit" in cmd or "agent-session-kit" in cmd):
                warnings.append(
                    f"{p} references removed `askit prompt-hook` ({cmd!r}); remove this hook entry "
                    "(or migrate hooks to `aek hook` / native client settings)."
                )
                continue
            exe_err = _check_hook_executable(cmd, base)
            if exe_err:
                warnings.append(f"{p}: {exe_err} (command={cmd!r})")
    return warnings


def _cmd_tasks_init(args: argparse.Namespace) -> int:
    data = init_tasks(args.file, budget_usd=args.budget_usd, force=args.force)
    print(f"Initialized task ledger {args.file} (budget=${data['budget_usd']:.2f}, tasks={len(data['tasks'])})")
    return 0


def _cmd_tasks_add(args: argparse.Namespace) -> int:
    entry = add_task(
        args.file,
        task_id=args.id,
        title=args.title,
        goal=args.goal,
        oracle_cmd=args.oracle_cmd,
        depends_on=args.depends_on,
        max_attempts=args.max_attempts,
        budget_usd=args.budget_usd,
    )
    print(f"Added task `{entry['id']}` ({entry['title']})")
    return 0


def _cmd_tasks_ready(args: argparse.Namespace) -> int:
    ready = get_ready_tasks(load_tasks(args.file))
    if args.json:
        print(json.dumps(ready, indent=2, ensure_ascii=False))
    elif not ready:
        print("No ready tasks.")
    else:
        for t in ready:
            print(f"{t['id']}\t{t['title']}\tattempts={t['attempts']}/{t['max_attempts']}")
    return 0


def _cmd_tasks_complete(args: argparse.Namespace) -> int:
    t = complete_task(
        args.file,
        args.task_id,
        receipt_path=args.receipt,
        diff_ref=args.diff_ref,
        spent_usd=args.spent_usd,
        allow_no_oracle=args.allow_no_oracle,
    )
    print(f"Completed task `{t['id']}` (status={t['status']})")
    return 0


def _cmd_tasks_fail(args: argparse.Namespace) -> int:
    t, ticket = fail_task(
        args.file,
        args.task_id,
        reason=args.reason,
        inbox_path=args.inbox,
        spent_usd=args.spent_usd,
        diff_ref=args.diff_ref,
    )
    extra = f" -> escalated {ticket['ticket_id']}" if ticket else ""
    print(f"Failed task `{t['id']}` ({t['attempts']}/{t['max_attempts']}, status={t['status']}){extra}")
    return 0


def _cmd_inbox_add(args: argparse.Namespace) -> int:
    tk = add_inbox_ticket(
        args.inbox,
        task_id=args.task,
        question=args.question,
        options=args.option,
        default_option=args.default,
        diff_ref=args.diff_ref,
    )
    print(f"Queued escalation ticket `{tk['ticket_id']}` for task `{tk['task_id']}`")
    return 0


def _cmd_inbox_list(args: argparse.Namespace) -> int:
    items = load_inbox(args.inbox)
    if args.open:
        items = [i for i in items if i.get("status") == "open"]
    if args.json:
        print(json.dumps(items, indent=2, ensure_ascii=False))
    elif not items:
        print("Inbox empty.")
    else:
        for i in items:
            print(f"{i['ticket_id']}\t{i['status']}\t{i['task_id']}\t{i['question']}")
    return 0


def _cmd_inbox_resolve(args: argparse.Namespace) -> int:
    tk = resolve_inbox_ticket(
        args.inbox,
        args.ticket_id,
        args.choice,
        tasks_path=args.tasks,
        action=args.action,
    )
    print(f"Resolved `{tk['ticket_id']}` -> {tk['choice']} (action={tk.get('action', 'none')})")
    return 0


def _cmd_digest(args: argparse.Namespace) -> int:
    md, summary = build_morning_digest(args.tasks, args.inbox)
    if args.out:
        out_p = os.path.expanduser(args.out)
        os.makedirs(os.path.dirname(os.path.abspath(out_p)), exist_ok=True)
        with open(out_p, "w", encoding="utf-8") as fh:
            fh.write(md)
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print(md, end="")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    md, summary = build_live_status(args.tasks, args.inbox, args.heartbeat)
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print(md, end="")
    return 0


def _cmd_sleep_loop(args: argparse.Namespace) -> int:
    summary = run_sleep_loop(
        tasks_path=args.tasks,
        inbox_path=args.inbox,
        digest_path=args.digest,
        heartbeat_path=args.heartbeat,
        worker_cmd=args.worker_cmd,
        cwd=args.cwd,
        max_waves=args.max_waves,
        budget_usd=args.budget_usd,
        stop_file=args.stop_file,
        wave_timeout_s=args.wave_timeout,
        oracle_timeout_s=args.oracle_timeout,
        retry_backoff_s=args.retry_backoff_s,
        max_transient_retries=args.max_transient_retries,
    )
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print(
            f"sleep-loop stopped ({summary['stop_reason']}): waves={summary['waves_run']} "
            f"done={summary['done']}/{summary['total']} blocked={summary['blocked']} "
            f"transient_retries={summary.get('transient_retries', 0)} digest={summary['digest_path']}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-session-kit",
        description="Pack, restore, archive, hand off, and convert coding-agent sessions.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pack = sub.add_parser(
        "pack", help="L1: pack a native session into a verified .tar.gz bundle for another machine."
    )
    p_pack.add_argument("agent", choices=PACKABLE_AGENTS)
    p_pack.add_argument("session", help="Session file/dir path, ID substring, or 'latest'.")
    p_pack.add_argument("--out", required=True, help="Output .tar.gz bundle path.")
    p_pack.add_argument("--source-home", default=None, help="Override recorded source $HOME.")
    p_pack.add_argument("--source-cwd", default=None, help="Override recorded source workspace cwd.")
    p_pack.add_argument(
        "--no-artifacts",
        action="store_true",
        help="Skip Antigravity top-level .md artifacts when packing.",
    )
    p_pack.add_argument(
        "--redact",
        action="store_true",
        help="Redact secret patterns inside text files (may alter raw resume state).",
    )
    p_pack.set_defaults(func=_cmd_pack)

    p_rest = sub.add_parser(
        "restore",
        help="L1: verify manifest/sha256 and restore a .tar.gz session bundle.",
    )
    p_rest.add_argument("bundle", help="Path to .tar.gz bundle created by `pack`.")
    p_rest.add_argument("--target-dir", default=None, help="Explicit directory to restore into.")
    p_rest.add_argument("--target-home", default=None, help="Target $HOME for default path & remap.")
    p_rest.add_argument("--target-cwd", default=None, help="Target workspace path for remap.")
    p_rest.add_argument("--dry-run", action="store_true", help="Verify and preview without writing.")
    p_rest.add_argument("--force", action="store_true", help="Allow overwriting existing files.")
    p_rest.set_defaults(func=_cmd_restore)

    p_bak = sub.add_parser(
        "backup", help="L2: incrementally archive redacted Markdown digests into a local Git repo."
    )
    p_bak.add_argument("--repo", default=DEFAULT_ARCHIVE_DIR, help="Local Git archive directory.")
    p_bak.add_argument("--push", action="store_true", help="Push to git remote 'origin' if set.")
    p_bak.add_argument("--force", action="store_true", help="Re-export ignoring mtime cache.")
    p_bak.add_argument("--no-artifacts", action="store_true", help="Skip Antigravity .md artifacts.")
    p_bak.add_argument(
        "--config",
        action="append",
        default=[],
        help="Optional config file to redact and copy into configs/ (repeatable).",
    )
    p_bak.set_defaults(func=_cmd_backup)

    p_ls = sub.add_parser("list", help="L2: list recent backed-up sessions.")
    p_ls.add_argument("--repo", default=DEFAULT_ARCHIVE_DIR)
    p_ls.add_argument("--agent", choices=SUPPORTED_AGENTS, default=None)
    p_ls.add_argument("--limit", type=int, default=20)
    p_ls.add_argument(
        "--include-empty",
        action="store_true",
        help="Include empty/subagent sessions titled '(no user text)'.",
    )
    p_ls.set_defaults(func=_cmd_list)

    p_sr = sub.add_parser("search", help="L2: search backed-up session digests.")
    p_sr.add_argument("query")
    p_sr.add_argument("--repo", default=DEFAULT_ARCHIVE_DIR)
    p_sr.add_argument("--agent", choices=SUPPORTED_AGENTS, default=None)
    p_sr.add_argument("--limit", type=int, default=15)
    p_sr.set_defaults(func=_cmd_search)

    p_ho = sub.add_parser("handoff", help="L2: export an author handoff or a blind review pack.")
    p_ho.add_argument("agent", nargs="?", choices=SUPPORTED_AGENTS, default=None, help="Agent name (required for --view author).")
    p_ho.add_argument("session", nargs="?", default="latest", help="Session ID substring or 'latest'.")
    p_ho.add_argument("--repo", default=DEFAULT_ARCHIVE_DIR)
    p_ho.add_argument("--turns", type=int, default=10, help="Number of recent turns (default 10; ignored in --view blind).")
    p_ho.add_argument("--out", default=".ai/handoff/current.md", help="Output path or '-' for stdout.")
    p_ho.add_argument("--no-refresh", action="store_true", help="Skip running backup before export.")
    p_ho.add_argument("--ledger", default=None, help="Optional external `aek` ledger JSON to include (filtered to world_grounding in --view blind).")
    p_ho.add_argument("--view", choices=HANDOFF_VIEWS, default="author", help="author (default) or blind (strips author turns; requires world grounding).")
    p_ho.add_argument("--grounding", default=None, help="Optional World / Audience Grounding Pack file to include (redacted + hashed).")
    p_ho.add_argument("--artifact", default=None, help="Optional target artifact file under review (redacted + hashed).")
    p_ho.add_argument("--notices", default=None, help="Optional external `aek` notices JSON path to include in --view author.")
    p_ho.add_argument("--strict-blind", action="store_true", help="Fail closed if --view blind detects structural plane-isolation violations in world_grounding ledger.")
    p_ho.set_defaults(func=_cmd_handoff)

    p_cv = sub.add_parser(
        "convert",
        help="L3 (EXPERIMENTAL): best-effort JSONL conversion (antigravity/codex/claude/qwen/gigacode -> codex/claude/qwen/gigacode).",
    )
    p_cv.add_argument("source_agent", choices=CONVERTIBLE_SOURCES)
    p_cv.add_argument("target_agent", choices=CONVERTIBLE_TARGETS)
    p_cv.add_argument("input", help="Source JSONL transcript file.")
    p_cv.add_argument("--out", default=None, help="Output JSONL path (optional when --install is set).")
    p_cv.add_argument("--install", action="store_true", help="Install converted JSONL directly into target agent session root.")
    p_cv.add_argument("--target-cwd", default=None, help="Override workspace cwd in converted transcript and install path.")
    p_cv.add_argument("--target-home", default=None, help="Target $HOME for --install (default: ~).")
    p_cv.add_argument("--force", action="store_true", help="Allow --install to overwrite an existing file.")
    p_cv.add_argument("--redact", action="store_true", help="Redact secrets during conversion.")
    p_cv.add_argument("--max-turns", type=int, default=None, help="Keep only the last N text turns.")
    p_cv.add_argument(
        "--model-provider",
        default=None,
        help="Optional Codex session_meta model_provider (defaults to $AGENT_MODEL_PROVIDER or omitted).",
    )
    p_cv.set_defaults(func=_cmd_convert)

    p_doc = sub.add_parser("doctor", help="Check local session directories, archive hardening, and client hook configs.")
    p_doc.add_argument("--repo", default=DEFAULT_ARCHIVE_DIR)
    p_doc.add_argument("--strict", action="store_true", help="Exit 1 if client hook diagnostics report invalid JSON or broken/removed hooks.")
    p_doc.set_defaults(func=_cmd_doctor)

    # tasks (JSON DAG feature ledger)
    p_tk = sub.add_parser("tasks", help="Sleep-safe JSON task DAG ledger (ready queue, Default-FAIL completion, auto-escalation).")
    tk_sub = p_tk.add_subparsers(dest="tasks_cmd", required=True)

    p_ti = tk_sub.add_parser("init", help="Initialize a tasks.json ledger with a hard budget cap.")
    p_ti.add_argument("--file", default=DEFAULT_TASKS_FILE)
    p_ti.add_argument("--budget-usd", type=float, default=5.0)
    p_ti.add_argument("--force", action="store_true")
    p_ti.set_defaults(func=_cmd_tasks_init)

    p_ta = tk_sub.add_parser("add", help="Add a task with goal, oracle command, and optional DAG dependencies.")
    p_ta.add_argument("--file", default=DEFAULT_TASKS_FILE)
    p_ta.add_argument("--id", required=True)
    p_ta.add_argument("--title", required=True)
    p_ta.add_argument("--goal", required=True)
    p_ta.add_argument("--oracle-cmd", default="")
    p_ta.add_argument("--depends-on", action="append", default=[])
    p_ta.add_argument("--max-attempts", type=int, default=3)
    p_ta.add_argument("--budget-usd", type=float, default=None)
    p_ta.set_defaults(func=_cmd_tasks_add)

    p_tr = tk_sub.add_parser("ready", help="List unblocked pending tasks ready for fresh-context execution.")
    p_tr.add_argument("--file", default=DEFAULT_TASKS_FILE)
    p_tr.add_argument("--json", action="store_true")
    p_tr.set_defaults(func=_cmd_tasks_ready)

    p_tc = tk_sub.add_parser("complete", help="Mark a task done under Default-FAIL (requires passing receipt when oracle_cmd is set).")
    p_tc.add_argument("task_id")
    p_tc.add_argument("--file", default=DEFAULT_TASKS_FILE)
    p_tc.add_argument("--receipt", default=None)
    p_tc.add_argument("--diff-ref", default=None)
    p_tc.add_argument("--spent-usd", type=float, default=0.0)
    p_tc.add_argument("--allow-no-oracle", action="store_true")
    p_tc.set_defaults(func=_cmd_tasks_complete)

    p_tf = tk_sub.add_parser("fail", help="Record a failed attempt; auto-escalates to inbox.jsonl at max_attempts.")
    p_tf.add_argument("task_id")
    p_tf.add_argument("--file", default=DEFAULT_TASKS_FILE)
    p_tf.add_argument("--inbox", default=DEFAULT_INBOX_FILE)
    p_tf.add_argument("--reason", required=True)
    p_tf.add_argument("--diff-ref", default=None)
    p_tf.add_argument("--spent-usd", type=float, default=0.0)
    p_tf.set_defaults(func=_cmd_tasks_fail)

    # inbox (non-blocking async escalation queue)
    p_in = sub.add_parser("inbox", help="Non-blocking async escalation inbox (2-3 concrete options + safe default).")
    in_sub = p_in.add_subparsers(dest="inbox_cmd", required=True)

    p_ia = in_sub.add_parser("add", help="Append an escalation ticket without blocking execution.")
    p_ia.add_argument("--inbox", default=DEFAULT_INBOX_FILE)
    p_ia.add_argument("--task", required=True)
    p_ia.add_argument("--question", required=True)
    p_ia.add_argument("--option", action="append", required=True)
    p_ia.add_argument("--default", default="")
    p_ia.add_argument("--diff-ref", default=None)
    p_ia.set_defaults(func=_cmd_inbox_add)

    p_il = in_sub.add_parser("list", help="List inbox tickets.")
    p_il.add_argument("--inbox", default=DEFAULT_INBOX_FILE)
    p_il.add_argument("--open", action="store_true")
    p_il.add_argument("--json", action="store_true")
    p_il.set_defaults(func=_cmd_inbox_list)

    p_ir = in_sub.add_parser("resolve", help="Resolve an escalation ticket with a chosen option.")
    p_ir.add_argument("ticket_id")
    p_ir.add_argument("--inbox", default=DEFAULT_INBOX_FILE)
    p_ir.add_argument("--tasks", default=DEFAULT_TASKS_FILE, help="Optional tasks.json to update according to --action.")
    p_ir.add_argument("--choice", required=True)
    p_ir.add_argument(
        "--action",
        choices=("auto", "retry", "skip", "none"),
        default="auto",
        help="Explicit task state transition (default: auto infers retry/skip from choice prefix; pass retry|skip|none for locale-independent choices).",
    )
    p_ir.set_defaults(func=_cmd_inbox_resolve)

    # digest (1-screen 07:00 morning summary)
    p_dg = sub.add_parser("digest", help="Generate a 1-screen morning digest from tasks.json and inbox.jsonl.")
    p_dg.add_argument("--tasks", default=DEFAULT_TASKS_FILE)
    p_dg.add_argument("--inbox", default=DEFAULT_INBOX_FILE)
    p_dg.add_argument("--out", default=None)
    p_dg.add_argument("--json", action="store_true")
    p_dg.set_defaults(func=_cmd_digest)

    # status (1-screen live runner, queue & velocity board)
    p_st = sub.add_parser("status", help="Show 1-screen live runner status, wave velocity, queue counts, budget, and open decisions.")
    p_st.add_argument("--tasks", default=DEFAULT_TASKS_FILE)
    p_st.add_argument("--inbox", default=DEFAULT_INBOX_FILE)
    p_st.add_argument("--heartbeat", default=DEFAULT_HEARTBEAT_FILE)
    p_st.add_argument("--json", action="store_true")
    p_st.set_defaults(func=_cmd_status)

    # sleep-loop (vendor-agnostic fresh-context outer loop)
    p_sl = sub.add_parser("sleep-loop", help="Run a fresh-context unattended outer loop over tasks.json with heartbeat status, transient network auto-resume, hard budget pause & Default-FAIL.")
    p_sl.add_argument("--tasks", default=DEFAULT_TASKS_FILE)
    p_sl.add_argument("--inbox", default=DEFAULT_INBOX_FILE)
    p_sl.add_argument("--digest", default=DEFAULT_DIGEST_FILE)
    p_sl.add_argument("--heartbeat", default=DEFAULT_HEARTBEAT_FILE)
    p_sl.add_argument("--worker-cmd", required=True, help="Shell command run in a fresh process per wave (reads ASKIT_TASK_* env vars).")
    p_sl.add_argument("--cwd", default=".")
    p_sl.add_argument("--max-waves", type=int, default=10)
    p_sl.add_argument("--budget-usd", type=float, default=None)
    p_sl.add_argument("--stop-file", default=".ai/STOP")
    p_sl.add_argument("--wave-timeout", type=int, default=600)
    p_sl.add_argument("--oracle-timeout", type=int, default=180)
    p_sl.add_argument("--retry-backoff-s", type=float, default=15.0, help="Seconds to wait before auto-retrying a transient network/5xx worker failure (0 disables delay).")
    p_sl.add_argument("--max-transient-retries", type=int, default=3, help="Max transient network auto-retries per task without burning attempts (0 disables).")
    p_sl.add_argument("--json", action="store_true")
    p_sl.set_defaults(func=_cmd_sleep_loop)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (BundleError, FileNotFoundError, KeyError, PermissionError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
