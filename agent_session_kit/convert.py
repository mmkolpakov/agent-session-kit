"""Level 3 portability (EXPERIMENTAL): best-effort JSONL conversion across Codex, Claude Code, Qwen Code, and GigaCode."""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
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
    installed_path: str = ""


def _iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _emit_claude_records(ir: SessionIR, redact: bool, *, cwd_override: str | None = None) -> tuple[str, list[dict]]:
    session_uuid = str(uuid.uuid4())
    parent_uuid: str | None = None
    records: list[dict] = []
    cwd = cwd_override or ir.cwd or os.getcwd()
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
    model_provider: str | None = None,
    cli_version: str = CODEX_TARGET_CLI_VERSION,
    cwd_override: str | None = None,
) -> tuple[str, list[dict]]:
    session_uuid = str(uuid.uuid4())
    now = _iso_now()
    meta_payload: dict = {
        "id": session_uuid,
        "session_id": session_uuid,
        "timestamp": now,
        "cwd": cwd_override or ir.cwd or os.getcwd(),
        "originator": "codex_exec",
        "cli_version": cli_version,
        "source": "exec",
    }
    eff_provider = (
        model_provider
        if model_provider is not None
        else os.environ.get("AGENT_MODEL_PROVIDER", "").strip()
    )
    if eff_provider:
        meta_payload["model_provider"] = eff_provider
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


def _emit_qwen_family_records(ir: SessionIR, redact: bool, *, cwd_override: str | None = None) -> tuple[str, list[dict]]:
    """Emit linear ChatRecord JSONL matching QwenLM/qwen-code (and GigaCode fork) schema."""
    session_uuid = str(uuid.uuid4())
    parent_uuid: str | None = None
    records: list[dict] = []
    cwd = cwd_override or ir.cwd or os.getcwd()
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


def _atomic_write_private(dest_path: str, payload_bytes: bytes, *, force: bool = True, check_home_root: str | None = None) -> None:
    """Atomically write bytes with 0o600 permissions, refusing symlinks and root escapes."""
    dest_abs = os.path.abspath(dest_path)
    if check_home_root is not None:
        root_real = os.path.realpath(check_home_root)
        # Ensure no intermediate directory inside root is a symlink
        rel_parts = os.path.relpath(dest_abs, os.path.abspath(check_home_root)).split(os.sep)
        if any(p in ("", ".", "..") for p in rel_parts):
            raise ValueError(f"Install target escapes target_home: {dest_abs}")
        walk = os.path.abspath(check_home_root)
        for seg in rel_parts[:-1]:
            walk = os.path.join(walk, seg)
            if os.path.islink(walk):
                raise ValueError(f"Refusing to install through symlinked directory: {walk}")
        os.makedirs(os.path.dirname(dest_abs), mode=0o700, exist_ok=True)
        parent_real = os.path.realpath(os.path.dirname(dest_abs))
        if os.path.commonpath([root_real, parent_real]) != root_real:
            raise ValueError(f"Resolved install directory escapes target_home: {parent_real}")
    else:
        os.makedirs(os.path.dirname(dest_abs), exist_ok=True)

    if os.path.islink(dest_abs):
        raise ValueError(f"Refusing to write to symlink destination: {dest_abs}")
    if os.path.exists(dest_abs) and not force:
        raise FileExistsError(f"Destination already exists (pass --force to overwrite): {dest_abs}")

    fd, tmp_path = tempfile.mkstemp(prefix=".askit-conv-", dir=os.path.dirname(dest_abs))
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        if os.path.islink(dest_abs):
            raise ValueError(f"Refusing to replace symlink destination: {dest_abs}")
        os.replace(tmp_path, dest_abs)
        tmp_path = ""
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def convert_session(
    source_agent: str,
    target_agent: str,
    input_path: str,
    output_path: str | None = None,
    *,
    redact: bool = False,
    max_turns: int | None = None,
    model_provider: str | None = None,
    target_cwd: str | None = None,
    install: bool = False,
    target_home: str | None = None,
    force: bool = False,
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
    if not output_path and not install:
        raise ValueError("Provide output_path (--out) and/or install=True (--install).")

    in_abs = os.path.abspath(os.path.expanduser(input_path))
    if not os.path.isfile(in_abs):
        raise FileNotFoundError(f"Input transcript not found: {in_abs}")

    ir = parse_session(source_agent, in_abs)
    if max_turns is not None and len(ir.turns) > max_turns:
        trimmed = len(ir.turns) - max_turns
        ir.turns = ir.turns[-max_turns:]
        ir.note_dropped("earlier_turns_trimmed", trimmed)

    resolved_target_cwd = (
        os.path.abspath(os.path.expanduser(target_cwd)) if target_cwd else None
    )
    eff_cwd = resolved_target_cwd or ir.cwd or os.getcwd()
    escaped_cwd = escape_project_dir(eff_cwd)
    resolved_home = os.path.abspath(os.path.expanduser(target_home or "~"))

    resume_hint = ""
    extra_warnings: list[str] = []
    canonical_rel_parts: tuple[str, ...] = ()
    if target_agent == "claude":
        session_id, records = _emit_claude_records(ir, redact=redact, cwd_override=eff_cwd)
        canonical_rel_parts = (".claude", "projects", escaped_cwd, f"{session_id}.jsonl")
        resume_hint = (
            f"Run (from {eff_cwd}): claude --resume {session_id}"
            if install
            else f"Place under ~/.claude/projects/{escaped_cwd}/{session_id}.jsonl and run "
            f"(from {eff_cwd}): claude --resume {session_id}"
        )
    elif target_agent in QWEN_FAMILY_AGENTS:
        session_id, records = _emit_qwen_family_records(ir, redact=redact, cwd_override=eff_cwd)
        dot_root = ".qwen" if target_agent == "qwen" else ".gigacode"
        cli_bin = "qwen" if target_agent == "qwen" else "gigacode"
        canonical_rel_parts = (dot_root, "projects", escaped_cwd, "chats", f"{session_id}.jsonl")
        resume_hint = (
            f"Run (from {eff_cwd}): {cli_bin} --resume {session_id}"
            if install
            else f"Place under ~/{dot_root}/projects/{escaped_cwd}/chats/{session_id}.jsonl and run "
            f"(from {eff_cwd}): {cli_bin} --resume {session_id}"
        )
        if target_agent == "qwen":
            extra_warnings.append(
                "Target `qwen` ChatRecord JSONL is live-verified on @qwen-code/qwen-code 0.31+ "
                "(no `.runtime.json` fabricated); ensure you run `qwen --resume` from the matching cwd."
            )
        else:
            extra_warnings.append(
                "Target `gigacode` ChatRecord JSONL is live-verified against gigacode-cli 26.11+ "
                "`sessions list` and native `SessionService.loadSession()` (no `.runtime.json` fabricated); "
                "ensure you run `gigacode --resume` from the matching cwd."
            )
    else:
        session_id, records = _emit_codex_records(
            ir,
            redact=redact,
            model_provider=model_provider.strip() if model_provider is not None else None,
            cwd_override=eff_cwd,
        )
        now_utc = dt.datetime.now(dt.timezone.utc)
        fname = f"rollout-{now_utc.strftime('%Y-%m-%dT%H-%M-%S')}-{session_id}.jsonl"
        canonical_rel_parts = (
            ".codex",
            "sessions",
            now_utc.strftime("%Y"),
            now_utc.strftime("%m"),
            now_utc.strftime("%d"),
            fname,
        )
        rel_dir = os.path.join("sessions", now_utc.strftime("%Y"), now_utc.strftime("%m"), now_utc.strftime("%d"))
        resume_hint = (
            f'Run: codex exec resume {session_id} "<prompt>"'
            if install
            else f"Place under ~/.codex/{rel_dir}/{fname} and run: "
            f'codex exec resume {session_id} "<prompt>"'
        )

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

    out_abs = ""
    if output_path:
        out_abs = os.path.abspath(os.path.expanduser(output_path))
        _atomic_write_private(out_abs, payload_bytes, force=True)

    installed_path = ""
    if install:
        install_dest = os.path.join(resolved_home, *canonical_rel_parts)
        _atomic_write_private(
            install_dest,
            payload_bytes,
            force=force,
            check_home_root=resolved_home,
        )
        installed_path = os.path.abspath(install_dest)
        if not out_abs:
            out_abs = installed_path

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
        installed_path=installed_path,
    )
