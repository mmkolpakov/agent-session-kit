"""Optional 1-line UserPromptSubmit front-load hook & idempotent Claude/Codex installer.

Inspired by codegraph's front-load prompt hook pattern, adapted strictly to stdlib Python:
- Runs in a few milliseconds on every prompt (`askit prompt-hook --format claude|codex|plain`).
- Injects at most one compact line (~420 chars) summarizing:
  1. Active workspace `.ai/ledger.json` rollover header (if present in cwd),
  2. Up to 2 active non-expired cross-session notices (preserving [UNTRUSTED-PEER] badges),
  3. Configured abstract role names (only if `$AGENT_ROLES_PATH` or `~/.config/agent/roles.json` exists).
- Always fail-safe: exits 0 silently on empty context or any error (never blocks user prompts).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import select
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, TextIO

from .audit import check_audits, format_hook_audit_hint
from .ledger import find_workspace_root, format_rollover_index, list_invariants, load_ledger
from .notice import DEFAULT_NOTICES_PATH, list_notices

SUPPORTED_HOOK_AGENTS = ("claude", "codex")
HOOK_EVENT = "UserPromptSubmit"
MAX_STDIN_BYTES = 65536


def _parse_hook_max_chars(raw: str | None, default: int = 640, lo: int = 80, hi: int = 4000) -> int:
    try:
        val = int((raw or "").strip())
    except ValueError:
        return default
    return max(lo, min(val, hi))


DEFAULT_MAX_CHARS = 640
DEFAULT_BRIEF_MAX_CHARS = 1600
DEFAULT_HOOK_BUDGETS: dict[str, Any] = {
    "pins_ratio": 0.55,
    "audit_max": 150,
    "ledger_max": 160,
    "notices_limit": 2,
}


def _effective_hook_max_chars(explicit: int | None = None) -> int:
    if explicit is not None:
        return max(20, int(explicit))
    return _parse_hook_max_chars(os.environ.get("ASKIT_HOOK_MAX_CHARS"), default=DEFAULT_MAX_CHARS)


def _effective_brief_max_chars(explicit: int | None = None) -> int:
    if explicit is not None:
        return max(0, int(explicit))
    return _parse_hook_max_chars(os.environ.get("ASKIT_BRIEF_MAX_CHARS"), default=DEFAULT_BRIEF_MAX_CHARS, lo=200, hi=12000)


def _collapse_ws(text: str) -> str:
    return " ".join(text.split())


def _truncate(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3].rstrip() + "..."


def _read_roles_hint(roles_path: str | Path | None = None) -> str:
    if roles_path:
        rp = Path(os.path.expanduser(str(roles_path)))
    else:
        env_r = os.environ.get("AGENT_ROLES_PATH", "").strip()
        if env_r:
            rp = Path(os.path.expanduser(env_r))
        else:
            cfg_home = os.environ.get("AGENT_CONFIG_HOME") or os.environ.get("XDG_CONFIG_HOME")
            rp = (
                Path(os.path.expanduser(cfg_home)) / ("roles.json" if os.environ.get("AGENT_CONFIG_HOME") else "agent/roles.json")
                if cfg_home
                else Path.home() / ".config" / "agent" / "roles.json"
            )
    if not rp.is_file():
        return ""
    try:
        data = json.loads(rp.read_text(encoding="utf-8"))
    except Exception:
        return ""
    roles = data.get("roles") if isinstance(data, dict) else None
    if not isinstance(roles, dict) or not roles:
        return ""
    names = sorted(str(k).strip() for k in roles.keys() if isinstance(k, str) and k.strip())
    if not names:
        return ""
    return f"roles(use role=): {','.join(names)}"


def _read_notices_hint(notices_path: str | Path | None = None, *, limit: int = 2) -> str:
    np_str = (
        str(notices_path)
        if notices_path
        else os.environ.get("ASKIT_NOTICES_PATH", DEFAULT_NOTICES_PATH)
    )
    np = Path(os.path.expanduser(np_str))
    if not np.is_file():
        return ""
    try:
        items = list_notices(np, limit=limit)
    except Exception:
        return ""
    if not items:
        return ""
    chunks: list[str] = []
    for n in items:
        tag = str(n.get("tag") or "observation").upper()
        auth = str(n.get("authority") or "agent")
        badge = "[UNTRUSTED-PEER]" if auth == "agent" else "[HUMAN]"
        msg = _truncate(_collapse_ws(str(n.get("message") or "")), 72)
        if msg:
            chunks.append(f"{tag}{badge}: {msg}")
    return ("notices: " + "; ".join(chunks)) if chunks else ""


def _resolve_ledger_path(cwd: str | Path | None, ledger_path: str | Path | None = None) -> Path | None:
    if ledger_path:
        return Path(os.path.expanduser(str(ledger_path)))
    if cwd:
        root = find_workspace_root(cwd)
        return root / ".ai" / "ledger.json"
    return None


def _resolve_audits_root(cwd: str | Path | None, audits_path: str | Path | None = None) -> str | Path | None:
    if audits_path or not cwd:
        return cwd
    direct = Path(os.path.expanduser(str(cwd))) / ".ai" / "audits.json"
    if direct.is_file():
        return cwd
    root = find_workspace_root(cwd)
    if (root / ".ai" / "audits.json").is_file():
        return root
    return cwd


def _read_pins_hint(
    cwd: str | Path | None,
    ledger_path: str | Path | None = None,
    *,
    max_chars: int = 280,
) -> str:
    lp = _resolve_ledger_path(cwd, ledger_path)
    if lp is None or not lp.is_file():
        return ""
    try:
        invs = list_invariants(lp, active_only=True)
    except Exception:
        return ""
    if not invs:
        return ""
    parts: list[str] = []
    for inv in invs:
        tok = f"[{inv['kind']}] {_collapse_ws(str(inv.get('rule') or ''))}"
        cand = "pins: " + "; ".join(parts + [tok])
        if len(cand) <= max_chars:
            parts.append(tok)
        elif not parts:
            parts.append(_truncate(tok, max(24, max_chars - 6)))
            break
        else:
            rem = len(invs) - len(parts)
            if rem > 0 and len("pins: " + "; ".join(parts) + f" (+{rem})") <= max_chars:
                return "pins: " + "; ".join(parts) + f" (+{rem})"
            break
    return ("pins: " + "; ".join(parts)) if parts else ""


def _read_ledger_hint(cwd: str | Path | None, ledger_path: str | Path | None = None, *, max_chars: int = 160) -> str:
    lp = _resolve_ledger_path(cwd, ledger_path)
    if lp is None or not lp.is_file():
        return ""
    try:
        raw = format_rollover_index(lp)
    except Exception:
        return ""
    first_line = _collapse_ws(raw.splitlines()[0]) if raw.strip() else ""
    return _truncate(first_line, max_chars)


def build_prompt_hook_context(
    cwd: str | Path | None = None,
    *,
    ledger_path: str | Path | None = None,
    notices_path: str | Path | None = None,
    roles_path: str | Path | None = None,
    audits_path: str | Path | None = None,
    max_chars: int | None = None,
    budgets: dict[str, Any] | None = None,
) -> str:
    """Build a single compact recency-anchored context line (or empty string if nothing is active).

    Priority order inside `max_chars` (highest priority first so human invariants and audit alerts
    are never crowded out by informational notices):
      1. Pinned active invariants (`pins: [NEVER] ...; [MUST] ...`)
      2. Stale/failing/unverified content-addressed audits (`audit:STALE/FAIL/UNVERIFIED(...)`)
      3. Active workspace ledger header
      4. Configured role names
      5. Active cross-session notices
    """
    eff_max = _effective_hook_max_chars(max_chars)
    cfg = {**DEFAULT_HOOK_BUDGETS, **(budgets or {})}
    prefix = "[askit] "
    avail_total = max(0, eff_max - len(prefix))
    pin_budget = max(0, min(int(avail_total * float(cfg["pins_ratio"])), avail_total))
    audit_budget = max(0, min(int(cfg["audit_max"]), avail_total))
    ledger_budget = max(24, min(int(cfg["ledger_max"]), avail_total))
    pins_part = _read_pins_hint(cwd, ledger_path=ledger_path, max_chars=pin_budget) if pin_budget > 0 else ""
    audit_root = _resolve_audits_root(cwd, audits_path=audits_path)
    audit_part = format_hook_audit_hint(audit_root, audits_path=audits_path, max_chars=audit_budget) if audit_budget > 0 else ""
    ledger_part = _read_ledger_hint(cwd, ledger_path=ledger_path, max_chars=ledger_budget)
    roles_part = _read_roles_hint(roles_path=roles_path)
    notices_part = _read_notices_hint(notices_path=notices_path, limit=int(cfg["notices_limit"]))

    prioritized: list[tuple[str, str]] = [
        (kind, seg)
        for kind, seg in (
            ("pins", pins_part),
            ("audit", audit_part),
            ("ledger", ledger_part),
            ("roles", roles_part),
            ("notices", notices_part),
        )
        if seg
    ]
    if not prioritized:
        return ""

    kept: list[str] = []
    for kind, seg in prioritized:
        cand = prefix + " | ".join(kept + [seg])
        if len(cand) <= eff_max:
            kept.append(seg)
        elif not kept:
            return _truncate(_collapse_ws(cand), eff_max)
        else:
            # Never slice audit tokens mid-word; allow trimming lower-priority trailing segments.
            if kind != "audit":
                avail = eff_max - len(prefix + " | ".join(kept)) - 3
                if avail >= 24:
                    kept.append(_truncate(seg, avail))
            break
    return _truncate(_collapse_ws(prefix + " | ".join(kept)), eff_max)


def build_subagent_brief(
    cwd: str | Path = ".",
    *,
    ledger_path: str | Path | None = None,
    audits_path: str | Path | None = None,
    notices_path: str | Path | None = None,
    scope: str | None = None,
    include_global: bool = True,
    max_chars: int | None = None,
    fmt: str = "md",
) -> str:
    """Generate a compact, data-driven subagent inheritance brief from workspace ledger, audits, and notices.

    Designed for mega-sessions across Antigravity, Codex, and Claude so spawned subagents inherit
    pinned NEVER/MUST invariants, REFUTED negative memory, and current audit status without copying
    a bloated parent transcript.
    """
    eff_max = _effective_brief_max_chars(max_chars)
    lp = _resolve_ledger_path(cwd, ledger_path)
    invs: list[dict[str, Any]] = []
    refuted: list[dict[str, Any]] = []
    grounded: list[dict[str, Any]] = []
    if lp is not None and lp.is_file():
        data = load_ledger(lp)
        invs = list_invariants(lp, active_only=True, scope=scope, include_global=include_global)
        entries = list(data.get("entries") or [])
        refuted = [e for e in entries if e.get("status") == "REFUTED"]
        refuted.sort(key=lambda e: str(e.get("updated_utc") or ""), reverse=True)
        grounded = [e for e in entries if e.get("status") == "ACTIVE" and e.get("tier") in ("PROVEN", "TESTED")]
        grounded.sort(key=lambda e: str(e.get("updated_utc") or ""), reverse=True)

    audits_res: list[dict[str, Any]] = []
    try:
        audit_root = _resolve_audits_root(cwd, audits_path=audits_path)
        audits_res = check_audits(root=audit_root or cwd, audits_path=audits_path, fast_hook=False)
    except Exception:
        audits_res = []

    notices: list[dict[str, Any]] = []
    if notices_path is not None:
        np = Path(os.path.expanduser(str(notices_path)))
        if np.is_file():
            try:
                notices = list_notices(np, limit=3)
            except Exception:
                notices = []

    fmt_l = (fmt or "md").strip().lower()
    if fmt_l == "json":
        payload: dict[str, Any] = {
            "cwd": str(Path(os.path.expanduser(str(cwd))).resolve()),
            "scope": scope or "global",
            "invariants": invs,
            "refuted": refuted[:8],
            "audits": [
                {
                    "name": r["name"],
                    "tier": r["tier"],
                    "status": r["status"],
                    "verdict": r["verdict"],
                    "oracle_verified": r.get("oracle_verified", False),
                    "coverage": r.get("coverage", []),
                }
                for r in audits_res
            ],
            "grounded": grounded[:6],
            "notices": notices,
        }
        rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        if eff_max > 0 and len(rendered) > eff_max:
            # Drop lowest-priority sections first so JSON always stays syntactically valid under max_chars.
            for drop_key in ("notices", "grounded", "refuted"):
                while payload[drop_key] and len(rendered) > eff_max:
                    payload[drop_key].pop()
                    rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
            if len(rendered) > eff_max:
                rendered = json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n"
        return rendered

    if not (invs or refuted or audits_res or grounded or notices):
        return ""

    sections: list[str] = []
    header = "## Subagent Inheritance Brief (askit)" if fmt_l == "md" else "[askit brief]"
    sections.append(header)

    if invs:
        lines = ["### Pinned Invariants (NEVER / MUST)" if fmt_l == "md" else "INVARIANTS:"]
        for inv in invs:
            sc_tag = f" ({inv['scope']})" if inv.get("scope") and inv["scope"] != "global" else ""
            lines.append(f"- [{inv['kind']}:{inv['authority']}]{sc_tag} {inv['rule']}")
        sections.append("\n".join(lines))

    if audits_res:
        lines = ["### Audit Receipts" if fmt_l == "md" else "AUDITS:"]
        for r in audits_res:
            cov = f" cov={','.join(r['coverage'])}" if r.get("coverage") else ""
            lines.append(f"- [{r['status']}] T{r['tier']} {r['name']} ({r['verdict']}{cov})")
        sections.append("\n".join(lines))

    if refuted:
        lines = ["### Negative Memory (REFUTED — Do Not Repeat)" if fmt_l == "md" else "REFUTED:"]
        for e in refuted[:8]:
            rsn = f" | reason: {e['reason']}" if e.get("reason") else ""
            lines.append(f"- [{e['id']}] {e['claim']}{rsn}")
        sections.append("\n".join(lines))

    if grounded:
        lines = ["### Grounded Facts (PROVEN / TESTED)" if fmt_l == "md" else "GROUNDED:"]
        for e in grounded[:6]:
            ev = f" ({e['evidence']})" if e.get("evidence") else ""
            lines.append(f"- [{e['tier']}] {e['claim']}{ev}")
        sections.append("\n".join(lines))

    if notices:
        lines = ["### Active Notices" if fmt_l == "md" else "NOTICES:"]
        for n in notices:
            badge = "UNTRUSTED-PEER" if n.get("authority") == "agent" else "HUMAN"
            lines.append(f"- [{str(n.get('tag') or 'obs').upper()}:{badge}] {n.get('message', '')}")
        sections.append("\n".join(lines))

    # Drop lowest-priority trailing sections before resorting to character truncation.
    while eff_max > 0 and len(sections) > 2 and len("\n\n".join(sections).strip()) > eff_max:
        sections.pop()
    out = "\n\n".join(sections).strip()
    if eff_max > 0 and len(out) > eff_max:
        out = _truncate(out, eff_max)
    return out + "\n"


def _extract_cwd_from_stdin(stdin_stream: TextIO, *, timeout_s: float = 0.2) -> str | None:
    try:
        if stdin_stream.isatty():
            return None
        raw: str
        try:
            fd = stdin_stream.fileno()
        except Exception:
            fd = -1
        if fd >= 0:
            chunks: list[bytes] = []
            total = 0
            deadline = time.monotonic() + timeout_s
            while total < MAX_STDIN_BYTES:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                ready, _, _ = select.select([fd], [], [], rem)
                if not ready:
                    break
                chunk = os.read(fd, min(8192, MAX_STDIN_BYTES - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b"".join(chunks).decode("utf-8", errors="replace")
        else:
            raw = stdin_stream.read(MAX_STDIN_BYTES)
    except Exception:
        return None
    if not raw or not raw.strip():
        return None
    try:
        payload = json.loads(raw)
    except Exception:
        return None
    if isinstance(payload, dict) and isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
        return payload["cwd"].strip()
    return None


def run_prompt_hook(
    fmt: str = "json",
    *,
    cwd: str | None = None,
    ledger_path: str | None = None,
    notices_path: str | None = None,
    roles_path: str | None = None,
    audits_path: str | None = None,
    max_chars: int | None = None,
    stdin_stream: TextIO | None = None,
    stdout_stream: TextIO | None = None,
) -> int:
    """Fail-safe UserPromptSubmit entrypoint. Always returns 0."""
    out = stdout_stream if stdout_stream is not None else sys.stdout
    inp = stdin_stream if stdin_stream is not None else sys.stdin
    try:
        eff_cwd = cwd or _extract_cwd_from_stdin(inp) or os.getcwd()
        line = build_prompt_hook_context(
            eff_cwd,
            ledger_path=ledger_path,
            notices_path=notices_path,
            roles_path=roles_path,
            audits_path=audits_path,
            max_chars=max_chars,
        )
        if not line:
            return 0
        fmt_l = (fmt or "json").strip().lower()
        if fmt_l == "plain":
            out.write(line + "\n")
        else:
            payload = {
                "hookSpecificOutput": {
                    "hookEventName": HOOK_EVENT,
                    "additionalContext": line,
                }
            }
            out.write(json.dumps(payload, ensure_ascii=False) + "\n")
        out.flush()
    except Exception:
        return 0
    return 0


def _is_askit_hook_command(cmd: Any) -> bool:
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return False
    if len(argv) < 2:
        return False
    exe = os.path.basename(argv[0])
    return exe in ("askit", "agent-session-kit") and argv[1] == "prompt-hook"


def _is_managed_hook_item(hook: Any) -> bool:
    return isinstance(hook, dict) and hook.get("type") == "command" and _is_askit_hook_command(hook.get("command"))


def _strip_managed_hooks(entries: list[Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    """Remove only askit-managed hook objects, preserving unrelated hooks even inside shared matcher entries."""
    kept_entries: list[Any] = []
    found_hooks: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            kept_entries.append(entry)
            continue
        rem_hooks: list[Any] = []
        removed_here = False
        for h in entry["hooks"]:
            if _is_managed_hook_item(h):
                found_hooks.append(h)
                removed_here = True
            else:
                rem_hooks.append(h)
        if rem_hooks:
            new_entry = dict(entry)
            new_entry["hooks"] = rem_hooks
            kept_entries.append(new_entry)
        elif not removed_here:
            kept_entries.append(entry)
    return kept_entries, found_hooks


def _atomic_write_json(path: Path, data: dict[str, Any], *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = (path.stat().st_mode & 0o777) if path.exists() else mode
    content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=str(path.parent), prefix=f".{path.name}.", delete=False
        ) as tf:
            tmp = tf.name
            tf.write(content)
            tf.flush()
            os.fsync(tf.fileno())
        os.chmod(tmp, existing_mode)
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _backup_file(path: Path) -> Path | None:
    if not path.is_file():
        return None
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    bak = path.parent / f"{path.name}.bak-{stamp}"
    shutil.copy2(path, bak)
    try:
        os.chmod(bak, 0o600)
    except OSError:
        pass
    return bak


def _default_askit_bin() -> str:
    for env_key in ("ASKIT_BIN_DIR", "AGENT_BIN_DIR"):
        bdir = os.environ.get(env_key, "").strip()
        if bdir:
            return os.path.abspath(os.path.join(os.path.expanduser(bdir), "askit"))
    for pfx_key in ("ASKIT_PREFIX", "PREFIX"):
        pfx = os.environ.get(pfx_key, "").strip()
        if pfx:
            return os.path.abspath(os.path.join(os.path.expanduser(pfx), "bin", "askit"))
    found = shutil.which("askit")
    if found:
        return os.path.abspath(found)
    return os.path.abspath(os.path.expanduser("~/.local/bin/askit"))


def _hook_config_path(home: Path, agent: str) -> Path:
    if agent == "claude":
        return home / ".claude" / "settings.json"
    if agent == "codex":
        return home / ".codex" / "hooks.json"
    raise ValueError(f"Unsupported hook agent {agent!r}; expected one of {', '.join(SUPPORTED_HOOK_AGENTS)}")


def _sync_single_hook_file(
    agent: str,
    cfg: Path,
    *,
    askit_bin: str,
    check: bool,
    dry_run: bool,
    uninstall: bool,
    skip_missing: bool,
) -> tuple[str, str]:
    if not cfg.parent.is_dir() and (check or uninstall or skip_missing):
        return "SKIPPED", f"{cfg.parent} not found"

    if cfg.is_file():
        raw = json.loads(cfg.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Expected JSON object in {cfg}")
        data: dict[str, Any] = raw
    else:
        data = {}

    hooks_obj = data.get("hooks")
    if hooks_obj is None:
        hooks: dict[str, Any] = {}
    elif isinstance(hooks_obj, dict):
        hooks = dict(hooks_obj)
    else:
        raise ValueError(f"Expected 'hooks' JSON object in {cfg}")

    raw_ups = hooks.get(HOOK_EVENT)
    if raw_ups is None:
        ups: list[Any] = []
    elif isinstance(raw_ups, list):
        ups = list(raw_ups)
    else:
        raise ValueError(f"Expected 'hooks.{HOOK_EVENT}' JSON list in {cfg}")

    kept_ups, managed_hooks = _strip_managed_hooks(ups)

    if uninstall:
        if not managed_hooks:
            return "SKIPPED", f"no askit {HOOK_EVENT} hook in {cfg}"
        if kept_ups:
            hooks[HOOK_EVENT] = kept_ups
        else:
            hooks.pop(HOOK_EVENT, None)
        if hooks:
            data["hooks"] = hooks
        else:
            data.pop("hooks", None)
        if not dry_run:
            _backup_file(cfg)
            _atomic_write_json(cfg, data)
        return ("DRY-RUN" if dry_run else "REMOVED"), f"removed askit {HOOK_EVENT} hook from {cfg}"

    cmd = f"{shlex.quote(askit_bin)} prompt-hook --format {agent}"
    desired_hook = {"type": "command", "command": cmd}
    desired_entry: dict[str, Any] = {
        "matcher": "",
        "hooks": [desired_hook],
    }

    if len(managed_hooks) == 1 and managed_hooks[0] == desired_hook:
        return "OK", f"{cfg} in sync"

    if check:
        state = "MISSING" if not managed_hooks else "STALE"
        return state, f"{cfg} askit {HOOK_EVENT} hook {'missing' if state == 'MISSING' else 'differs'}"

    if dry_run:
        return "DRY-RUN", f"would wire {HOOK_EVENT} hook into {cfg}"

    new_ups = list(kept_ups)
    new_ups.append(desired_entry)
    hooks[HOOK_EVENT] = new_ups
    data["hooks"] = hooks
    _backup_file(cfg)
    _atomic_write_json(cfg, data)
    extra = " (open Codex and run /hooks once to review/trust)" if agent == "codex" else ""
    return "UPDATED", f"wired {HOOK_EVENT} hook into {cfg}{extra}"


def install_prompt_hooks(
    agents: tuple[str, ...] | list[str] = SUPPORTED_HOOK_AGENTS,
    *,
    home: str | Path | None = None,
    askit_bin: str | None = None,
    check: bool = False,
    dry_run: bool = False,
    uninstall: bool = False,
    skip_missing: bool = False,
) -> list[tuple[str, str, str]]:
    """Install, check, or uninstall the 1-line UserPromptSubmit hook across Claude/Codex."""
    home_path = Path(os.path.expanduser(str(home))).resolve() if home else Path.home().resolve()
    bin_path = os.path.abspath(os.path.expanduser(askit_bin)) if askit_bin else _default_askit_bin()
    results: list[tuple[str, str, str]] = []
    for agent in agents:
        a = agent.strip().lower()
        cfg = _hook_config_path(home_path, a)
        status, msg = _sync_single_hook_file(
            a,
            cfg,
            askit_bin=bin_path,
            check=check,
            dry_run=dry_run,
            uninstall=uninstall,
            skip_missing=skip_missing,
        )
        results.append((a, status, msg))
    return results


def _mcp_parity_ignore() -> frozenset[str]:
    raw = os.environ.get("ASKIT_MCP_PARITY_IGNORE", "")
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def _read_codex_enabled_mcps(cfg: Path) -> set[str]:
    if not cfg.is_file():
        return set()
    try:
        text = cfg.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return set()
    ignored = _mcp_parity_ignore()
    try:
        import tomllib  # Python 3.11+
        raw = tomllib.loads(text)
        ms = raw.get("mcp_servers")
        if not isinstance(ms, dict):
            return set()
        return {
            str(k)
            for k, v in ms.items()
            if isinstance(v, dict) and v.get("enabled", True) is not False and str(k) not in ignored
        }
    except Exception:
        # Minimal Python 3.10 fallback
        enabled: dict[str, bool] = {}
        cur: str | None = None
        for raw_ln in text.splitlines():
            ln = raw_ln.strip()
            if ln.startswith("[mcp_servers.") and ln.endswith("]") and ln.count(".") == 1:
                cur = ln[len("[mcp_servers.") : -1].strip('"')
                enabled.setdefault(cur, True)
            elif ln.startswith("["):
                cur = None
            elif cur and ln.replace(" ", "") == "enabled=false":
                enabled[cur] = False
        return {k for k, on in enabled.items() if on and k not in ignored}


def _read_json_enabled_mcps(cfg: Path) -> set[str]:
    if not cfg.is_file():
        return set()
    try:
        raw = json.loads(cfg.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return set()
    ms = raw.get("mcpServers") if isinstance(raw, dict) else None
    if not isinstance(ms, dict):
        return set()
    ignored = _mcp_parity_ignore()
    return {
        str(k)
        for k, v in ms.items()
        if isinstance(v, dict)
        and v.get("disabled", False) is not True
        and v.get("enabled", True) is not False
        and str(k) not in ignored
    }


def _resolve_antigravity_mcp_config(home: Path) -> Path:
    explicit = os.environ.get("ASKIT_ANTIGRAVITY_MCP_CONFIG", "").strip()
    if explicit:
        return Path(os.path.expanduser(explicit))
    for cand in (
        home / ".gemini" / "antigravity" / "mcp_config.json",
        home / ".config" / "Antigravity" / "User" / "mcp.json",
    ):
        if cand.is_file():
            return cand
    return home / ".gemini" / "antigravity" / "mcp_config.json"


def collect_mcp_parity(home: str | Path | None = None) -> dict[str, Any]:
    """Read-only cross-client MCP server parity snapshot (names only; never reads secrets)."""
    h = Path(os.path.expanduser(str(home))).resolve() if home else Path.home().resolve()
    candidates = {
        "codex": (h / ".codex" / "config.toml", _read_codex_enabled_mcps),
        "claude": (h / ".claude.json", _read_json_enabled_mcps),
        "qwen": (h / ".qwen" / "settings.json", _read_json_enabled_mcps),
        "gigacode": (h / ".gigacode" / "settings.json", _read_json_enabled_mcps),
        "antigravity": (_resolve_antigravity_mcp_config(h), _read_json_enabled_mcps),
    }
    by_client: dict[str, list[str]] = {}
    for client, (path, loader) in candidates.items():
        if path.is_file():
            by_client[client] = sorted(loader(path))
    union: set[str] = set()
    for srvs in by_client.values():
        union.update(srvs)
    missing_by_client: dict[str, list[str]] = {}
    if len(by_client) >= 2:
        for client, srvs in by_client.items():
            miss = sorted(union - set(srvs))
            if miss:
                missing_by_client[client] = miss
    return {
        "clients": by_client,
        "union": sorted(union),
        "missing_by_client": missing_by_client,
    }
