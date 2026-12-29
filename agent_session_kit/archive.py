"""Level 2 portability: redacted local Git archive, search, and cross-agent handoff."""

from __future__ import annotations

import datetime as dt
import fcntl
import glob
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any

from .adapters import (
    SUPPORTED_AGENTS,
    SessionIR,
    SourceRoots,
    clean_title,
    discover_opencode_sessions,
    discover_session_files,
    parse_opencode_session,
    parse_session,
)
from .redact import install_pre_commit_hook, redact_text

DEFAULT_ARCHIVE_DIR = os.path.expanduser(
    os.environ.get("ASKIT_ARCHIVE_DIR")
    or os.environ.get("AI_SESSIONS_BACKUP_DIR", "~/.local/share/ai-sessions-backup")
)
GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


@dataclass
class BackupSummary:
    repo_dir: str
    total_indexed: int
    exported_sessions: int
    exported_artifacts: int
    committed: bool
    pushed: bool
    commit_message: str = ""


_SAFE_SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def _safe_digest_relpath(repo_dir: str, agent: str, month: str, session_id: str) -> tuple[str, str]:
    """Return `(rel, abs_out_path)` guaranteed to stay inside `repo_dir/sessions/<agent>/`."""
    safe_month = month if _SAFE_MONTH_RE.match(month or "") else "unknown"
    if _SAFE_SID_RE.match(session_id or "") and session_id not in (".", ".."):
        safe_sid = session_id
    else:
        base = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(session_id or "session")).strip("._") or "session"
        digest = hashlib.sha256((session_id or "").encode("utf-8", errors="replace")).hexdigest()[:12]
        safe_sid = f"{base[:48]}_{digest}"
    rel = os.path.join("sessions", agent, safe_month, f"{safe_sid}.md")
    repo_abs = os.path.abspath(repo_dir)
    out_abs = os.path.abspath(os.path.join(repo_abs, rel))
    if os.path.commonpath([repo_abs, out_abs]) != repo_abs:
        raise ValueError(f"Refusing to write session digest outside archive root: {out_abs!r}")
    return rel, out_abs


def _clip(text: str, max_chars: int = 3000) -> str:
    text = text.strip()
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "\n\n...[truncated]..."


def render_digest(ir: SessionIR, max_turns: int = 60, max_turn_chars: int = 3000) -> str:
    """Render a compact, secret-redacted Markdown digest from canonical SessionIR."""
    first_user = next((t.text for t in ir.turns if t.role == "user"), "(no user text)")
    title = redact_text(clean_title(first_user))
    lines = [
        f"# [{ir.agent}] {title}",
        "",
        f"- **ID:** `{ir.session_id}`",
        f"- **Updated:** {ir.updated_utc}",
    ]
    if ir.model:
        lines.append(f"- **Model:** `{ir.model}`")
    if ir.cwd:
        lines.append(f"- **Workspace:** `{ir.cwd}`")
    if ir.git_branch:
        lines.append(f"- **Git branch:** `{ir.git_branch}`")
    lines.append(f"- **Turns:** {len(ir.turns)}")
    lines.append("")

    shown = ir.turns[-max_turns:] if max_turns > 0 else ir.turns
    if len(ir.turns) > len(shown):
        lines.append(f"*(Showing last {len(shown)} of {len(ir.turns)} turns)*\n")
    for idx, turn in enumerate(shown, 1):
        role_label = "User" if turn.role == "user" else "Assistant"
        lines.append(f"## {idx}. {role_label}")
        lines.append("")
        lines.append(redact_text(_clip(turn.text, max_turn_chars)))
        lines.append("")
    return "\n".join(lines)


def ensure_archive_repo(repo_dir: str) -> None:
    """Create and harden (`0700`, `.gitignore`, `pre-commit` hook) the local Git archive."""
    os.makedirs(repo_dir, exist_ok=True)
    os.chmod(repo_dir, 0o700)
    gitignore = os.path.join(repo_dir, ".gitignore")
    if not os.path.isfile(gitignore):
        with open(gitignore, "w", encoding="utf-8") as fh:
            fh.write(
                "_state.json\n.backup.lock\n*.env\n*secret*\n*token*\n"
                "*.db\n*.db-wal\n*.db-shm\n*.tar.gz\n"
            )
    if not os.path.isdir(os.path.join(repo_dir, ".git")):
        subprocess.run(
            ["git", "-C", repo_dir, "init", "-b", "main"],
            env=GIT_ENV,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            ["git", "-C", repo_dir, "config", "user.name", "agent-session-kit"],
            env=GIT_ENV,
            check=False,
        )
        subprocess.run(
            ["git", "-C", repo_dir, "config", "user.email", "backup@local"],
            env=GIT_ENV,
            check=False,
        )
    if os.environ.get("ASKIT_NO_GIT_HOOK", "").strip().lower() not in ("1", "true", "yes"):
        install_pre_commit_hook(repo_dir, overwrite=False)


def _sync_antigravity_artifacts(repo_dir: str, antigravity_dir: str) -> int:
    count = 0
    if not os.path.isdir(antigravity_dir):
        return 0
    for conv in sorted(os.listdir(antigravity_dir)):
        cdir = os.path.join(antigravity_dir, conv)
        if not os.path.isdir(cdir):
            continue
        for fn in sorted(os.listdir(cdir)):
            if not fn.endswith(".md"):
                continue
            src = os.path.join(cdir, fn)
            if not os.path.isfile(src) or os.path.getsize(src) > 512_000:
                continue
            dst_dir = os.path.join(repo_dir, "artifacts", "antigravity", conv)
            os.makedirs(dst_dir, exist_ok=True)
            with open(src, encoding="utf-8", errors="replace") as fh:
                content = redact_text(fh.read())
            dst = os.path.join(dst_dir, fn)
            existing = ""
            if os.path.isfile(dst):
                with open(dst, encoding="utf-8", errors="replace") as existing_fh:
                    existing = existing_fh.read()
            if not os.path.isfile(dst) or existing != content:
                with open(dst, "w", encoding="utf-8") as out_fh:
                    out_fh.write(content)
                count += 1
    return count


def _sync_extra_configs(repo_dir: str, config_paths: list[str]) -> None:
    if not config_paths:
        return
    cfg_dir = os.path.join(repo_dir, "configs")
    os.makedirs(cfg_dir, exist_ok=True)
    for raw_path in config_paths:
        src = os.path.expanduser(raw_path)
        if not os.path.isfile(src):
            continue
        with open(src, encoding="utf-8", errors="replace") as fh:
            content = redact_text(fh.read())
        dst_name = os.path.basename(src)
        with open(os.path.join(cfg_dir, dst_name), "w", encoding="utf-8") as out_fh:
            out_fh.write(content)


def run_backup(
    repo_dir: str = DEFAULT_ARCHIVE_DIR,
    *,
    roots: SourceRoots | None = None,
    push: bool = False,
    force: bool = False,
    include_artifacts: bool = True,
    extra_configs: list[str] | None = None,
) -> BackupSummary:
    """Incrementally export redacted session digests to a local Git archive."""
    roots = roots or SourceRoots()
    repo_dir = os.path.abspath(os.path.expanduser(repo_dir))
    ensure_archive_repo(repo_dir)

    lock_path = os.path.join(repo_dir, ".backup.lock")
    with open(lock_path, "w", encoding="utf-8") as lock_fd:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return BackupSummary(
                repo_dir=repo_dir,
                total_indexed=0,
                exported_sessions=0,
                exported_artifacts=0,
                committed=False,
                pushed=False,
                commit_message="skipped: another backup instance holds lock",
            )

        state_path = os.path.join(repo_dir, "_state.json")
        state: dict[str, dict[str, Any]] = {}
        if not force and os.path.isfile(state_path):
            try:
                with open(state_path, encoding="utf-8") as fh:
                    state = json.load(fh)
            except Exception:
                state = {}

        exported = 0
        index_rows: list[tuple[str, str, str, str, str]] = []

        for agent in SUPPORTED_AGENTS:
            if agent == "opencode":
                abs_db = os.path.abspath(os.path.expanduser(roots.opencode_db))
                for sess in discover_opencode_sessions(abs_db):
                    sid = sess["id"]
                    key = f"{abs_db}#{sid}"
                    sig = (
                        f"opencode:{sess['time_updated_ms']}:{sess['msg_count']}:"
                        f"{sess.get('part_count', 0)}:{sess.get('part_updated_ms', 0)}:{sess.get('part_bytes', 0)}"
                    )
                    cached = state.get(key)
                    if cached and cached.get("sig") == sig and os.path.isfile(cached.get("out", "")):
                        index_rows.append(
                            (cached["updated"], agent, cached["id"], cached["title"], cached["rel"])
                        )
                        continue
                    ir = parse_opencode_session(abs_db, sid)
                    if not ir.turns:
                        continue
                    rel, out_path = _safe_digest_relpath(repo_dir, agent, ir.month, ir.session_id)
                    os.makedirs(os.path.dirname(out_path), exist_ok=True)
                    md = render_digest(ir)
                    with open(out_path, "w", encoding="utf-8", errors="replace") as fh:
                        fh.write(md)
                    mtime_sec = (
                        sess["time_updated_ms"] / 1000.0
                        if sess["time_updated_ms"] > 10_000_000_000
                        else float(sess["time_updated_ms"] or 0)
                    )
                    if mtime_sec > 0:
                        try:
                            os.utime(out_path, (mtime_sec, mtime_sec))
                        except OSError:
                            pass
                    first_user = next((t.text for t in ir.turns if t.role == "user"), sess["title"] or "(no user text)")
                    title = redact_text(clean_title(first_user))
                    state[key] = {
                        "sig": sig,
                        "out": out_path,
                        "rel": rel,
                        "updated": ir.updated_utc,
                        "id": ir.session_id,
                        "title": title,
                    }
                    index_rows.append((ir.updated_utc, agent, ir.session_id, title, rel))
                    exported += 1
                continue

            for path in discover_session_files(agent, roots):
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                sig = f"{int(st.st_mtime)}:{st.st_size}"
                cached = state.get(path)
                if cached and cached.get("sig") == sig and os.path.isfile(cached.get("out", "")):
                    index_rows.append(
                        (cached["updated"], agent, cached["id"], cached["title"], cached["rel"])
                    )
                    continue

                ir = parse_session(agent, path)
                if not ir.turns:
                    continue
                rel, out_path = _safe_digest_relpath(repo_dir, agent, ir.month, ir.session_id)
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                md = render_digest(ir)
                with open(out_path, "w", encoding="utf-8", errors="replace") as fh:
                    fh.write(md)
                try:
                    os.utime(out_path, (st.st_atime, st.st_mtime))
                except OSError:
                    pass
                first_user = next((t.text for t in ir.turns if t.role == "user"), "(no user text)")
                title = redact_text(clean_title(first_user))
                state[path] = {
                    "sig": sig,
                    "out": out_path,
                    "rel": rel,
                    "updated": ir.updated_utc,
                    "id": ir.session_id,
                    "title": title,
                }
                index_rows.append((ir.updated_utc, agent, ir.session_id, title, rel))
                exported += 1

        art_exported = (
            _sync_antigravity_artifacts(repo_dir, roots.antigravity_dir)
            if include_artifacts
            else 0
        )
        _sync_extra_configs(repo_dir, extra_configs or [])

        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)

        index_rows.sort(key=lambda r: r[0], reverse=True)
        idx_lines = [
            "# AI Sessions Archive Index",
            "",
            f"Total indexed sessions: **{len(index_rows)}** (Antigravity + Codex + Claude Code + Qwen Code + GigaCode + OpenCode)",
            "",
            "| Updated (UTC) | Agent | Session | Summary |",
            "|---|---|---|---|",
        ]
        for upd, agent, sid, title, rel in index_rows[:200]:
            idx_lines.append(f"| {upd} | `{agent}` | [`{sid[:24]}`]({rel}) | {title} |")
        with open(os.path.join(repo_dir, "INDEX.md"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(idx_lines) + "\n")

        subprocess.run(["git", "-C", repo_dir, "add", "-A"], env=GIT_ENV, check=True)
        status = subprocess.run(
            ["git", "-C", repo_dir, "status", "--porcelain"],
            env=GIT_ENV,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        committed = False
        msg = ""
        if status:
            msg = (
                f"backup: {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} "
                f"(+{exported} sessions, +{art_exported} artifacts)"
            )
            subprocess.run(
                ["git", "-C", repo_dir, "commit", "-m", msg],
                env=GIT_ENV,
                check=True,
                stdout=subprocess.DEVNULL,
            )
            committed = True

        pushed = False
        if push:
            remotes = subprocess.run(
                ["git", "-C", repo_dir, "remote"],
                env=GIT_ENV,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.split()
            if "origin" in remotes:
                res = subprocess.run(
                    ["git", "-C", repo_dir, "push", "-u", "origin", "main"],
                    env=GIT_ENV,
                    timeout=90,
                    check=False,
                )
                pushed = res.returncode == 0

        return BackupSummary(
            repo_dir=repo_dir,
            total_indexed=len(index_rows),
            exported_sessions=exported,
            exported_artifacts=art_exported,
            committed=committed,
            pushed=pushed,
            commit_message=msg,
        )


def _archive_session_files(repo_dir: str, agent: str | None = None) -> list[str]:
    base = os.path.join(os.path.abspath(os.path.expanduser(repo_dir)), "sessions")
    pattern = (
        os.path.join(base, agent, "**", "*.md") if agent else os.path.join(base, "**", "*.md")
    )
    files = [p for p in glob.glob(pattern, recursive=True) if os.path.isfile(p)]
    files.sort(key=os.path.getmtime, reverse=True)
    return files


def list_archived_sessions(
    repo_dir: str = DEFAULT_ARCHIVE_DIR,
    agent: str | None = None,
    limit: int = 20,
    include_empty: bool = False,
) -> list[dict[str, str]]:
    """Return metadata rows for recent backed-up sessions.

    By default skips empty/subagent stubs titled '(no user text)' before applying `limit`
    so real user conversations are not buried under subagent transcripts.
    """
    base = os.path.join(os.path.abspath(os.path.expanduser(repo_dir)), "sessions")
    rows: list[dict[str, str]] = []
    for path in _archive_session_files(repo_dir, agent):
        rel = os.path.relpath(path, base)
        with open(path, encoding="utf-8", errors="replace") as fh:
            head = [fh.readline().strip() for _ in range(7)]
        title = head[0].lstrip("# ").strip() if head else rel
        if not include_empty and (title == "(no user text)" or title.endswith("] (no user text)")):
            continue
        updated = next(
            (line.split("**Updated:**", 1)[1].strip() for line in head if "**Updated:**" in line),
            "",
        )
        rows.append({"updated": updated, "rel": rel, "title": title, "path": path})
        if len(rows) >= limit:
            break
    return rows


def search_archived_sessions(
    query: str,
    repo_dir: str = DEFAULT_ARCHIVE_DIR,
    agent: str | None = None,
    limit: int = 15,
) -> list[dict[str, str]]:
    """Case-insensitive substring search over backed-up session digests."""
    repo_abs = os.path.abspath(os.path.expanduser(repo_dir))
    needle = query.lower()
    matches: list[dict[str, str]] = []
    for path in _archive_session_files(repo_abs, agent):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        if needle not in text.lower():
            continue
        lines = text.splitlines()
        title = lines[0].lstrip("# ").strip() if lines else os.path.basename(path)
        snippet = next((ln.strip()[:140] for ln in lines if needle in ln.lower()), "")
        matches.append(
            {
                "rel": os.path.relpath(path, repo_abs),
                "title": title,
                "snippet": snippet,
                "path": path,
            }
        )
        if len(matches) >= limit:
            break
    return matches


HANDOFF_VIEWS = ("author", "blind")
_WORLD_SCOPE = "world_grounding"
_DEFAULT_SCOPE = "author_internal"


def _read_redacted_doc(path: str) -> tuple[str, str, str]:
    """Read a UTF-8 file, return `(basename, sha256_prefix, redacted_content)`."""
    resolved = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(resolved):
        raise FileNotFoundError(f"File not found: {resolved}")
    with open(resolved, "rb") as fh:
        raw = fh.read()
    digest = hashlib.sha256(raw).hexdigest()[:12]
    text = redact_text(raw.decode("utf-8", errors="replace")).strip()
    return os.path.basename(resolved), digest, text


def _load_external_json(path: str) -> dict[str, Any]:
    resolved = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(resolved):
        raise FileNotFoundError(f"File not found: {resolved}")
    with open(resolved, encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def _check_external_world_grounding(entries: list[dict[str, Any]]) -> list[str]:
    """Structural plane-isolation checks on external `aek` `.ai/ledger.json` world_grounding entries."""
    by_id = {str(e.get("id") or ""): e for e in entries if isinstance(e, dict) and e.get("id")}
    issues: list[str] = []
    for e in entries:
        if not isinstance(e, dict) or e.get("scope", _DEFAULT_SCOPE) != _WORLD_SCOPE:
            continue
        eid = str(e.get("id") or "?")
        for dep in e.get("depends_on") or []:
            parent = by_id.get(str(dep))
            if parent and parent.get("scope", _DEFAULT_SCOPE) != _WORLD_SCOPE:
                issues.append(f"{eid}: cross-plane depends_on {dep} (author_internal)")
        if str(e.get("oracle_hash") or "").strip():
            issues.append(f"{eid}: local oracle_hash in world_grounding scope")
        if e.get("status", "ACTIVE") != "REFUTED" and not str(e.get("evidence") or "").strip():
            issues.append(f"{eid}: missing external evidence provenance")
    return issues


def _render_external_ledger_md(data: dict[str, Any], *, scope: str | None = None, max_facts: int = 16) -> str:
    """Read-only Markdown renderer for an external `aek` `.ai/ledger.json` file."""
    entries = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
    if scope:
        entries = [e for e in entries if e.get("scope", _DEFAULT_SCOPE) == scope]
    active = [e for e in entries if e.get("status", "ACTIVE") != "REFUTED"]
    refuted = [e for e in entries if e.get("status") == "REFUTED"]
    lines: list[str] = []
    invs = [i for i in (data.get("invariants") or []) if isinstance(i, dict) and i.get("active", True)]
    if invs and scope != _WORLD_SCOPE:
        lines.append("### Pinned Invariants")
        for inv in invs[:10]:
            lines.append(f"- [{inv.get('kind', 'NEVER')}:{inv.get('authority', 'agent')}] {redact_text(str(inv.get('rule') or ''))}")
        lines.append("")
    if active:
        lines.append("### Grounded Facts")
        for e in active[:max_facts]:
            ev = f" — `{redact_text(str(e['evidence']))}`" if e.get("evidence") else ""
            lines.append(f"- [{e.get('tier', 'VERIFIED')}] `{e.get('id', '?')}`: {redact_text(str(e.get('claim') or ''))}{ev}")
        lines.append("")
    if refuted:
        lines.append("### Refuted (Do Not Re-Propose)")
        for e in refuted[:max_facts]:
            rsn = f" ({redact_text(str(e['reason']))})" if e.get("reason") else ""
            lines.append(f"- [REFUTED] `{e.get('id', '?')}`: {redact_text(str(e.get('claim') or ''))}{rsn}")
        lines.append("")
    return "\n".join(lines).strip()


def _render_external_notices_md(path: str, *, limit: int = 8) -> str:
    """Read-only Markdown renderer for an external `aek` `notices.json` file."""
    resolved = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(resolved):
        return ""
    data = _load_external_json(resolved)
    now = dt.datetime.now(dt.timezone.utc)
    lines: list[str] = []
    for rec in (data.get("notices") or []):
        if not isinstance(rec, dict):
            continue
        exp = str(rec.get("expires_utc") or "").strip()
        if exp:
            try:
                if dt.datetime.fromisoformat(exp.replace("Z", "+00:00")) <= now:
                    continue
            except ValueError:
                pass
        tag = str(rec.get("tag") or "observation").upper()
        auth = str(rec.get("authority") or "agent")
        msg = redact_text(str(rec.get("message") or "").strip())
        if msg:
            lines.append(f"- [{tag}:{auth}] {msg}")
        if len(lines) >= limit:
            break
    return "\n".join(lines)


def build_handoff_markdown(
    agent: str | None = None,
    session_query: str = "latest",
    *,
    repo_dir: str = DEFAULT_ARCHIVE_DIR,
    turns: int = 10,
    refresh: bool = True,
    roots: SourceRoots | None = None,
    ledger_path: str | None = None,
    view: str = "author",
    grounding_path: str | None = None,
    artifact_path: str | None = None,
    notices_path: str | None = None,
    strict_blind: bool = False,
    blind_warnings: list[str] | None = None,
) -> tuple[str, str]:
    """Return `(source_ref, handoff_markdown)` for author or blind-review handoff."""
    view_l = view.strip().lower()
    if view_l not in HANDOFF_VIEWS:
        raise ValueError(f"Invalid handoff view {view!r}; expected one of {', '.join(HANDOFF_VIEWS)}")

    if view_l == "blind":
        if notices_path:
            raise ValueError(
                "Cross-session notices cannot be attached to --view blind packs "
                "(notices may leak Author Plane verdicts; use --view author instead)."
            )
        has_world_ledger = False
        world_ledger_md = ""
        detected_leaks: list[str] = []
        if ledger_path:
            ldata = _load_external_json(ledger_path)
            all_entries = [e for e in (ldata.get("entries") or []) if isinstance(e, dict)]
            world_active = [
                e for e in all_entries
                if e.get("scope", _DEFAULT_SCOPE) == _WORLD_SCOPE and e.get("status", "ACTIVE") == "ACTIVE"
            ]
            if world_active:
                has_world_ledger = True
                detected_leaks.extend(_check_external_world_grounding(all_entries))
                world_ledger_md = _render_external_ledger_md(ldata, scope=_WORLD_SCOPE)
        if not grounding_path and not has_world_ledger:
            raise ValueError(
                "Blind handoff requires --grounding <file> or a --ledger containing at least one "
                "ACTIVE world_grounding fact (Blind to Author != Blind to World)."
            )

        g_doc: tuple[str, str, str] | None = None
        if grounding_path:
            g_doc = _read_redacted_doc(grounding_path)

        if detected_leaks:
            if blind_warnings is not None:
                blind_warnings.extend(detected_leaks)
            if strict_blind:
                raise ValueError(
                    "Blind handoff rejected (--strict-blind): structural plane-isolation violation in "
                    "world_grounding ledger: "
                    + "; ".join(detected_leaks)
                )

        brief = [
            "# Blind Review Pack (Author Plane Stripped)",
            "",
            "> Author rationale, session history, model metadata, and prior framing have been intentionally stripped. "
            "Evaluate strictly against the World / Audience Grounding Pack and Target Artifact below.",
            "",
        ]
        source_refs: list[str] = []
        if g_doc is not None:
            g_name, g_hash, g_text = g_doc
            source_refs.append(f"grounding:{g_name}@{g_hash}")
            brief.extend([
                f"## World / Audience Grounding Pack (`{g_name}`, sha256:`{g_hash}`)",
                "",
                g_text,
                "",
            ])
        if has_world_ledger:
            source_refs.append(f"ledger:{os.path.basename(os.path.expanduser(ledger_path or ''))}")
            brief.extend([
                "## World Grounding Ledger (`scope=world_grounding`)",
                "",
                world_ledger_md,
                "",
            ])
        if artifact_path:
            a_name, a_hash, a_text = _read_redacted_doc(artifact_path)
            source_refs.append(f"artifact:{a_name}@{a_hash}")
            brief.extend([
                "---",
                "",
                f"## Target Artifact Under Review (`{a_name}`, sha256:`{a_hash}`)",
                "",
                a_text,
                "",
            ])
        return ", ".join(source_refs) or "blind-pack", "\n".join(brief).strip() + "\n"

    if not agent:
        raise ValueError(f"Author handoff requires an agent name ({'|'.join(SUPPORTED_AGENTS)}).")

    repo_abs = os.path.abspath(os.path.expanduser(repo_dir))
    if refresh:
        run_backup(repo_abs, roots=roots, push=False, force=False)

    files = _archive_session_files(repo_abs, agent)
    target = None
    if session_query == "latest":
        target = files[0] if files else None
    else:
        for path in files:
            if session_query in os.path.basename(path):
                target = path
                break
    if not target:
        raise FileNotFoundError(
            f"Session not found in archive (agent={agent!r}, query={session_query!r})."
        )

    with open(target, encoding="utf-8", errors="replace") as fh:
        txt = fh.read()
    parts = re.split(r"\n(?=## \d+\. (?:User|Assistant)\n)", txt)
    header = parts[0]
    turn_blocks = parts[1:]
    selected = turn_blocks[-turns:] if turns > 0 else turn_blocks

    brief = [
        "# Cross-Agent Session Handoff",
        "",
        f"Source archive: `{target}`",
        "",
    ]
    if ledger_path:
        ldata = _load_external_json(ledger_path)
        l_md = _render_external_ledger_md(ldata)
        if l_md:
            brief.extend([
                "## Grounded Fact & Refutation Ledger",
                "",
                l_md,
                "",
                "---",
                "",
            ])
    if grounding_path:
        g_name, g_hash, g_text = _read_redacted_doc(grounding_path)
        brief.extend([
            f"## World / Audience Grounding Pack (`{g_name}`, sha256:`{g_hash}`)",
            "",
            g_text,
            "",
            "---",
            "",
        ])
    if notices_path:
        n_md = _render_external_notices_md(notices_path, limit=8).rstrip()
        if n_md:
            brief.extend([
                "## Shared Cross-Session Notices",
                "",
                n_md,
                "",
                "---",
                "",
            ])
    brief.extend([
        header,
        "",
        "---",
        f"## Recent Context (last {len(selected)} of {len(turn_blocks)} turns)",
        "",
        "\n".join(selected),
    ])
    if artifact_path:
        a_name, a_hash, a_text = _read_redacted_doc(artifact_path)
        brief.extend([
            "",
            "---",
            f"## Target Artifact (`{a_name}`, sha256:`{a_hash}`)",
            "",
            a_text,
        ])
    return target, "\n".join(brief).strip() + "\n"
