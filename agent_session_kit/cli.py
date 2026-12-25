"""Unified CLI for agent-session-kit (session pack/restore, archive/search, handoff, convert, doctor)."""

from __future__ import annotations

import argparse
import os
import stat
import subprocess
import sys

from . import __version__
from .adapters import SUPPORTED_AGENTS, SourceRoots, discover_session_files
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
    rows = list_archived_sessions(repo_dir=args.repo, agent=args.agent, limit=args.limit)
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
    ):
        count = len(discover_session_files(agent, roots))
        status = f"OK ({count} transcripts)" if os.path.isdir(path) else "not found"
        print(f"  - {agent:12s} {path} -> {status}")

    repo_dir = os.path.abspath(os.path.expanduser(args.repo))
    print(f"\nArchive repo: {repo_dir}")
    if not os.path.isdir(repo_dir):
        print("  - status: not initialized yet (run `agent-session-kit backup`)")
        return 0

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
    p_pack.add_argument("agent", choices=SUPPORTED_AGENTS)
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

    p_doc = sub.add_parser("doctor", help="Check local session directories and archive hardening.")
    p_doc.add_argument("--repo", default=DEFAULT_ARCHIVE_DIR)
    p_doc.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (BundleError, FileNotFoundError, KeyError, PermissionError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
