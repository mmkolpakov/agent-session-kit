"""Canonical session intermediate representation (IR) and agent parsers."""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

SUPPORTED_AGENTS = ("antigravity", "codex", "claude")


@dataclass
class SourceRoots:
    """Filesystem roots where each coding agent stores local sessions."""

    antigravity_dir: str = field(
        default_factory=lambda: os.path.expanduser(
            os.environ.get("ASKIT_ANTIGRAVITY_DIR", "~/.gemini/antigravity/brain")
        )
    )
    codex_dir: str = field(
        default_factory=lambda: os.path.expanduser(
            os.environ.get("ASKIT_CODEX_DIR", "~/.codex/sessions")
        )
    )
    claude_dir: str = field(
        default_factory=lambda: os.path.expanduser(
            os.environ.get("ASKIT_CLAUDE_DIR", "~/.claude/projects")
        )
    )


@dataclass
class Turn:
    """Single canonical conversation turn."""

    role: str  # "user" | "assistant"
    text: str
    timestamp: str = ""
    model: str = ""


@dataclass
class SessionIR:
    """Canonical session representation parsed from an agent-specific transcript."""

    agent: str
    session_id: str
    updated_utc: str
    month: str
    source_path: str
    model: str = ""
    cwd: str = ""
    git_branch: str = ""
    turns: list[Turn] = field(default_factory=list)
    dropped_items: dict[str, int] = field(default_factory=dict)

    def note_dropped(self, kind: str, count: int = 1) -> None:
        self.dropped_items[kind] = self.dropped_items.get(kind, 0) + count


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict):
                btype = blk.get("type")
                if btype in (None, "text", "input_text", "output_text") and isinstance(
                    blk.get("text"), str
                ):
                    parts.append(blk["text"])
        return "\n".join(parts)
    return ""


def _mtime_parts(path: str) -> tuple[str, str]:
    mtime = dt.datetime.fromtimestamp(os.path.getmtime(path), tz=dt.timezone.utc)
    return mtime.strftime("%Y-%m-%d %H:%M UTC"), mtime.strftime("%Y-%m")


def clean_title(raw: str, max_len: int = 90) -> str:
    txt = re.sub(r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|CONTEXT_SUMMARY)>", "", raw)
    for line in txt.splitlines():
        s = line.strip()
        if s and not s.startswith("<!--"):
            return s[:max_len].replace("|", "/")
    return "(no user text)"


def parse_antigravity(path: str) -> SessionIR:
    """Parse an Antigravity `transcript.jsonl` file into canonical SessionIR."""
    conv_id = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path))))
    if not conv_id or conv_id in (".", "/"):
        conv_id = os.path.splitext(os.path.basename(path))[0]
    updated, month = _mtime_parts(path)
    ir = SessionIR(
        agent="antigravity",
        session_id=conv_id,
        updated_utc=updated,
        month=month,
        source_path=path,
    )
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                ir.note_dropped("malformed_jsonl_line")
                continue
            if not isinstance(obj, dict):
                ir.note_dropped("non_object_jsonl_line")
                continue
            rtype = obj.get("type")
            ts = str(obj.get("created_at") or obj.get("timestamp") or "")
            if rtype == "USER_INPUT":
                txt = _extract_text(obj.get("content")).strip()
                if txt:
                    ir.turns.append(Turn(role="user", text=txt, timestamp=ts))
            elif rtype == "PLANNER_RESPONSE":
                model = str(obj.get("model") or "")
                if model:
                    ir.model = model
                txt = _extract_text(obj.get("content")).strip()
                if txt:
                    ir.turns.append(Turn(role="assistant", text=txt, timestamp=ts, model=model))
            elif rtype:
                ir.note_dropped(f"antigravity_event:{rtype}")
    return ir


def parse_codex(path: str) -> SessionIR:
    """Parse a Codex `rollout-*.jsonl` file into canonical SessionIR."""
    base = os.path.splitext(os.path.basename(path))[0]
    updated, month = _mtime_parts(path)
    ir = SessionIR(
        agent="codex",
        session_id=base,
        updated_utc=updated,
        month=month,
        source_path=path,
    )
    event_turns: list[Turn] = []
    fallback_turns: list[Turn] = []

    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                ir.note_dropped("malformed_jsonl_line")
                continue
            if not isinstance(obj, dict):
                ir.note_dropped("non_object_jsonl_line")
                continue
            rtype = obj.get("type")
            ts = str(obj.get("timestamp") or "")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

            if rtype == "session_meta":
                if payload.get("cwd"):
                    ir.cwd = str(payload["cwd"])
                if payload.get("model"):
                    ir.model = str(payload["model"])
                elif isinstance(payload.get("base_instructions"), dict):
                    prov = payload["base_instructions"].get("provenance")
                    if isinstance(prov, dict) and prov.get("model"):
                        ir.model = str(prov["model"])
                if payload.get("id"):
                    ir.session_id = str(payload["id"])
            elif rtype == "turn_context":
                if payload.get("model"):
                    ir.model = str(payload["model"])
            elif rtype == "event_msg":
                ptype = payload.get("type")
                if ptype == "user_message" and isinstance(payload.get("message"), str):
                    txt = payload["message"].strip()
                    if txt:
                        event_turns.append(Turn(role="user", text=txt, timestamp=ts))
                elif ptype == "agent_message" and isinstance(payload.get("message"), str):
                    txt = payload["message"].strip()
                    if txt:
                        event_turns.append(
                            Turn(role="assistant", text=txt, timestamp=ts, model=ir.model)
                        )
                elif ptype == "agent_reasoning":
                    ir.note_dropped("codex_reasoning")
                elif ptype:
                    ir.note_dropped(f"codex_event:{ptype}")
            elif rtype == "response_item":
                ptype = payload.get("type")
                if ptype == "message":
                    role = payload.get("role")
                    txt = _extract_text(payload.get("content")).strip()
                    if not txt:
                        continue
                    if role == "user" and (
                        txt.startswith("# AGENTS.md")
                        or txt.startswith("<environment_context>")
                        or txt.startswith("<permissions")
                    ):
                        ir.note_dropped("codex_injected_context")
                        continue
                    if role in ("user", "assistant"):
                        fallback_turns.append(
                            Turn(
                                role=role,
                                text=txt,
                                timestamp=ts,
                                model=ir.model if role == "assistant" else "",
                            )
                        )
                elif ptype in ("function_call", "custom_tool_call"):
                    ir.note_dropped("tool_call")
                elif ptype in ("function_call_output", "custom_tool_call_output"):
                    ir.note_dropped("tool_result")
                elif ptype == "reasoning":
                    ir.note_dropped("encrypted_reasoning")
                elif ptype:
                    ir.note_dropped(f"codex_response_item:{ptype}")

    ir.turns = event_turns if event_turns else fallback_turns
    return ir


def parse_claude(path: str) -> SessionIR:
    """Parse a Claude Code `projects/<escaped>/<id>.jsonl` file into canonical SessionIR."""
    base = os.path.splitext(os.path.basename(path))[0]
    updated, month = _mtime_parts(path)
    ir = SessionIR(
        agent="claude",
        session_id=base,
        updated_utc=updated,
        month=month,
        source_path=path,
    )
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                ir.note_dropped("malformed_jsonl_line")
                continue
            if not isinstance(obj, dict):
                ir.note_dropped("non_object_jsonl_line")
                continue
            if obj.get("cwd") and not ir.cwd:
                ir.cwd = str(obj["cwd"])
            if obj.get("gitBranch") and not ir.git_branch:
                ir.git_branch = str(obj["gitBranch"])
            if obj.get("sessionId") and ir.session_id == base:
                ir.session_id = str(obj["sessionId"])

            rtype = obj.get("type")
            ts = str(obj.get("timestamp") or "")
            if rtype in ("user", "assistant"):
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                model = str(msg.get("model") or "")
                if model:
                    ir.model = model
                content = msg.get("content")
                if isinstance(content, list):
                    for blk in content:
                        if not isinstance(blk, dict):
                            continue
                        btype = blk.get("type")
                        if btype == "thinking":
                            if blk.get("signature"):
                                ir.note_dropped("thinking_signature")
                            else:
                                ir.note_dropped("thinking_block")
                        elif btype == "tool_use":
                            ir.note_dropped("tool_call")
                        elif btype == "tool_result":
                            ir.note_dropped("tool_result")
                txt = _extract_text(content).strip()
                if txt:
                    ir.turns.append(
                        Turn(
                            role="user" if rtype == "user" else "assistant",
                            text=txt,
                            timestamp=ts,
                            model=model if rtype == "assistant" else "",
                        )
                    )
            elif rtype:
                ir.note_dropped(f"claude_record:{rtype}")
    return ir


def parse_session(agent: str, path: str) -> SessionIR:
    if agent == "antigravity":
        return parse_antigravity(path)
    if agent == "codex":
        return parse_codex(path)
    if agent == "claude":
        return parse_claude(path)
    raise ValueError(f"Unsupported agent: {agent!r}")


def discover_session_files(agent: str, roots: SourceRoots) -> list[str]:
    """Return matching session transcript files sorted newest-first."""
    if agent == "antigravity":
        pattern = os.path.join(
            roots.antigravity_dir, "*", ".system_generated", "logs", "transcript.jsonl"
        )
    elif agent == "codex":
        pattern = os.path.join(roots.codex_dir, "**", "*.jsonl")
    elif agent == "claude":
        pattern = os.path.join(roots.claude_dir, "**", "*.jsonl")
    else:
        raise ValueError(f"Unsupported agent: {agent!r}")

    files = [p for p in glob.glob(pattern, recursive=True) if os.path.isfile(p)]
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return files


def escape_claude_project_dir(cwd: str) -> str:
    """Encode a workspace path the way Claude Code names directories under `~/.claude/projects/`."""
    norm = os.path.normpath(cwd)
    return re.sub(r"[^A-Za-z0-9-]", "-", norm)
