"""Level 3 portability (EXPERIMENTAL): best-effort JSONL conversion between Codex and Claude Code."""

from __future__ import annotations

import datetime as dt
import json
import os
import uuid
from dataclasses import dataclass, field

from .adapters import SessionIR, parse_session
from .redact import redact_text

CONVERTIBLE_AGENTS = ("codex", "claude")


@dataclass
class ConversionReport:
    source_agent: str
    target_agent: str
    source_path: str
    output_path: str
    turns_converted: int
    dropped_items: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _emit_claude_records(ir: SessionIR, redact: bool) -> list[dict]:
    session_uuid = str(uuid.uuid4())
    parent_uuid: str | None = None
    records: list[dict] = []
    cwd = ir.cwd or os.getcwd()
    for turn in ir.turns:
        rec_uuid = str(uuid.uuid4())
        ts = turn.timestamp or _iso_now()
        text = redact_text(turn.text) if redact else turn.text
        message: dict = {
            "role": turn.role,
            "content": [{"type": "text", "text": text}],
        }
        if turn.role == "assistant" and (turn.model or ir.model):
            message["model"] = turn.model or ir.model
        records.append(
            {
                "type": turn.role,
                "uuid": rec_uuid,
                "parentUuid": parent_uuid,
                "sessionId": session_uuid,
                "timestamp": ts,
                "cwd": cwd,
                "gitBranch": ir.git_branch or "",
                "isSidechain": False,
                "version": "agent-session-kit-0.1",
                "message": message,
            }
        )
        parent_uuid = rec_uuid
    return records


def _emit_codex_records(ir: SessionIR, redact: bool) -> list[dict]:
    session_uuid = str(uuid.uuid4())
    now = _iso_now()
    records: list[dict] = [
        {
            "timestamp": now,
            "type": "session_meta",
            "payload": {
                "id": session_uuid,
                "timestamp": now,
                "cwd": ir.cwd or os.getcwd(),
                "model": ir.model or "",
                "originator": "agent-session-kit",
                "source": "converted_from_claude",
            },
        }
    ]
    for turn in ir.turns:
        ts = turn.timestamp or now
        text = redact_text(turn.text) if redact else turn.text
        event_type = "user_message" if turn.role == "user" else "agent_message"
        content_type = "input_text" if turn.role == "user" else "output_text"
        records.append(
            {
                "timestamp": ts,
                "type": "event_msg",
                "payload": {"type": event_type, "message": text},
            }
        )
        records.append(
            {
                "timestamp": ts,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": turn.role,
                    "content": [{"type": content_type, "text": text}],
                },
            }
        )
    return records


def convert_session(
    source_agent: str,
    target_agent: str,
    input_path: str,
    output_path: str,
    *,
    redact: bool = False,
) -> ConversionReport:
    """Best-effort experimental conversion between Codex and Claude Code JSONL transcripts."""
    if source_agent not in CONVERTIBLE_AGENTS or target_agent not in CONVERTIBLE_AGENTS:
        raise ValueError(
            f"Experimental conversion supports only {CONVERTIBLE_AGENTS}; "
            f"got {source_agent!r} -> {target_agent!r}."
        )
    if source_agent == target_agent:
        raise ValueError("Source and target agent must differ; use `pack`/`restore` for same-agent moves.")

    in_abs = os.path.abspath(os.path.expanduser(input_path))
    if not os.path.isfile(in_abs):
        raise FileNotFoundError(f"Input transcript not found: {in_abs}")

    ir = parse_session(source_agent, in_abs)
    if target_agent == "claude":
        records = _emit_claude_records(ir, redact=redact)
    else:
        records = _emit_codex_records(ir, redact=redact)

    out_abs = os.path.abspath(os.path.expanduser(output_path))
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)
    with open(out_abs, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    os.chmod(out_abs, 0o600)

    warnings = [
        "EXPERIMENTAL: text conversation turns are preserved, while agent-specific tool-call schemas, "
        "provider thinking signatures, and encrypted reasoning blocks are intentionally dropped.",
    ]
    if not ir.turns:
        warnings.append("Input transcript contained zero extractable user/assistant text turns.")

    return ConversionReport(
        source_agent=source_agent,
        target_agent=target_agent,
        source_path=in_abs,
        output_path=out_abs,
        turns_converted=len(ir.turns),
        dropped_items=dict(ir.dropped_items),
        warnings=warnings,
    )
