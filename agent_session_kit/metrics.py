"""Read-only process & micromanagement KPI analyzer over local agent transcripts."""

from __future__ import annotations

import datetime as dt
import json
import os
from typing import Any

from .adapters import SUPPORTED_AGENTS, SourceRoots, discover_session_files


def _parse_iso(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def _count_transcript_turns(agent: str, path: str, cutoff: dt.datetime) -> tuple[int, int, int, int]:
    """Return `(total_user_turns, window_user_turns, subagent_calls, max_input_tokens)` for one transcript."""
    total_u = 0
    win_u = 0
    sub_calls = 0
    max_ctx = 0
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (json.JSONDecodeError, RecursionError):
                    continue
                if not isinstance(rec, dict):
                    continue
                it = rec.get("input_tokens")
                if isinstance(it, int) and it > max_ctx:
                    max_ctx = it
                is_user = False
                ts = _parse_iso(rec.get("created_at") or rec.get("timestamp"))
                if agent == "antigravity":
                    tp = rec.get("type")
                    if tp == "USER_INPUT" and str(rec.get("content") or "").strip():
                        is_user = True
                    elif tp == "PLANNER_RESPONSE":
                        for tc in rec.get("tool_calls") or []:
                            if isinstance(tc, dict) and tc.get("name") == "invoke_subagent":
                                sub_calls += 1
                elif agent == "codex":
                    tp = rec.get("type")
                    pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                    if tp == "event_msg" and pl.get("type") == "user_message" and str(pl.get("message") or "").strip():
                        is_user = True
                elif agent == "claude":
                    if rec.get("type") == "user" and not rec.get("isMeta"):
                        is_user = True
                elif agent in ("qwen", "gigacode"):
                    if rec.get("type") == "user" or (not rec.get("type") and rec.get("role") == "user"):
                        is_user = True
                if is_user:
                    total_u += 1
                    if ts is None or ts >= cutoff:
                        win_u += 1
    except OSError:
        pass
    return total_u, win_u, sub_calls, max_ctx


CONTEXT_WARN_TOKENS = 240_000


def collect_session_metrics(
    roots: SourceRoots | None = None,
    *,
    hours: float = 24.0,
) -> dict[str, Any]:
    """Compute human-turn frequency, transcript size, and context-budget KPIs across active sessions."""
    if hours <= 0:
        raise ValueError("hours must be > 0.")
    src_roots = roots or SourceRoots()
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(hours=float(hours))

    sessions: list[dict[str, Any]] = []
    over_budget_children: list[dict[str, Any]] = []
    for agent in SUPPORTED_AGENTS:
        for path in discover_session_files(agent, src_roots):
            try:
                st = os.stat(path)
            except OSError:
                continue
            mtime = dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc)
            if mtime < cutoff:
                continue
            total_u, win_u, sub_calls, max_ctx = _count_transcript_turns(agent, path, cutoff)
            sid = (
                os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path))))
                if agent == "antigravity"
                else os.path.splitext(os.path.basename(path))[0]
            )
            if total_u == 0:
                if max_ctx >= CONTEXT_WARN_TOKENS:
                    over_budget_children.append({"agent": agent, "session_id": sid, "max_ctx": max_ctx})
                continue  # skip child subagents with zero direct human turns
            sessions.append({
                "agent": agent,
                "session_id": sid,
                "kb": st.st_size // 1024,
                "total_user_turns": total_u,
                "window_user_turns": win_u,
                "subagent_calls": sub_calls,
                "max_ctx": max_ctx,
                "updated_utc": mtime.strftime("%Y-%m-%dT%H:%M:%SZ"),
            })

    sessions.sort(key=lambda x: (-x["window_user_turns"], -x["kb"]))
    total_window_turns = sum(s["window_user_turns"] for s in sessions)
    total_kb = sum(s["kb"] for s in sessions)
    turns_per_hr = round(total_window_turns / float(hours), 2)
    avg_min_between = round((float(hours) * 60.0) / total_window_turns, 1) if total_window_turns > 0 else None

    return {
        "window_hours": float(hours),
        "generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "active_parent_sessions": len(sessions),
        "total_window_human_turns": total_window_turns,
        "turns_per_hour": turns_per_hr,
        "avg_minutes_between_human_turns": avg_min_between,
        "total_transcript_kb": total_kb,
        "over_240k_subagents": over_budget_children,
        "sessions": sessions,
    }


def format_metrics_markdown(report: dict[str, Any]) -> str:
    hrs = report["window_hours"]
    avg_m = report["avg_minutes_between_human_turns"]
    cadence = f"1 turn every {avg_m} min" if avg_m is not None else "no human turns"
    lines = [
        f"### Session & Micromanagement KPI (last {hrs:g}h)",
        f"- Active parent sessions: **{report['active_parent_sessions']}** | Total size: **{report['total_transcript_kb'] / 1024:.1f} MB**",
        f"- Human turns in window: **{report['total_window_human_turns']}** ({report['turns_per_hour']}/hr, {cadence})",
    ]
    over_sub = report.get("over_240k_subagents") or []
    if over_sub:
        lines.append(
            f"- Advisory: **{len(over_sub)}** child subagent(s) exceeded {CONTEXT_WARN_TOKENS // 1000}K context "
            f"(max `{max(x['max_ctx'] for x in over_sub):,}` tok)"
        )
    lines.extend([
        "",
        "| Agent | Session | Window Turns | Total Turns | Subagents | Size (KB) |",
        "|---|---|---:|---:|---:|---:|",
    ])
    if not report["sessions"]:
        lines.append("| *(none)* | - | 0 | 0 | 0 | 0 |")
    else:
        for s in report["sessions"][:20]:
            lines.append(
                f"| `{s['agent']}` | `{s['session_id'][:16]}` | {s['window_user_turns']} | "
                f"{s['total_user_turns']} | {s['subagent_calls']} | {s['kb']} |"
            )
    return "\n".join(lines) + "\n"
