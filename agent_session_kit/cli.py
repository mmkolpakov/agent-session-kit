"""Unified CLI for agent-session-kit."""

from __future__ import annotations

import argparse
import json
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
from .audit import (
    AUDIT_CLASSES,
    AUDIT_TIERS,
    AUDIT_VERDICTS,
    DEFAULT_AUDITS_REL,
    DEFAULT_ORACLE_TIMEOUT_S,
    check_audits,
    format_audit_report,
    load_audits,
    prune_legacy_audits,
    record_audit,
    remove_audit,
    resolve_audits_path,
)
from .bundle import BundleError, pack_session, restore_bundle
from .convert import CONVERTIBLE_SOURCES, CONVERTIBLE_TARGETS, convert_session
from .cycle import (
    DEFAULT_CYCLE_PATH,
    ack_cycle,
    format_cycle_status,
    load_cycle_state,
    record_cycle,
    reset_cycle_state,
)
from .hooks import (
    DEFAULT_BRIEF_MAX_CHARS,
    DEFAULT_MAX_CHARS,
    SUPPORTED_HOOK_AGENTS,
    build_subagent_brief,
    collect_mcp_parity,
    install_prompt_hooks,
    run_prompt_hook,
)
from .ledger import (
    DEFAULT_LEDGER_PATH,
    DEFAULT_SCOPE,
    INVARIANT_AUTHORITIES,
    INVARIANT_KINDS,
    SCOPES,
    SOURCES,
    STALE_CACHE_SOURCE,
    SYNTHETIC_SOURCE,
    TIERS,
    WORLD_SCOPE,
    add_entry,
    add_invariant,
    format_rollover_index,
    is_ephemeral_session_dir,
    ledger_counts,
    list_invariants,
    load_ledger,
    refute_entry,
    remove_invariant,
    resolve_default_ledger_path,
)
from .metrics import collect_session_metrics, format_metrics_markdown
from .notice import (
    AUTHORITIES,
    DEFAULT_NAMESPACE,
    DEFAULT_NOTICES_PATH,
    DEFAULT_TTL_HOURS,
    NOTICE_TAGS,
    format_notices_markdown,
    list_notices,
    post_notice,
)


def _cmd_prompt_hook(args: argparse.Namespace) -> int:
    return run_prompt_hook(
        fmt=args.format,
        cwd=args.cwd,
        ledger_path=args.ledger,
        notices_path=args.notices,
        roles_path=args.roles,
        audits_path=args.audits,
        max_chars=args.max_chars,
    )


def _cmd_brief(args: argparse.Namespace) -> int:
    text = build_subagent_brief(
        cwd=args.cwd,
        ledger_path=args.ledger,
        audits_path=args.audits,
        notices_path=args.notices,
        scope=args.scope,
        max_chars=args.max_chars,
        fmt=args.format,
    )
    if text:
        sys.stdout.write(text)
    return 0


def _cmd_pin(args: argparse.Namespace) -> int:
    act = args.pin_cmd
    target_file = resolve_default_ledger_path(os.getcwd(), args.file)
    if act == "add":
        if not args.file and is_ephemeral_session_dir(target_file):
            print(
                f"Warning: pinning to ephemeral session dir {target_file}; "
                "pass --file <repo>/.ai/ledger.json so workspace hooks and subagents inherit this rule.",
                file=sys.stderr,
            )
        rec = add_invariant(
            target_file,
            kind=args.kind,
            rule=args.rule,
            scope=args.scope,
            authority=args.authority,
            reason=args.reason or "",
            invariant_id=args.id,
        )
        if args.json:
            print(json.dumps(rec, indent=2, ensure_ascii=False))
        else:
            sc_tag = f" ({rec['scope']})" if rec["scope"] != "global" else ""
            cl_tag = " [claimed:human->agent]" if rec.get("claimed_authority") == "human" else ""
            print(f"[{rec['kind']}:{rec['authority']}]{sc_tag}{cl_tag} {rec['id']}: {rec['rule']}")
        return 0
    if act == "list":
        invs = list_invariants(
            target_file,
            active_only=not args.all,
            scope=args.scope,
            kind=args.kind,
        )
        if args.json:
            print(json.dumps(invs, indent=2, ensure_ascii=False))
        elif not invs:
            print(f"No pinned invariants in {target_file}.")
        else:
            for inv in invs:
                st = "" if inv.get("active", True) else " [INACTIVE]"
                sc_tag = f" ({inv['scope']})" if inv["scope"] != "global" else ""
                print(f"- {inv['id']} [{inv['kind']}:{inv['authority']}]{sc_tag}{st}: {inv['rule']}")
        return 0
    if act == "remove":
        ok = remove_invariant(target_file, invariant_id=args.id, disable_only=args.disable)
        if not ok:
            print(f"Invariant `{args.id}` not found.", file=sys.stderr)
            return 1
        verb = "Disabled" if args.disable else "Removed"
        print(f"{verb} invariant `{args.id}`.")
        return 0
    raise ValueError(f"Unknown pin subcommand: {act}")


def _cmd_audit(args: argparse.Namespace) -> int:
    cmd = args.audit_cmd
    if cmd == "record":
        raw_inputs: list[str] = []
        for item in args.inputs or []:
            for part in item.split(","):
                if part.strip():
                    raw_inputs.append(part.strip())
        raw_excludes: list[str] = []
        for item in args.exclude or []:
            for part in item.split(","):
                if part.strip():
                    raw_excludes.append(part.strip())
        rec = record_audit(
            args.name,
            raw_inputs,
            root=args.root,
            audits_path=args.file,
            tier=args.tier,
            audit_class=args.audit_class,
            verdict=args.verdict,
            excludes=raw_excludes,
            note=args.note,
            anchor=args.anchor,
            oracle_cmd=args.run_oracle or args.oracle_cmd or "",
            run_oracle=bool(args.run_oracle),
            oracle_timeout_s=args.oracle_timeout,
            oracle_exit=args.oracle_exit,
            oracle_digest=args.oracle_digest or "",
            coverage=args.coverage,
            council_receipt=args.council_receipt or "",
            skip_ledger=args.skip_ledger,
            snapshot_ts=args.snapshot_ts or "",
            max_input_age_hours=args.max_input_age_hours,
            require_oracle=not args.allow_unverified,
        )
        if args.json:
            print(json.dumps(rec, indent=2, ensure_ascii=False))
        else:
            extra = f" [downgraded: {rec['unverified_reason']}]" if rec.get("unverified_reason") else ""
            print(
                f"Recorded T{rec['tier']} audit `{rec['name']}` ({rec['verdict']}, "
                f"{len(rec['files'])} files, id={rec['receipt_id']}){extra}"
            )
        return 0

    if cmd in ("check", "list"):
        results = check_audits(
            root=args.root,
            audits_path=args.file,
            name=getattr(args, "name", None),
            fast_hook=False,
            max_input_age_hours=getattr(args, "max_input_age_hours", None),
        )
        if args.json:
            print(json.dumps(results, indent=2, ensure_ascii=False))
        else:
            print(format_audit_report(results))
        if cmd == "check" and args.strict:
            if not results or any(
                r["status"] != "FRESH" or r["verdict"] != "PASS" or not r.get("oracle_verified") or r.get("issues")
                for r in results
            ):
                return 1
        return 0

    if cmd == "remove":
        removed = remove_audit(args.name, root=args.root, audits_path=args.file, reason=args.reason or "")
        if not removed:
            print(f"Audit `{args.name}` not found.", file=sys.stderr)
            return 1
        print(f"Removed audit `{args.name}` (tombstone recorded).")
        return 0

    if cmd == "prune-legacy":
        pruned = prune_legacy_audits(
            root=args.root,
            audits_path=args.file,
            reason=args.reason or "archived legacy pre-v1.11 receipt",
            dry_run=args.dry_run,
        )
        if args.json:
            print(json.dumps({"dry_run": args.dry_run, "pruned": pruned}, indent=2, ensure_ascii=False))
        elif not pruned:
            print("No LEGACY receipts found.")
        else:
            verb = "Would archive" if args.dry_run else "Archived"
            print(f"{verb} {len(pruned)} LEGACY receipt(s) into tombstones: {', '.join(pruned[:10])}" + ("..." if len(pruned) > 10 else ""))
        return 0

    raise ValueError(f"Unknown audit subcommand: {cmd}")


def _cmd_install_hooks(args: argparse.Namespace) -> int:
    raw_agent = (args.agent or "all").strip().lower()
    is_all = raw_agent == "all"
    agents = SUPPORTED_HOOK_AGENTS if is_all else tuple(a.strip().lower() for a in raw_agent.split(",") if a.strip())
    bad = [a for a in agents if a not in SUPPORTED_HOOK_AGENTS]
    if bad:
        raise ValueError(f"Unsupported hook agent(s): {', '.join(bad)} (expected {', '.join(SUPPORTED_HOOK_AGENTS)} or 'all')")
    results = install_prompt_hooks(
        agents,
        home=args.home,
        askit_bin=args.askit_bin,
        check=args.check,
        dry_run=args.dry_run,
        uninstall=args.uninstall,
        skip_missing=is_all and not args.create_missing,
    )
    drift = 0
    for agent, status, msg in results:
        print(f"[{status:7s}] {agent:8s} {msg}")
        if args.check and status in ("MISSING", "STALE"):
            drift += 1
    return 1 if (args.check and drift) else 0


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


def _cmd_ledger(args: argparse.Namespace) -> int:
    act = args.ledger_cmd
    target_file = resolve_default_ledger_path(os.getcwd(), args.file)
    if act == "add":
        if not args.file and is_ephemeral_session_dir(target_file):
            print(
                f"Warning: writing ledger to ephemeral session dir {target_file}; "
                "pass --file <repo>/.ai/ledger.json so workspace hooks and subagents see it.",
                file=sys.stderr,
            )
        deps = [d.strip() for d in (args.depends_on or "").split(",") if d.strip()]
        entry, invalidated = add_entry(
            target_file,
            claim=args.claim,
            tier=args.tier,
            evidence=args.evidence or "",
            depends_on=deps,
            refuted=args.refuted,
            reason=args.reason or "",
            oracle_hash=args.oracle_hash or "",
            entry_id=args.id,
            source=args.source,
            scope=args.scope,
            strict_blind=args.strict_blind,
        )
        if entry.get("scope") == WORLD_SCOPE and not args.strict_blind:
            if entry.get("oracle_hash"):
                print(
                    f"Warning: world_grounding entry {entry['id']} carries local --oracle-hash; "
                    "candidate test runs belong in author_internal (pass --strict-blind to enforce).",
                    file=sys.stderr,
                )
            elif not entry.get("evidence") and entry.get("status") != "REFUTED":
                print(
                    f"Warning: world_grounding entry {entry['id']} has no external --evidence provenance "
                    "(pass --strict-blind to enforce).",
                    file=sys.stderr,
                )
        if args.json:
            print(json.dumps({"entry": entry, "invalidated": invalidated}, indent=2, ensure_ascii=False))
        else:
            tag = "REFUTED" if entry["status"] == "REFUTED" else entry["tier"]
            if entry.get("source") == SYNTHETIC_SOURCE:
                src_badge = " [SYNTHETIC · NOT EVIDENCE]"
            elif entry.get("source") == STALE_CACHE_SOURCE:
                src_badge = " [STALE-CACHE]"
            else:
                src_badge = ""
            print(f"[{tag}]{src_badge} {entry['id']}: {entry['claim']}")
            if invalidated:
                print(f"  Cascade-invalidated dependents: {', '.join(invalidated)}")
        return 0
    if act == "refute":
        entry, invalidated = refute_entry(
            target_file,
            entry_id=args.id,
            reason=args.reason,
            evidence=args.evidence or "",
            oracle_hash=args.oracle_hash or "",
            source=args.source,
        )
        if args.json:
            print(json.dumps({"entry": entry, "invalidated": invalidated}, indent=2, ensure_ascii=False))
        else:
            print(f"[REFUTED] {entry['id']}: {entry['claim']} (reason: {entry.get('reason', '')})")
            if invalidated:
                print(f"  Cascade-invalidated dependents: {', '.join(invalidated)}")
        return 0
    if act == "index":
        sys.stdout.write(format_rollover_index(target_file, max_facts=args.max_facts, scope=args.scope))
        return 0
    if act == "show":
        data = load_ledger(target_file)
        if args.scope:
            data = dict(data)
            data["entries"] = [
                e for e in (data.get("entries") or [])
                if e.get("scope", DEFAULT_SCOPE) == args.scope
            ]
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            sys.stdout.write(format_rollover_index(target_file, max_facts=100, scope=args.scope))
        return 0
    raise ValueError(f"Unknown ledger command: {act}")


def _cmd_cycle(args: argparse.Namespace) -> int:
    act = args.cycle_cmd
    if act == "record":
        defects = [d.strip() for d in (args.defects or "").split(",") if d.strip()]
        entry = record_cycle(
            args.file,
            artifact_path=args.artifact,
            artifact_hash=args.artifact_hash,
            defects=defects,
            oracle_exit=args.oracle_exit,
            oracle_stderr=args.oracle_stderr or "",
            env_missing=args.env_missing,
            irreversible=args.irreversible,
            contract_path=args.contract,
            note=args.note or "",
        )
        if args.json:
            print(json.dumps(entry, indent=2, ensure_ascii=False))
        else:
            print(
                f"[{entry['decision']}] cycle={entry['cycle']} reason={entry['reason']} "
                f"art={entry['artifact_hash']} defects={len(entry['defects'])} oracle={entry['oracle_exit']}"
            )
        return 0
    if act == "ack":
        entry = ack_cycle(
            args.file,
            actor=args.actor,
            reason=args.reason,
            signature_file=args.signature,
            allowed_signers=args.allowed_signers,
        )
        if args.json:
            print(json.dumps(entry, indent=2, ensure_ascii=False))
        else:
            sig_st = (entry.get("ack") or {}).get("signature", {}).get("status", "unsigned-local")
            print(f"[ACK:{sig_st}] cycle={entry['cycle']} actor={args.actor} reason={args.reason}")
        return 0
    if act == "status":
        if args.json:
            print(json.dumps(load_cycle_state(args.file), indent=2, ensure_ascii=False))
        else:
            sys.stdout.write(format_cycle_status(args.file))
        return 0
    if act == "reset":
        p = reset_cycle_state(args.file)
        print(f"Reset cycle tracker: {p}")
        return 0
    raise ValueError(f"Unknown cycle command: {act}")


def _cmd_notice(args: argparse.Namespace) -> int:
    act = args.notice_cmd
    if act == "post":
        rec = post_notice(
            args.message,
            path=args.file,
            tag=args.tag,
            authority=args.authority,
            namespace=args.namespace,
            ttl_hours=args.ttl_hours,
            source=args.source or "",
            ref=args.ref or "",
            principal=args.principal,
            signature_file=args.signature,
            allowed_signers=args.allowed_signers,
        )
        if args.json:
            print(json.dumps(rec, indent=2, ensure_ascii=False))
        else:
            badge = "UNTRUSTED-PEER" if rec["authority"] == "agent" else (rec.get("signature") or {}).get("status", "human")
            print(f"[{rec['tag'].upper()}:{badge}] [{rec['namespace']}] {rec['id']}: {rec['message']}")
        return 0
    if act == "list":
        if args.json:
            print(
                json.dumps(
                    list_notices(
                        args.file,
                        limit=args.limit,
                        tag=args.tag,
                        namespace=args.namespace,
                        include_external=args.include_external,
                        include_expired=args.include_expired,
                    ),
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            md = format_notices_markdown(
                args.file,
                limit=args.limit,
                tag=args.tag,
                namespace=args.namespace,
                include_external=args.include_external,
            )
            if md:
                sys.stdout.write(md)
            else:
                print(f"No active notices found in {args.file}.")
        return 0
    raise ValueError(f"Unknown notice command: {act}")


def _cmd_metrics(args: argparse.Namespace) -> int:
    report = collect_session_metrics(SourceRoots(), hours=args.hours)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        sys.stdout.write(format_metrics_markdown(report))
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

    parity = collect_mcp_parity()
    if parity["clients"]:
        print("\nCross-client MCP parity (configured enabled servers):")
        for client, srvs in parity["clients"].items():
            label = ", ".join(srvs) if srvs else "(none)"
            print(f"  - {client:12s} ({len(srvs):2d}): {label}")
        if parity["missing_by_client"]:
            print("  Parity gaps (present in another detected client):")
            for client, miss in parity["missing_by_client"].items():
                print(f"    * {client} missing: {', '.join(miss)}")
        elif len(parity["clients"]) >= 2:
            print("  - parity: OK (all detected clients expose the same MCP servers)")

    # Advisory backup timer & workspace anti-gaming hygiene
    if os.path.isdir("/run/systemd/system"):
        en = subprocess.run(
            ["systemctl", "--user", "is-enabled", "agent-session-backup.timer"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()
        ac = subprocess.run(
            ["systemctl", "--user", "is-active", "agent-session-backup.timer"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()
        t_state = f"enabled={en or 'not-installed'}, active={ac or 'inactive'}"
        print(f"\nBackup timer (systemd --user): {t_state}")

    try:
        lp = resolve_default_ledger_path(os.getcwd(), None)
        if lp.is_file():
            lc = ledger_counts(load_ledger(lp))
            if lc.get("unattested_human_claims"):
                print(
                    f"  - ledger advisory ({lp}): {lc['unattested_human_claims']} unattested human-authority claim(s) "
                    "(recorded as agent)"
                )
        _rp, ap = resolve_audits_path(os.getcwd(), None)
        if ap.is_file():
            adata = load_audits(ap)
            unv_cnt = sum(1 for v in (adata.get("audits") or {}).values() if isinstance(v, dict) and v.get("verdict") == "UNVERIFIED")
            tomb_cnt = len(adata.get("tombstones") or [])
            if unv_cnt or tomb_cnt:
                print(f"  - audits advisory ({ap}): UNVERIFIED={unv_cnt}, tombstones={tomb_cnt}")
    except Exception:
        pass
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
    p_ho.add_argument("--ledger", default=None, help="Optional Verified+Refuted ledger JSON to include (filtered to world_grounding in --view blind).")
    p_ho.add_argument("--view", choices=HANDOFF_VIEWS, default="author", help="author (default) or blind (strips author turns; requires world grounding).")
    p_ho.add_argument("--grounding", default=None, help="Optional World / Audience Grounding Pack file to include (redacted + hashed).")
    p_ho.add_argument("--artifact", default=None, help="Optional target artifact file under review (redacted + hashed).")
    p_ho.add_argument("--notices", nargs="?", const=DEFAULT_NOTICES_PATH, default=None, help=f"Include shared cross-session notices (default path: {DEFAULT_NOTICES_PATH}).")
    p_ho.add_argument("--strict-blind", action="store_true", help="Fail closed if --view blind detects structural plane-isolation violations in world_grounding ledger.")
    p_ho.set_defaults(func=_cmd_handoff)

    p_led = sub.add_parser(
        "ledger",
        help="L2: lossless Verified + Refuted fact ledger (PROVEN/TESTED/VERIFIED/REFUTED + depends_on cascade).",
    )
    p_led.add_argument("--file", default=None, help="Ledger JSON path (default: ASKIT_LEDGER_PATH or nearest workspace/git root .ai/ledger.json).")
    led_sub = p_led.add_subparsers(dest="ledger_cmd", required=True)

    p_la = led_sub.add_parser("add", help="Add or upgrade a grounded fact (or REFUTED negative-memory entry).")
    p_la.add_argument("claim", help="Short factual claim or rejected hypothesis.")
    p_la.add_argument("--tier", choices=TIERS, default="VERIFIED")
    p_la.add_argument("--source", choices=SOURCES, default="oracle", help="Provenance: oracle, human, or synthetic_audience (capped at OBSERVED).")
    p_la.add_argument("--scope", choices=SCOPES, default=DEFAULT_SCOPE, help="Context plane: author_internal (default) or world_grounding (shared with blind views).")
    p_la.add_argument("--evidence", default="", help="Command output, exit code, SHA-256, or path:line.")
    p_la.add_argument("--depends-on", default="", help="Comma-separated parent entry IDs.")
    p_la.add_argument("--refuted", action="store_true", help="Record as REFUTED negative memory.")
    p_la.add_argument("--reason", default="", help="Why this claim was refuted.")
    p_la.add_argument("--oracle-hash", default="", help="Optional stderr/output hash for STUCK/dedup detection.")
    p_la.add_argument("--id", default=None, help="Optional explicit entry ID.")
    p_la.add_argument("--strict-blind", action="store_true", help="Enforce external --evidence and reject local --oracle-hash when --scope world_grounding is used.")
    p_la.add_argument("--json", action="store_true")
    p_la.set_defaults(func=_cmd_ledger)

    p_lr = led_sub.add_parser("refute", help="Mark an existing entry REFUTED and cascade-invalidate dependents.")
    p_lr.add_argument("id", help="Entry ID to refute.")
    p_lr.add_argument("--reason", required=True, help="Counterexample or reason for refutation.")
    p_lr.add_argument("--evidence", default="")
    p_lr.add_argument("--oracle-hash", default="")
    p_lr.add_argument("--source", choices=SOURCES, default="oracle", help="Provenance: oracle or human (synthetic_audience is rejected).")
    p_lr.add_argument("--json", action="store_true")
    p_lr.set_defaults(func=_cmd_ledger)

    p_li = led_sub.add_parser("index", help="Emit a 1-line rollover index + pinned PROVEN/TESTED/REFUTED entries.")
    p_li.add_argument("--max-facts", type=int, default=12)
    p_li.add_argument("--scope", choices=SCOPES, default=None, help="Optional filter: author_internal or world_grounding.")
    p_li.set_defaults(func=_cmd_ledger)

    p_ls2 = led_sub.add_parser("show", help="Show the full ledger (Markdown or --json).")
    p_ls2.add_argument("--scope", choices=SCOPES, default=None, help="Optional filter: author_internal or world_grounding.")
    p_ls2.add_argument("--json", action="store_true")
    p_ls2.set_defaults(func=_cmd_ledger)

    p_cy = sub.add_parser(
        "cycle",
        help="L2: data-driven convergence & oscillation tracker (CONTINUE | CONVERGED | EXCEPTION).",
    )
    p_cy.add_argument("--file", default=DEFAULT_CYCLE_PATH, help=f"Cycle state JSON path (default: {DEFAULT_CYCLE_PATH}).")
    cy_sub = p_cy.add_subparsers(dest="cycle_cmd", required=True)

    p_cr = cy_sub.add_parser("record", help="Record an iteration and compute CONTINUE | CONVERGED | EXCEPTION.")
    p_cr.add_argument("--artifact", default=None, help="Path to artifact file to SHA-256 hash.")
    p_cr.add_argument("--artifact-hash", default=None, help="Explicit artifact hash/commit SHA (alternative to --artifact).")
    p_cr.add_argument("--defects", default="", help="Comma-separated open verifiable defect IDs.")
    p_cr.add_argument("--oracle-exit", type=int, default=0, help="Deterministic oracle exit code (0 = pass).")
    p_cr.add_argument("--oracle-stderr", default="", help="Optional oracle stderr snippet for stuck-error and ENV_MISSING detection.")
    p_cr.add_argument("--env-missing", action="store_true", help="Classify failure as ENV_MISSING (skip pointless repair turns when runtime/deps are absent).")
    p_cr.add_argument("--irreversible", action="store_true", help="Flag an irreversible action requiring human GO.")
    p_cr.add_argument("--contract", default=None, help="Optional path to any spec/contract file to SHA-256 pin (Markdown, OpenSpec, Spec Kit, Lean, Inspect).")
    p_cr.add_argument("--note", default="")
    p_cr.add_argument("--json", action="store_true")
    p_cr.set_defaults(func=_cmd_cycle)

    p_ca = cy_sub.add_parser("ack", help="Explicitly acknowledge a sticky EXCEPTION to resume cycles.")
    p_ca.add_argument("--actor", required=True, help="Human actor / principal clearing the exception.")
    p_ca.add_argument("--reason", required=True, help="Why the exception was resolved or approved.")
    p_ca.add_argument("--signature", default=None, help="Optional SSH detached signature (.sig) verified when ASKIT_ALLOWED_SIGNERS is set.")
    p_ca.add_argument("--allowed-signers", default=None, help="Optional allowed_signers file (overrides ASKIT_ALLOWED_SIGNERS).")
    p_ca.add_argument("--json", action="store_true")
    p_ca.set_defaults(func=_cmd_cycle)

    p_cs = cy_sub.add_parser("status", help="Show recent cycle history and current convergence state.")
    p_cs.add_argument("--json", action="store_true")
    p_cs.set_defaults(func=_cmd_cycle)

    p_cx = cy_sub.add_parser("reset", help="Reset cycle state file.")
    p_cx.set_defaults(func=_cmd_cycle)

    p_no = sub.add_parser(
        "notice",
        help="L2: scoped, TTL-bounded cross-session notices with non-expanding authority.",
    )
    p_no.add_argument("--file", default=DEFAULT_NOTICES_PATH, help=f"Shared notices JSON path (default: {DEFAULT_NOTICES_PATH}).")
    no_sub = p_no.add_subparsers(dest="notice_cmd", required=True)

    p_np = no_sub.add_parser("post", help="Post a scoped, deduplicated cross-session notice.")
    p_np.add_argument("message", help="Concise notice text (secrets are automatically redacted).")
    p_np.add_argument("--tag", choices=NOTICE_TAGS, default="observation")
    p_np.add_argument("--authority", choices=AUTHORITIES, default="agent", help="agent (observation/release only) or human (policy/decision allowed).")
    p_np.add_argument("--namespace", default=DEFAULT_NAMESPACE, help=f"Scope namespace (default: {DEFAULT_NAMESPACE}).")
    p_np.add_argument("--ttl-hours", type=float, default=DEFAULT_TTL_HOURS, help=f"Auto-expiry TTL in hours (default: {DEFAULT_TTL_HOURS:g}; finite required for agents).")
    p_np.add_argument("--source", default="", help="Origin repo/session label.")
    p_np.add_argument("--ref", default="", help="Optional commit/release URL or file path.")
    p_np.add_argument("--principal", default=None, help="Human signer identity in allowed_signers (team signing mode).")
    p_np.add_argument("--signature", default=None, help="Optional SSH detached signature (.sig) for team signing mode.")
    p_np.add_argument("--allowed-signers", default=None, help="Optional allowed_signers file (overrides ASKIT_ALLOWED_SIGNERS).")
    p_np.add_argument("--json", action="store_true")
    p_np.set_defaults(func=_cmd_notice)

    p_nl = no_sub.add_parser("list", help="List active (non-expired) cross-session notices.")
    p_nl.add_argument("--limit", type=int, default=10)
    p_nl.add_argument("--tag", choices=NOTICE_TAGS, default=None)
    p_nl.add_argument("--namespace", default=None, help="Filter to a specific namespace.")
    p_nl.add_argument("--include-external", action="store_true", help="Include observation/release notices from other namespaces (never policy/decision).")
    p_nl.add_argument("--include-expired", action="store_true", help="Include TTL-expired notices.")
    p_nl.add_argument("--json", action="store_true")
    p_nl.set_defaults(func=_cmd_notice)

    p_mt = sub.add_parser(
        "metrics",
        help="L2: measure human-turn cadence and micromanagement KPIs across local sessions.",
    )
    p_mt.add_argument("--hours", type=float, default=24.0, help="Lookback window in hours (default: 24).")
    p_mt.add_argument("--json", action="store_true")
    p_mt.set_defaults(func=_cmd_metrics)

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

    p_ph = sub.add_parser(
        "prompt-hook",
        help="Optional UserPromptSubmit hook: emit 1-line ledger/notice/roles reminder (always exits 0).",
    )
    p_ph.add_argument("--format", choices=("claude", "codex", "json", "plain"), default="json")
    p_ph.add_argument("--cwd", default=None, help="Workspace directory (defaults to stdin hook JSON cwd or current dir).")
    p_ph.add_argument("--ledger", default=None, help="Explicit ledger JSON path (default: <cwd>/.ai/ledger.json if present).")
    p_ph.add_argument("--notices", default=None, help="Explicit notices JSON path (default: ASKIT_NOTICES_PATH).")
    p_ph.add_argument("--roles", default=None, help="Explicit abstract roles.json path (default: $AGENT_ROLES_PATH or ~/.config/agent/roles.json if present).")
    p_ph.add_argument("--audits", default=None, help=f"Explicit audits JSON path (default: <cwd>/{DEFAULT_AUDITS_REL} if present).")
    p_ph.add_argument("--max-chars", type=int, default=None, help=f"Max context characters (default: ASKIT_HOOK_MAX_CHARS or {DEFAULT_MAX_CHARS}).")
    p_ph.set_defaults(func=_cmd_prompt_hook)

    p_pin = sub.add_parser(
        "pin",
        help="L2: pin durable NEVER/MUST invariants into .ai/ledger.json for mega-session recency & subagent inheritance.",
    )
    p_pin.add_argument("--file", default=None, help="Ledger JSON path (default: ASKIT_LEDGER_PATH or nearest workspace/git root .ai/ledger.json).")
    pin_sub = p_pin.add_subparsers(dest="pin_cmd", required=True)

    p_pa = pin_sub.add_parser("add", help="Pin or update a NEVER/MUST invariant.")
    p_pa.add_argument("rule", help="Concise invariant rule (secrets are redacted).")
    p_pa.add_argument("--kind", choices=INVARIANT_KINDS, default="NEVER", help="NEVER (prohibition) or MUST (requirement).")
    p_pa.add_argument("--scope", default="global", help="Optional scope tag (default: global).")
    p_pa.add_argument("--authority", choices=INVARIANT_AUTHORITIES, default="agent", help="agent (default, non-expanding), oracle, or human.")
    p_pa.add_argument("--reason", default="", help="Optional short rationale.")
    p_pa.add_argument("--id", default=None, help="Optional explicit invariant ID.")
    p_pa.add_argument("--json", action="store_true")
    p_pa.set_defaults(func=_cmd_pin)

    p_pl = pin_sub.add_parser("list", help="List pinned invariants.")
    p_pl.add_argument("--all", action="store_true", help="Include disabled invariants.")
    p_pl.add_argument("--scope", default=None, help="Filter to global + matching scope.")
    p_pl.add_argument("--kind", choices=INVARIANT_KINDS, default=None)
    p_pl.add_argument("--json", action="store_true")
    p_pl.set_defaults(func=_cmd_pin)

    p_pr = pin_sub.add_parser("remove", help="Remove (or --disable) a pinned invariant by ID.")
    p_pr.add_argument("id", help="Invariant ID (p_...).")
    p_pr.add_argument("--disable", action="store_true", help="Soft-disable instead of deleting.")
    p_pr.set_defaults(func=_cmd_pin)

    p_br = sub.add_parser(
        "brief",
        help="L2: emit a compact subagent inheritance brief (pinned NEVER/MUST + audits + REFUTED + grounded facts).",
    )
    p_br.add_argument("--cwd", default=".", help="Workspace directory (default: current directory).")
    p_br.add_argument("--ledger", default=None, help="Explicit ledger JSON path (default: <cwd>/.ai/ledger.json).")
    p_br.add_argument("--audits", default=None, help=f"Explicit audits JSON path (default: <cwd>/{DEFAULT_AUDITS_REL}).")
    p_br.add_argument("--notices", nargs="?", const=DEFAULT_NOTICES_PATH, default=None, help="Optionally include active shared notices.")
    p_br.add_argument("--scope", default=None, help="Optional invariant scope filter (includes global + scope).")
    p_br.add_argument("--max-chars", type=int, default=None, help=f"Max brief characters (default: ASKIT_BRIEF_MAX_CHARS or {DEFAULT_BRIEF_MAX_CHARS}).")
    p_br.add_argument("--format", choices=("md", "plain", "json"), default="md")
    p_br.set_defaults(func=_cmd_brief)

    p_au = sub.add_parser(
        "audit",
        help="L2: content-addressed multi-file audit freshness receipts (FRESH/STALE) for tiered review pools.",
    )
    p_au.add_argument("--root", default=".", help="Project root directory (default: current directory).")
    p_au.add_argument("--file", default=None, help=f"Audits store JSON path (default: <root>/{DEFAULT_AUDITS_REL}).")
    au_sub = p_au.add_subparsers(dest="audit_cmd", required=True)

    p_ar = au_sub.add_parser("record", help="Record a content-addressed, oracle-bound receipt over files/globs.")
    p_ar.add_argument("name", help="Audit scope name (e.g. blind-matrix, code-audit).")
    p_ar.add_argument(
        "--inputs",
        action="append",
        required=True,
        help="Relative file path or glob pattern (comma-separated or repeatable).",
    )
    p_ar.add_argument("--tier", type=int, choices=AUDIT_TIERS, default=3, help="Verification tier: 1 (deterministic), 2 (diff-scoped), 3 (frozen-RC matrix).")
    p_ar.add_argument("--class", dest="audit_class", choices=AUDIT_CLASSES, default="code", help="Audit class: code (default; rejects md-only inputs), design, or ops.")
    p_ar.add_argument("--verdict", choices=AUDIT_VERDICTS, default="PASS")
    p_ar.add_argument("--exclude", action="append", default=[], help="Extra relative exclude glob(s) (comma-separated or repeatable).")
    p_ar.add_argument("--note", default="", help="Optional short summary note (secrets redacted).")
    p_ar.add_argument("--anchor", default="", help="Optional provenance anchor (e.g. git tag or commit SHA).")
    p_ar.add_argument("--run-oracle", default="", help="Execute deterministic oracle command (shell=False) and bind exit code + output SHA-256.")
    p_ar.add_argument("--oracle-cmd", default="", help="Pre-run oracle command string (pair with --oracle-exit 0 and optional --oracle-digest).")
    p_ar.add_argument("--oracle-exit", type=int, default=None, help="Pre-run oracle exit code (0 = pass; non-zero forces FAIL).")
    p_ar.add_argument("--oracle-digest", default="", help="Pre-run oracle output/log SHA-256 digest.")
    p_ar.add_argument("--oracle-timeout", type=int, default=DEFAULT_ORACLE_TIMEOUT_S, help=f"Timeout in seconds for --run-oracle (default: {DEFAULT_ORACLE_TIMEOUT_S}).")
    p_ar.add_argument("--coverage", action="append", default=[], help="Verified coverage axes (comma-separated or repeatable; required for Tier 3 PASS).")
    p_ar.add_argument("--council-receipt", default="", help="Optional model-council server receipt_id (q_...) to verify quorum & transport.")
    p_ar.add_argument("--skip-ledger", default=None, help="Optional skip-ledger.json path; expired or unowned skips force FAIL.")
    p_ar.add_argument("--snapshot-ts", default="", help="Optional explicit ISO-8601 UTC timestamp of external snapshot/mirror (or 'unknown'; takes priority over file mtime).")
    p_ar.add_argument("--max-input-age-hours", type=float, default=None, help="Optional max snapshot/input age in hours; exceeded or unknown age fails closed to STALE-CACHE / UNVERIFIED.")
    p_ar.add_argument("--allow-unverified", action="store_true", help="Allow PASS without oracle proof (records oracle_verified=false; otherwise downgraded to UNVERIFIED).")
    p_ar.add_argument("--json", action="store_true")
    p_ar.set_defaults(func=_cmd_audit)

    p_ac = au_sub.add_parser("check", help="Re-hash tracked inputs and report FRESH, STALE, STALE-CACHE, LEGACY, or INVALID.")
    p_ac.add_argument("--name", default=None, help="Check a single named audit receipt.")
    p_ac.add_argument("--max-input-age-hours", type=float, default=None, help="Optional max snapshot/input age in hours to enforce at check time.")
    p_ac.add_argument("--strict", action="store_true", help="Exit 1 if any receipt is not verified FRESH+PASS.")
    p_ac.add_argument("--json", action="store_true")
    p_ac.set_defaults(func=_cmd_audit)

    p_al = au_sub.add_parser("list", help="Alias for `audit check` (human-readable freshness table).")
    p_al.add_argument("--json", action="store_true")
    p_al.set_defaults(func=_cmd_audit)

    p_arm = au_sub.add_parser("remove", help="Remove a named audit receipt (records an append-only tombstone).")
    p_arm.add_argument("name", help="Audit name to delete.")
    p_arm.add_argument("--reason", default="", help="Optional reason stored in the tombstone.")
    p_arm.set_defaults(func=_cmd_audit)

    p_apl = au_sub.add_parser("prune-legacy", help="Archive all LEGACY pre-v1.11 receipts into tombstones in one pass.")
    p_apl.add_argument("--reason", default="archived legacy pre-v1.11 receipt", help="Optional tombstone reason.")
    p_apl.add_argument("--dry-run", action="store_true", help="List LEGACY receipts without archiving.")
    p_apl.add_argument("--json", action="store_true")
    p_apl.set_defaults(func=_cmd_audit)

    p_ih = sub.add_parser(
        "install-hooks",
        help="Opt-in idempotent installer for the 1-line UserPromptSubmit hook in Claude Code and Codex CLI.",
    )
    p_ih.add_argument("--agent", default="all", help="claude, codex, comma-separated list, or 'all' (default).")
    p_ih.add_argument("--home", default=None, help="Target home directory (default: ~).")
    p_ih.add_argument("--askit-bin", default=None, help="Explicit path to askit executable.")
    p_ih.add_argument("--create-missing", action="store_true", help="Create missing agent config directories even with --agent all.")
    p_ih.add_argument("--check", action="store_true", help="Report OK/MISSING/STALE/SKIPPED without writing.")
    p_ih.add_argument("--dry-run", action="store_true", help="Preview hook changes without writing files.")
    p_ih.add_argument("--uninstall", action="store_true", help="Remove only askit-managed UserPromptSubmit hooks.")
    p_ih.set_defaults(func=_cmd_install_hooks)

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
