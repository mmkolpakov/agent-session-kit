"""Level 3 portability (EXPERIMENTAL): best-effort JSONL conversion across Codex, Claude Code, Qwen Code, and GigaCode."""

from __future__ import annotations

import datetime as dt
import json
import os
import uuid
from dataclasses import dataclass, field

from . import __version__
from .adapters import QWEN_FAMILY_AGENTS, SessionIR, escape_project_dir, parse_session
from .redact import redact_text

CONVERTIBLE_SOURCES = ("antigravity", "codex", "claude", "qwen", "gigacode")
CONVERTIBLE_TARGETS = ("codex", "claude", "qwen", "gigacode")
CONVERTIBLE_AGENTS = CONVERTIBLE_TARGETS
CODEX_TARGET_CLI_VERSION = "0.178.0"


@dataclass
class ConversionReport:
    source_agent: str
    target_agent: str
    source_path: str
    output_path: str
    turns_converted: int
    session_id: str = ""
    resume_hint: str = ""
    dropped_items: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _emit_claude_records(ir: SessionIR, redact: bool) -> tuple[str, list[dict]]:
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
                "userType": "external",
                "version": "agent-session-kit-1.1",
                "message": message,
            }
        )
        parent_uuid = rec_uuid
    return session_uuid, records


def _emit_codex_records(
    ir: SessionIR,
    redact: bool,
    *,
    model_provider: str = "bifrost",
    cli_version: str = CODEX_TARGET_CLI_VERSION,
) -> tuple[str, list[dict]]:
    session_uuid = str(uuid.uuid4())
    now = _iso_now()
    meta_payload: dict = {
        "id": session_uuid,
        "session_id": session_uuid,
        "timestamp": now,
        "cwd": ir.cwd or os.getcwd(),
        "originator": "codex_exec",
        "cli_version": cli_version,
        "source": "exec",
    }
    if model_provider:
        meta_payload["model_provider"] = model_provider
    if ir.model:
        meta_payload["model"] = ir.model

    records: list[dict] = [
        {
            "timestamp": now,
            "ordinal": 0,
            "type": "session_meta",
            "payload": meta_payload,
        }
    ]
    ordinal = 1
    for turn in ir.turns:
        ts = turn.timestamp or now
        text = redact_text(turn.text) if redact else turn.text
        content_type = "input_text" if turn.role == "user" else "output_text"
        records.append(
            {
                "timestamp": ts,
                "ordinal": ordinal,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": turn.role,
                    "content": [{"type": content_type, "text": text}],
                },
            }
        )
        ordinal += 1
    return session_uuid, records


def _emit_qwen_family_records(ir: SessionIR, redact: bool) -> tuple[str, list[dict]]:
    """Emit linear ChatRecord JSONL matching QwenLM/qwen-code (and GigaCode fork) schema."""
    session_uuid = str(uuid.uuid4())
    parent_uuid: str | None = None
    records: list[dict] = []
    cwd = ir.cwd or os.getcwd()
    for turn in ir.turns:
        text = redact_text(turn.text) if redact else turn.text
        if not text.strip():
            continue
        rec_uuid = str(uuid.uuid4())
        ts = turn.timestamp or _iso_now()
        msg_role = "user" if turn.role == "user" else "model"
        rec: dict = {
            "uuid": rec_uuid,
            "parentUuid": parent_uuid,
            "sessionId": session_uuid,
            "timestamp": ts,
            "type": turn.role,
            "cwd": cwd,
            "version": f"agent-session-kit-{__version__}",
            "gitBranch": ir.git_branch or "",
            "message": {
                "role": msg_role,
                "parts": [{"text": text}],
            },
        }
        if turn.role == "assistant" and (turn.model or ir.model):
            rec["model"] = turn.model or ir.model
        records.append(rec)
        parent_uuid = rec_uuid
    return session_uuid, records


def convert_session(
    source_agent: str,
    target_agent: str,
    input_path: str,
    output_path: str,
    *,
    redact: bool = False,
    max_turns: int | None = None,
    model_provider: str = "bifrost",
) -> ConversionReport:
    """Best-effort experimental conversion into Codex, Claude Code, Qwen Code, or GigaCode JSONL transcripts."""
    if source_agent not in CONVERTIBLE_SOURCES:
        raise ValueError(
            f"Unsupported conversion source {source_agent!r}; expected one of {CONVERTIBLE_SOURCES}."
        )
    if target_agent not in CONVERTIBLE_TARGETS:
        raise ValueError(
            f"Unsupported conversion target {target_agent!r}; expected one of {CONVERTIBLE_TARGETS}."
        )
    if source_agent == target_agent:
        raise ValueError("Source and target agent must differ; use `pack`/`restore` for same-agent moves.")
    if max_turns is not None and max_turns <= 0:
        raise ValueError("max_turns must be a positive integer.")

    in_abs = os.path.abspath(os.path.expanduser(input_path))
    if not os.path.isfile(in_abs):
        raise FileNotFoundError(f"Input transcript not found: {in_abs}")

    ir = parse_session(source_agent, in_abs)
    if max_turns is not None and len(ir.turns) > max_turns:
        trimmed = len(ir.turns) - max_turns
        ir.turns = ir.turns[-max_turns:]
        ir.note_dropped("earlier_turns_trimmed", trimmed)

    resume_hint = ""
    extra_warnings: list[str] = []
    if target_agent == "claude":
        session_id, records = _emit_claude_records(ir, redact=redact)
        eff_cwd = ir.cwd or os.getcwd()
        escaped_cwd = escape_project_dir(eff_cwd)
        resume_hint = (
            f"Place under ~/.claude/projects/{escaped_cwd}/{session_id}.jsonl and run "
            f"(from {eff_cwd}): claude --resume {session_id}"
        )
    elif target_agent in QWEN_FAMILY_AGENTS:
        session_id, records = _emit_qwen_family_records(ir, redact=redact)
        eff_cwd = ir.cwd or os.getcwd()
        escaped_cwd = escape_project_dir(eff_cwd)
        dot_root = ".qwen" if target_agent == "qwen" else ".gigacode"
        cli_bin = "qwen" if target_agent == "qwen" else "gigacode"
        resume_hint = (
            f"Place under ~/{dot_root}/projects/{escaped_cwd}/chats/{session_id}.jsonl and run "
            f"(from {eff_cwd}): {cli_bin} --resume {session_id}"
        )
        extra_warnings.append(
            f"Target `{target_agent}` ChatRecord JSONL is schema-verified against QwenLM/qwen-code "
            "ChatRecordingService (no `.runtime.json` fabricated); verify `--resume` on your local CLI version."
        )
    else:
        session_id, records = _emit_codex_records(
            ir, redact=redact, model_provider=model_provider.strip()
        )
        now_utc = dt.datetime.now(dt.timezone.utc)
        rel_dir = os.path.join("sessions", now_utc.strftime("%Y"), now_utc.strftime("%m"), now_utc.strftime("%d"))
        fname = f"rollout-{now_utc.strftime('%Y-%m-%dT%H-%M-%S')}-{session_id}.jsonl"
        resume_hint = (
            f"Place under ~/.codex/{rel_dir}/{fname} and run: "
            f"codex exec resume {session_id} \"<prompt>\""
        )

    out_abs = os.path.abspath(os.path.expanduser(output_path))
    serialized_lines: list[str] = []
    for rec in records:
        line = json.dumps(rec, ensure_ascii=False)
        try:
            line.encode("utf-8")
        except UnicodeEncodeError:
            line = line.encode("utf-8", errors="replace").decode("utf-8")
            ir.note_dropped("lone_surrogate_sanitized")
        serialized_lines.append(line)
    payload_bytes = ("\n".join(serialized_lines) + ("\n" if serialized_lines else "")).encode("utf-8")
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)
    with open(out_abs, "wb") as fh:
        fh.write(payload_bytes)
    os.chmod(out_abs, 0o600)

    warnings = [
        "EXPERIMENTAL: text conversation turns are preserved, while agent-specific tool-call schemas, "
        "provider thinking signatures, and encrypted reasoning blocks are intentionally dropped.",
        *extra_warnings,
    ]
    if not ir.turns:
        warnings.append("Input transcript contained zero extractable user/assistant text turns.")

    return ConversionReport(
        source_agent=source_agent,
        target_agent=target_agent,
        source_path=in_abs,
        output_path=out_abs,
        turns_converted=len(ir.turns),
        session_id=session_id,
        resume_hint=resume_hint,
        dropped_items=dict(ir.dropped_items),
        warnings=warnings,
    )
