"""Canonical session intermediate representation (IR) and agent parsers."""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

SUPPORTED_AGENTS = ("antigravity", "codex", "claude", "qwen", "gigacode")
QWEN_FAMILY_AGENTS = ("qwen", "gigacode")
# Audited against @qwen-code/qwen-code@0.31.0 (chunk-DHAMKCLV.js) and gigacode-cli@26.11.141 (c-TVJ2HEHX.js)
QWEN_NON_CONVERSATION_SUBTYPES = frozenset(
    {
        "session_sources_snapshot",
        "generated_ui_state",
        "managed_session_header_v1",
        "managed_session_event_v1",
        "managed_session_commit_v1",
        "managed_session_snapshot_base_v1",
    }
)
MAX_QWEN_PARTS_PER_RECORD = 5000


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
    qwen_dir: str = field(
        default_factory=lambda: os.path.expanduser(
            os.environ.get("ASKIT_QWEN_DIR", "~/.qwen/projects")
        )
    )
    gigacode_dir: str = field(
        default_factory=lambda: os.path.expanduser(
            os.environ.get("ASKIT_GIGACODE_DIR", "~/.gigacode/projects")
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
            except (json.JSONDecodeError, RecursionError):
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
            except (json.JSONDecodeError, RecursionError):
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
            except (json.JSONDecodeError, RecursionError):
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


def _extract_qwen_parts_text(parts: Any, ir: SessionIR) -> str:
    """Extract visible text from Qwen/GigaCode `message.parts`, tracking dropped thoughts & tools."""
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if isinstance(part, str):
            chunks.append(part)
            continue
        if not isinstance(part, dict):
            continue
        if part.get("thought") is True:
            ir.note_dropped("thought_block")
            continue
        if "functionCall" in part:
            ir.note_dropped("tool_call")
            continue
        if "functionResponse" in part:
            ir.note_dropped("tool_result")
            continue
        txt = part.get("text")
        if isinstance(txt, str):
            chunks.append(txt)
    return "\n".join(chunks)


def _is_qwen_conversation_record(rec: dict[str, Any]) -> bool:
    """Mirror Qwen Code 0.31 / GigaCode 26.11 `isTranscriptConversationRecord`."""
    if rec.get("type") == "system":
        st = rec.get("subtype")
        if isinstance(st, str) and (
            st in QWEN_NON_CONVERSATION_SUBTYPES or st.startswith("artifact_")
        ):
            return False
    return True


def _norm_parent_uuid(val: Any) -> str | None:
    if val is None or val == "":
        return None
    if isinstance(val, str):
        return val
    return str(val)


def _aggregate_qwen_fragments(fragments: list[dict[str, Any]], ir: SessionIR) -> dict[str, Any]:
    """Mirror Qwen Code `aggregateTranscriptRecordFragments` (position-stable merge)."""
    first = fragments[0]
    if len(fragments) == 1:
        return first
    base = dict(first)
    first_msg = first.get("message")
    merged_parts: list[Any] = []
    msg_role: str | None = None
    if isinstance(first_msg, dict):
        if isinstance(first_msg.get("role"), str):
            msg_role = first_msg["role"]
        first_parts = first_msg.get("parts")
        if isinstance(first_parts, list):
            if len(first_parts) > MAX_QWEN_PARTS_PER_RECORD:
                ir.note_dropped("parts_truncated", len(first_parts) - MAX_QWEN_PARTS_PER_RECORD)
            merged_parts.extend(first_parts[:MAX_QWEN_PARTS_PER_RECORD])
    for rec in fragments[1:]:
        rec_msg = rec.get("message")
        if isinstance(rec_msg, dict):
            if msg_role is None and isinstance(rec_msg.get("role"), str):
                msg_role = rec_msg["role"]
            rec_parts = rec_msg.get("parts")
            if isinstance(rec_parts, list):
                room = MAX_QWEN_PARTS_PER_RECORD - len(merged_parts)
                if room > 0:
                    merged_parts.extend(rec_parts[:room])
                if len(rec_parts) > room:
                    ir.note_dropped("parts_truncated", len(rec_parts) - max(room, 0))
        if rec.get("model") and not base.get("model"):
            base["model"] = rec["model"]
        if rec.get("usageMetadata"):
            base["usageMetadata"] = rec["usageMetadata"]
        rec_ts = rec.get("timestamp")
        base_ts = base.get("timestamp")
        if isinstance(rec_ts, str) and rec_ts and (not isinstance(base_ts, str) or not base_ts or rec_ts > base_ts):
            base["timestamp"] = rec_ts
    if isinstance(first_msg, dict) or merged_parts or msg_role is not None:
        new_msg = dict(first_msg) if isinstance(first_msg, dict) else {}
        if msg_role is not None:
            new_msg["role"] = msg_role
        new_msg["parts"] = merged_parts
        base["message"] = new_msg
    return base


def _resolve_qwen_active_chain(records: list[dict[str, Any]], ir: SessionIR) -> list[dict[str, Any]]:
    """Resolve the active linear branch from a Qwen/GigaCode `uuid`/`parentUuid` tree.

    Mirrors Qwen Code 0.31 / GigaCode 26.11 `prepareTranscriptRecords`:
    - Aggregates multi-line fragments sharing the same `(uuid, parentUuid, type, sessionId)`
      in position-stable order (streaming turns emit multiple JSONL lines per UUID).
    - Selects the last conversation-eligible leaf in file order (including `system:rewind`
      and `tool_result` so rewinding without a follow-up prompt still drops abandoned branches).
    - Walks through ALL record types with cycle, conflicting-parent, and dangling-parent guards,
      falling back safely to file order with diagnostic counters on malformed trees.
    """
    if not records:
        return []
    uuid_records = [r for r in records if isinstance(r.get("uuid"), str) and r["uuid"].strip()]
    if not uuid_records:
        return records

    fragments_by_uuid: dict[str, list[dict[str, Any]]] = {}
    conv_records: list[dict[str, Any]] = []
    for rec in records:
        if not _is_qwen_conversation_record(rec):
            continue
        u = rec.get("uuid")
        if not isinstance(u, str) or not u.strip():
            ir.note_dropped("tree_fallback_file_order")
            return records
        conv_records.append(rec)
        existing = fragments_by_uuid.get(u)
        if existing is None:
            fragments_by_uuid[u] = [rec]
        else:
            head = existing[0]
            if (
                _norm_parent_uuid(head.get("parentUuid")) != _norm_parent_uuid(rec.get("parentUuid"))
                or head.get("type") != rec.get("type")
                or head.get("sessionId") != rec.get("sessionId")
            ):
                ir.note_dropped("tree_fallback_conflicting_parent_uuid")
                return records
            existing.append(rec)

    if not conv_records:
        return records

    # Aggregate compatible fragments per UUID (position-stable at first occurrence).
    by_uuid: dict[str, dict[str, Any]] = {
        u: _aggregate_qwen_fragments(frags, ir) for u, frags in fragments_by_uuid.items()
    }

    # Pick the last conversation-eligible record in file order (exact upstream `selectTranscriptLeaf` semantics).
    leaf_uuid = conv_records[-1]["uuid"]

    chain_rev: list[dict[str, Any]] = []
    visited: set[str] = set()
    curr: dict[str, Any] | None = by_uuid.get(leaf_uuid)
    while curr is not None:
        cu = curr["uuid"]
        if cu in visited:
            ir.note_dropped("tree_fallback_cycle")
            return records
        visited.add(cu)
        chain_rev.append(curr)
        pu = curr.get("parentUuid")
        if pu is None or pu == "":
            break
        if not isinstance(pu, str) or pu not in by_uuid:
            ir.note_dropped("tree_fallback_dangling_parent")
            return records
        curr = by_uuid[pu]

    if len(chain_rev) < len(by_uuid):
        ir.note_dropped("branched_record", len(by_uuid) - len(chain_rev))
    chain_rev.reverse()
    return chain_rev


def parse_qwen_family(path: str, *, agent: str = "qwen") -> SessionIR:
    """Parse a Qwen Code CLI or GigaCode CLI `chats/<sessionId>.jsonl` into canonical SessionIR."""
    base = os.path.splitext(os.path.basename(path))[0]
    updated, month = _mtime_parts(path)
    ir = SessionIR(
        agent=agent,
        session_id=base,
        updated_utc=updated,
        month=month,
        source_path=path,
    )
    raw_records: list[dict[str, Any]] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except (json.JSONDecodeError, RecursionError):
                ir.note_dropped("malformed_jsonl_line")
                continue
            if not isinstance(obj, dict):
                ir.note_dropped("non_object_jsonl_line")
                continue
            raw_records.append(obj)

    active = _resolve_qwen_active_chain(raw_records, ir)
    for obj in active:
        # Session-level metadata (either on ChatRecord lines or header line)
        if not ir.cwd:
            cwd_val = obj.get("cwd") or obj.get("projectRoot")
            if isinstance(cwd_val, str) and cwd_val.strip():
                ir.cwd = cwd_val.strip()
        if not ir.git_branch:
            gb = obj.get("gitBranch")
            if not gb and isinstance(obj.get("gitMetadata"), dict):
                gb = obj["gitMetadata"].get("branch")
            if isinstance(gb, str) and gb.strip():
                ir.git_branch = gb.strip()
        sid = obj.get("sessionId") or obj.get("id")
        if isinstance(sid, str) and sid.strip() and ir.session_id == base:
            ir.session_id = sid.strip()
        rec_model = str(obj.get("model") or "")
        if rec_model:
            ir.model = rec_model

        rtype = obj.get("type")
        ts = str(obj.get("timestamp") or "")
        if rtype in ("user", "assistant"):
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            m_model = str(msg.get("model") or rec_model or "")
            if m_model:
                ir.model = m_model
            if "parts" in msg:
                txt = _extract_qwen_parts_text(msg.get("parts"), ir).strip()
            elif "content" in msg:
                txt = _extract_text(msg.get("content")).strip()
            else:
                txt = _extract_text(obj.get("content")).strip()
            if txt:
                ir.turns.append(
                    Turn(
                        role="user" if rtype == "user" else "assistant",
                        text=txt,
                        timestamp=ts,
                        model=m_model if rtype == "assistant" else "",
                    )
                )
        elif rtype == "tool_result":
            ir.note_dropped("tool_result")
        elif rtype == "system":
            subtype = str(obj.get("subtype") or "system")
            ir.note_dropped(f"{agent}_system:{subtype}")
        elif not rtype and obj.get("role") in ("user", "assistant", "model"):
            # Flat ChatRecord export variant (`{"role": "user"|"assistant"|"model", "content": ...}`)
            role_norm = "user" if obj["role"] == "user" else "assistant"
            txt = _extract_text(obj.get("content")).strip()
            if txt:
                ir.turns.append(
                    Turn(
                        role=role_norm,
                        text=txt,
                        timestamp=ts,
                        model=rec_model if role_norm == "assistant" else "",
                    )
                )
        elif rtype:
            ir.note_dropped(f"{agent}_record:{rtype}")
    return ir


def parse_qwen(path: str) -> SessionIR:
    return parse_qwen_family(path, agent="qwen")


def parse_gigacode(path: str) -> SessionIR:
    return parse_qwen_family(path, agent="gigacode")


def parse_session(agent: str, path: str) -> SessionIR:
    if agent == "antigravity":
        return parse_antigravity(path)
    if agent == "codex":
        return parse_codex(path)
    if agent == "claude":
        return parse_claude(path)
    if agent == "qwen":
        return parse_qwen(path)
    if agent == "gigacode":
        return parse_gigacode(path)
    raise ValueError(f"Unsupported agent: {agent!r}")


def discover_session_files(agent: str, roots: SourceRoots) -> list[str]:
    """Return matching session transcript files sorted newest-first.

    For `qwen` and `gigacode`, discovers active `*/chats/*.jsonl` sessions and intentionally
    excludes `chats/archive/*.jsonl` to prevent duplicate active+archived session collisions.
    """
    if agent == "antigravity":
        pattern = os.path.join(
            roots.antigravity_dir, "*", ".system_generated", "logs", "transcript.jsonl"
        )
    elif agent == "codex":
        pattern = os.path.join(roots.codex_dir, "**", "*.jsonl")
    elif agent == "claude":
        pattern = os.path.join(roots.claude_dir, "**", "*.jsonl")
    elif agent == "qwen":
        pattern = os.path.join(roots.qwen_dir, "*", "chats", "*.jsonl")
    elif agent == "gigacode":
        pattern = os.path.join(roots.gigacode_dir, "*", "chats", "*.jsonl")
    else:
        raise ValueError(f"Unsupported agent: {agent!r}")

    files = [p for p in glob.glob(pattern, recursive=True) if os.path.isfile(p)]
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return files


def escape_project_dir(cwd: str) -> str:
    """Encode a workspace path the way Claude Code, Qwen Code, and GigaCode name project dirs."""
    norm = os.path.normpath(cwd)
    return re.sub(r"[^A-Za-z0-9-]", "-", norm)


def escape_claude_project_dir(cwd: str) -> str:
    """Backward-compatible alias for `escape_project_dir`."""
    return escape_project_dir(cwd)
