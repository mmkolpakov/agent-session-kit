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

CYCLE_SCHEMA_VERSION = 1
DEFAULT_CYCLE_PATH = os.path.expanduser(
    os.environ.get("ASKIT_CYCLE_PATH", ".ai/cycle.json")
)
STUCK_ORACLE_THRESHOLD = 3
_WS_RE = re.compile(r"\s+")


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
    irreversible: bool = False,
    note: str = "",
) -> dict[str, Any]:
    """Record one iteration and deterministically compute CONTINUE | CONVERGED | EXCEPTION."""
    if artifact_path and artifact_hash:
        raise ValueError("Specify either artifact_path or artifact_hash, not both.")
    if artifact_path:
        art_hash = _file_sha256(artifact_path)
    elif artifact_hash and artifact_hash.strip():
        art_hash = redact_text(artifact_hash.strip())
    else:
        raise ValueError("Provide either --artifact <file> or --artifact-hash <sha>.")

    norm_defects = sorted({redact_text(d.strip()) for d in (defects or []) if d and d.strip()})
    def_hash = _sha256_bytes(json.dumps(norm_defects, ensure_ascii=False).encode("utf-8")) if norm_defects else "empty"
    err_hash = _sha256_text(redact_text(oracle_stderr)) if oracle_exit != 0 and oracle_stderr.strip() else ""
    clean_note = redact_text(note.strip())

    with _cycle_lock(path):
        data = load_cycle_state(path)
        history: list[dict[str, Any]] = data["cycles"]
        cycle_num = len(history) + 1
        prev = history[-1] if history else None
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

        decision = "CONTINUE"
        reason = "progress"
        if irreversible:
            decision = "EXCEPTION"
            reason = "irreversible_action_requires_human_go"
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

        entry = {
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
            "irreversible": bool(irreversible),
        }
        if clean_note:
            entry["note"] = clean_note
        history.append(entry)
        _save_unlocked(path, data)
        return entry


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
