"""Data-driven Convergence & Oscillation Tracker for autonomous agent loops (Management-by-Exception).

Replaces artificial fixed cycle caps (e.g. `Cycle <= 2`) with deterministic state transitions:
  - CONTINUE: measurable progress without oscillation, regression, or stuck oracle errors.
  - CONVERGED: clean green oracle + zero open defects, OR zero state delta (plateau).
  - EXCEPTION: irreversible action, A->B->A state oscillation, green->red regression,
               reopened previously fixed defects, or >=3 consecutive identical oracle errors.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Iterator

from .redact import redact_text
from .signing import verify_human_authority

CYCLE_SCHEMA_VERSION = 1
DEFAULT_CYCLE_PATH = os.path.expanduser(
    os.environ.get("ASKIT_CYCLE_PATH", ".ai/cycle.json")
)
STUCK_ORACLE_THRESHOLD = 3
_WS_RE = re.compile(r"\s+")
_ENV_MISSING_RE = re.compile(
    r"(?:ModuleNotFoundError:\s*No module named\b|"
    r"command not found\b|"
    r"not found in PATH\b|"
    r"Cannot find module\b|"
    r"AgentSetupTimeoutError\b)",
    re.IGNORECASE,
)


def detect_env_missing(oracle_stderr: str) -> bool:
    """Return True when oracle stderr indicates a missing runtime dependency or setup binary."""
    return bool(oracle_stderr and _ENV_MISSING_RE.search(oracle_stderr))


def _now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def _sha256_text(text: str) -> str:
    norm = _WS_RE.sub(" ", text.strip())
    return _sha256_bytes(norm.encode("utf-8")) if norm else ""


def _file_sha256(path: str | Path) -> str:
    p = Path(os.path.expanduser(str(path)))
    if not p.is_file():
        raise FileNotFoundError(f"Artifact file not found: {p}")
    return _sha256_bytes(p.read_bytes())


@contextlib.contextmanager
def _cycle_lock(path: str | Path) -> Iterator[None]:
    p = Path(os.path.expanduser(str(path))).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    lock_path = p.parent / f".{p.name}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _default_state(name: str = "default") -> dict[str, Any]:
    return {
        "schema_version": CYCLE_SCHEMA_VERSION,
        "name": name,
        "updated_utc": _now_utc(),
        "cycles": [],
    }


def load_cycle_state(path: str | Path) -> dict[str, Any]:
    p = Path(os.path.expanduser(str(path)))
    if not p.is_file():
        return _default_state(p.stem or "default")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Corrupt cycle JSON (expected object): {p}")
    sv = data.get("schema_version", 1)
    if isinstance(sv, bool) or not isinstance(sv, int) or sv < 1 or sv > CYCLE_SCHEMA_VERSION:
        raise ValueError(f"Unsupported cycle schema_version={sv!r} (max {CYCLE_SCHEMA_VERSION}): {p}")
    cycles = data.get("cycles")
    if not isinstance(cycles, list) or any(not isinstance(c, dict) for c in cycles):
        raise ValueError(f"Corrupt cycles list in {p}")
    return data


def _save_unlocked(path: str | Path, data: dict[str, Any]) -> Path:
    p = Path(os.path.expanduser(str(path))).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    data["schema_version"] = CYCLE_SCHEMA_VERSION
    data["updated_utc"] = _now_utc()
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".cycle.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return p


def record_cycle(
    path: str | Path,
    *,
    artifact_path: str | None = None,
    artifact_hash: str | None = None,
    defects: list[str] | None = None,
    oracle_exit: int = 0,
    oracle_stderr: str = "",
    env_missing: bool = False,
    irreversible: bool = False,
    contract_path: str | None = None,
    note: str = "",
    extensions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record one iteration and deterministically compute CONTINUE | CONVERGED | ENV_MISSING | EXCEPTION."""
    if artifact_path and artifact_hash:
        raise ValueError("Specify either artifact_path or artifact_hash, not both.")
    if artifact_path:
        art_hash = _file_sha256(artifact_path)
    elif artifact_hash and artifact_hash.strip():
        art_hash = redact_text(artifact_hash.strip())
    else:
        raise ValueError("Provide either --artifact <file> or --artifact-hash <sha>.")
    if extensions is not None and not isinstance(extensions, dict):
        raise ValueError("extensions must be a JSON object.")

    c_path_str = ""
    c_hash = ""
    if contract_path:
        c_hash = _file_sha256(contract_path)
        c_path_str = os.path.basename(os.path.expanduser(contract_path))

    norm_defects = sorted({redact_text(d.strip()) for d in (defects or []) if d and d.strip()})
    def_hash = _sha256_bytes(json.dumps(norm_defects, ensure_ascii=False).encode("utf-8")) if norm_defects else "empty"
    err_hash = _sha256_text(redact_text(oracle_stderr)) if oracle_exit != 0 and oracle_stderr.strip() else ""
    clean_note = redact_text(note.strip())

    with _cycle_lock(path):
        data = load_cycle_state(path)
        history: list[dict[str, Any]] = data["cycles"]
        prev = history[-1] if history else None
        if prev is not None and prev.get("decision") == "EXCEPTION" and not prev.get("acknowledged"):
            raise ValueError(
                f"Cycle is halted on unacknowledged EXCEPTION at cycle {prev['cycle']} ({prev['reason']}); "
                "run `askit cycle ack --actor <id> --reason <text>` before recording a new cycle."
            )

        # Format-agnostic contract integrity check (works for Markdown, OpenSpec, Spec Kit, Lean, Inspect AI).
        # Contract mutations or omission ALWAYS trigger EXCEPTION; approval happens strictly via `ack_cycle`.
        prev_contract_hash = next(
            (str(c.get("contract_sha256")) for c in reversed(history) if c.get("contract_sha256")),
            "",
        )
        contract_omitted = bool(prev_contract_hash and not c_hash)
        contract_mutated = bool(c_hash and prev_contract_hash and c_hash != prev_contract_hash)

        cycle_num = len(history) + 1
        prev_defects = set(prev.get("defects") or []) if prev else set()
        curr_defects = set(norm_defects)

        # Track defects that were seen in earlier cycles and later fixed (resolved)
        ever_resolved: set[str] = set()
        for i in range(1, len(history)):
            before = set(history[i - 1].get("defects") or [])
            after = set(history[i].get("defects") or [])
            ever_resolved |= (before - after)
        reopened = sorted(curr_defects & ever_resolved)
        fixed_since_prev = sorted(prev_defects - curr_defects)
        added_since_prev = sorted(curr_defects - prev_defects)

        state_key = (art_hash, def_hash)
        prev_key = (prev.get("artifact_hash"), prev.get("defect_set_hash")) if prev is not None else None
        earlier_keys = [(c.get("artifact_hash"), c.get("defect_set_hash")) for c in history[:-1]]

        # Consecutive identical non-zero oracle stderr hashes (including current)
        same_err_streak = 0
        if oracle_exit != 0 and err_hash:
            same_err_streak = 1
            for c in reversed(history):
                if c.get("oracle_exit", 0) != 0 and c.get("oracle_stderr_hash") == err_hash:
                    same_err_streak += 1
                else:
                    break

        is_env_missing = bool(env_missing) or (oracle_exit != 0 and detect_env_missing(oracle_stderr))

        decision = "CONTINUE"
        reason = "progress"
        if irreversible:
            decision = "EXCEPTION"
            reason = "irreversible_action_requires_human_go"
        elif contract_omitted:
            decision = "EXCEPTION"
            reason = "contract_omitted_after_pinning"
        elif contract_mutated:
            decision = "EXCEPTION"
            reason = "contract_mutated_without_approval"
        elif is_env_missing:
            decision = "ENV_MISSING"
            reason = "environment_dependency_missing"
        elif prev_key != state_key and state_key in earlier_keys:
            decision = "EXCEPTION"
            reason = "oscillation_detected_A_to_B_to_A"
        elif prev is not None and prev.get("oracle_exit") == 0 and oracle_exit != 0:
            decision = "EXCEPTION"
            reason = "oracle_regression_green_to_red"
        elif reopened:
            decision = "EXCEPTION"
            reason = f"reopened_previously_fixed_defects:{','.join(reopened)}"
        elif same_err_streak >= STUCK_ORACLE_THRESHOLD:
            decision = "EXCEPTION"
            reason = f"stuck_oracle_stderr_repeated_{same_err_streak}x"
        elif oracle_exit == 0 and not norm_defects:
            decision = "CONVERGED"
            reason = "clean_green_zero_defects"
        elif prev_key == state_key:
            decision = "EXCEPTION"
            reason = "stuck_no_progress_red_oracle" if oracle_exit != 0 else "stalled_plateau_with_open_defects"

        entry: dict[str, Any] = {
            "cycle": cycle_num,
            "timestamp_utc": _now_utc(),
            "decision": decision,
            "reason": reason,
            "artifact_hash": art_hash,
            "defects": norm_defects,
            "defect_set_hash": def_hash,
            "fixed_since_prev": fixed_since_prev,
            "added_since_prev": added_since_prev,
            "reopened": reopened,
            "oracle_exit": int(oracle_exit),
            "oracle_stderr_hash": err_hash,
            "env_missing": is_env_missing,
            "irreversible": bool(irreversible),
        }
        if c_hash:
            entry["contract_path"] = c_path_str
            entry["contract_sha256"] = c_hash
        if clean_note:
            entry["note"] = clean_note
        if extensions is not None:
            entry["extensions"] = extensions
        history.append(entry)
        _save_unlocked(path, data)
        return entry


def ack_cycle(
    path: str | Path,
    *,
    actor: str,
    reason: str,
    signature_file: str | None = None,
    allowed_signers: str | None = None,
) -> dict[str, Any]:
    """Explicitly acknowledge a sticky EXCEPTION (optionally SSH-signed in team mode)."""
    clean_actor = redact_text(actor.strip())
    clean_reason = redact_text(reason.strip())
    if not clean_actor:
        raise ValueError("ack_cycle requires non-empty --actor.")
    if len(clean_reason) < 4:
        raise ValueError("ack_cycle requires non-empty --reason (>=4 chars).")

    with _cycle_lock(path):
        data = load_cycle_state(path)
        history: list[dict[str, Any]] = data["cycles"]
        if not history:
            raise ValueError("No cycles recorded; nothing to acknowledge.")
        last = history[-1]
        if last.get("decision") != "EXCEPTION":
            raise ValueError(f"Latest cycle #{last['cycle']} is {last.get('decision')}, not EXCEPTION.")
        if last.get("acknowledged"):
            raise ValueError(f"Cycle #{last['cycle']} EXCEPTION is already acknowledged.")
        sig_info = verify_human_authority(
            kind="cycle_ack",
            fields={
                "cycle": last["cycle"],
                "artifact_hash": last.get("artifact_hash", ""),
                "contract_sha256": last.get("contract_sha256", ""),
                "reason": clean_reason,
            },
            principal=clean_actor,
            signature_file=signature_file,
            allowed_signers=allowed_signers,
        )
        last["acknowledged"] = True
        last["ack"] = {
            "actor": clean_actor,
            "reason": clean_reason,
            "timestamp_utc": _now_utc(),
            "signature": sig_info,
        }
        _save_unlocked(path, data)
        return last


def reset_cycle_state(path: str | Path) -> Path:
    with _cycle_lock(path):
        p = Path(os.path.expanduser(str(path)))
        return _save_unlocked(p, _default_state(p.stem or "default"))


def format_cycle_status(path: str | Path) -> str:
    data = load_cycle_state(path)
    cycles = data.get("cycles") or []
    if not cycles:
        return f"[cycle:{data.get('name', 'default')} count=0 status=EMPTY file={path}]\n"
    last = cycles[-1]
    lines = [
        f"[cycle:{data.get('name', 'default')} count={len(cycles)} "
        f"decision={last['decision']} reason={last['reason']} "
        f"defects={len(last.get('defects') or [])} oracle_exit={last.get('oracle_exit', 0)} file={path}]"
    ]
    for c in cycles[-8:]:
        lines.append(
            f"- cycle {c['cycle']}: **{c['decision']}** ({c['reason']}) | "
            f"art=`{c['artifact_hash']}` | defects={len(c.get('defects') or [])} | oracle={c.get('oracle_exit', 0)}"
        )
    return "\n".join(lines) + "\n"
