"""Content-addressed multi-file audit freshness tracker (`askit audit`).

Prevents stale review/pool verdicts after structural edits across coupled artifacts
(e.g. `.tex` + `supplement.tex` + `cover-letter.md` + code + renders):
- Stores receipts in `.ai/audits.json` (`0600`, sidecar `.audits.json.lock` via `fcntl.flock`, atomic replace).
- Computes a reproducible content-addressed `receipt_id` from `(name, tier, verdict, inputs, excludes, files.sha256)`
  (excluding checkout-local `mtime_ns` / timestamps).
- Full re-hash in `check_audits(..., fast_hook=False)` (`askit audit check [--strict]`).
- Bounded lock-free `stat()` + hash-confirm fast-path (`fast_hook=True`) for `askit prompt-hook`:
  silent when all receipts are FRESH+PASS; surfaces `audit:STALE(...)` / `audit:FAIL(...)` / `audit:DEFER(...)`.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, Iterator

from .redact import redact_text

AUDIT_SCHEMA_VERSION = 1
DEFAULT_AUDITS_REL = ".ai/audits.json"
AUDIT_TIERS = (1, 2, 3)
AUDIT_VERDICTS = ("PASS", "FAIL", "DEFER", "UNVERIFIED")
DEFAULT_ORACLE_TIMEOUT_S = 120
MAX_ORACLE_TIMEOUT_S = 3600
MAX_COVERAGE_AXES = 24
_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z")
_AXIS_RE = re.compile(r"\A[A-Za-z0-9_.:/-]{1,48}\Z")
_DIGEST_RE = re.compile(r"\A(?:sha256:)?[0-9a-fA-F]{16,128}\Z")
_GLOB_CHARS = ("*", "?", "[")

DEFAULT_EXCLUDE_DIRS = frozenset({".git", ".ai", "__pycache__", "node_modules", ".venv", "venv"})
DEFAULT_EXCLUDE_GLOBS = ("*~", ".*.swp", ".DS_Store")

HOOK_DEFAULT_MAX_FILES = 256
HOOK_DEFAULT_MAX_BYTES = 8 * 1024 * 1024
HOOK_DEFAULT_DEADLINE_S = 0.08


def _now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_name(name: str) -> str:
    clean = str(name or "").strip()
    if not _NAME_RE.match(clean):
        raise ValueError(
            f"Invalid audit name {name!r}: use 1-64 chars matching [A-Za-z0-9][A-Za-z0-9_.:-]*."
        )
    return clean


def _validate_tier(tier: int) -> int:
    if isinstance(tier, bool) or int(tier) not in AUDIT_TIERS:
        raise ValueError(f"Invalid audit tier {tier!r}: expected one of 1, 2, 3.")
    return int(tier)


def _validate_verdict(verdict: str) -> str:
    v = str(verdict or "").strip().upper()
    if v not in AUDIT_VERDICTS:
        raise ValueError(f"Invalid audit verdict {verdict!r}: expected one of {', '.join(AUDIT_VERDICTS)}.")
    return v


def _normalize_pattern(raw: str) -> str:
    s = unicodedata.normalize("NFC", str(raw or "").strip().replace("\\", "/"))
    while s.startswith("./"):
        s = s[2:]
    s = s.rstrip("/")
    if not s:
        raise ValueError("Audit input/exclude pattern must be non-empty.")
    if s.startswith("/") or (len(s) >= 2 and s[1] == ":"):
        raise ValueError(f"Absolute path not allowed in audit inputs: {raw!r} (use paths relative to root).")
    parts = [p for p in s.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"Parent-directory traversal ('..') not allowed in audit inputs: {raw!r}.")
    return "/".join(parts)


def _is_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in _GLOB_CHARS)


def _match_glob(relpath: str, pattern: str) -> bool:
    """POSIX path glob matcher supporting `*`, `?`, `[...]`, and `**` segment wildcards."""
    p_parts = pattern.split("/")
    r_parts = relpath.split("/")

    def _rec(pi: int, ri: int) -> bool:
        while pi < len(p_parts):
            tok = p_parts[pi]
            if tok == "**":
                while pi + 1 < len(p_parts) and p_parts[pi + 1] == "**":
                    pi += 1
                if pi == len(p_parts) - 1:
                    return True
                for k in range(ri, len(r_parts) + 1):
                    if _rec(pi + 1, k):
                        return True
                return False
            if ri >= len(r_parts):
                return False
            if not fnmatch.fnmatchcase(r_parts[ri], tok):
                return False
            pi += 1
            ri += 1
        return ri == len(r_parts)

    return _rec(0, 0)


def _dir_is_excluded(d_rel: str, d_norm: str, excludes: list[str]) -> bool:
    if d_norm in DEFAULT_EXCLUDE_DIRS:
        return True
    for pat in DEFAULT_EXCLUDE_GLOBS:
        if fnmatch.fnmatchcase(d_norm, pat):
            return True
    for ex in excludes:
        if "/" not in ex:
            if fnmatch.fnmatchcase(d_norm, ex):
                return True
        else:
            if _match_glob(d_rel, ex):
                return True
            if ex.endswith("/**") and _match_glob(d_rel, ex[:-3]):
                return True
    return False


def _is_excluded_rel(relpath: str, excludes: list[str]) -> bool:
    norm = unicodedata.normalize("NFC", relpath)
    parts = norm.split("/")
    for idx, p in enumerate(parts[:-1]):
        prefix = "/".join(parts[: idx + 1])
        if _dir_is_excluded(prefix, p, excludes):
            return True
    base = parts[-1]
    for pat in DEFAULT_EXCLUDE_GLOBS:
        if fnmatch.fnmatchcase(base, pat):
            return True
    for pat in excludes:
        if "/" in pat:
            if _match_glob(norm, pat):
                return True
        else:
            if fnmatch.fnmatchcase(base, pat) or any(fnmatch.fnmatchcase(p, pat) for p in parts):
                return True
    return False


def _open_contained_nofollow(root: Path, relpath: str) -> int:
    """Atomically traverse `root / relpath` with O_DIRECTORY|O_NOFOLLOW per segment; returns leaf fd."""
    if not isinstance(relpath, str) or not relpath or relpath.startswith("/") or "\x00" in relpath or "\\" in relpath:
        raise ValueError(f"Invalid relative path: {relpath!r}")
    root_res = root.resolve()
    segs = relpath.split("/")
    if any(not s or s in (".", "..") for s in segs):
        raise ValueError(f"Invalid relative path: {relpath!r}")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    dfd = os.open(str(root_res), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        for seg in segs[:-1]:
            next_fd = os.open(seg, dir_flags, dir_fd=dfd)
            os.close(dfd)
            dfd = next_fd
        leaf_fd = os.open(segs[-1], file_flags, dir_fd=dfd)
        return leaf_fd
    finally:
        os.close(dfd)


def _resolve_contained_file(root: Path, relpath: str) -> Path | None:
    """Check `root / relpath` safely via dir_fd traversal; returns Path if regular and contained, else None."""
    root_res = root.resolve()
    try:
        fd = _open_contained_nofollow(root_res, relpath)
    except (OSError, ValueError):
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
    finally:
        os.close(fd)
    return root_res.joinpath(*relpath.split("/"))


def _hash_contained_file(root: Path, relpath: str, *, max_bytes_left: int | None = None) -> tuple[str, int, int]:
    """Open `root / relpath` atomically (dir_fd + O_NOFOLLOW at every component) and return `(sha256, size, mtime_ns)`."""
    try:
        fd = _open_contained_nofollow(root, relpath)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"Refusing to hash symlink or non-directory component: {relpath}") from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Not a regular file: {relpath}")
        if max_bytes_left is not None and st.st_size > max_bytes_left:
            raise OverflowError("byte_budget_exceeded")
        h = hashlib.sha256()
        bytes_read = 0
        with os.fdopen(fd, "rb", closefd=False) as fh:
            while True:
                buf = fh.read(65536)
                if not buf:
                    break
                bytes_read += len(buf)
                if max_bytes_left is not None and bytes_read > max_bytes_left:
                    raise OverflowError("byte_budget_exceeded")
                h.update(buf)
        return h.hexdigest(), bytes_read, int(st.st_mtime_ns)
    finally:
        os.close(fd)


def _walk_pruned_files(
    root: Path,
    excludes: list[str],
    *,
    max_files: int | None = None,
    deadline: float | None = None,
) -> list[str]:
    """Walk `root` with immediate directory pruning so ignored trees are never entered."""
    found: list[str] = []
    root_str = str(root.resolve())
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True, followlinks=False):
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("deadline_exceeded")
        rel_dir = os.path.relpath(dirpath, root_str)
        rel_prefix = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        rel_prefix_nfc = unicodedata.normalize("NFC", rel_prefix)
        pruned: list[str] = []
        for d in sorted(dirnames):
            d_full = os.path.join(dirpath, d)
            if os.path.islink(d_full):
                continue
            d_norm = unicodedata.normalize("NFC", d)
            d_rel_nfc = f"{rel_prefix_nfc}/{d_norm}" if rel_prefix_nfc else d_norm
            if _dir_is_excluded(d_rel_nfc, d_norm, excludes):
                continue
            pruned.append(d)
        dirnames[:] = pruned
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("deadline_exceeded")
        for idx, fn in enumerate(sorted(filenames)):
            if deadline is not None and (idx & 31) == 0 and time.monotonic() > deadline:
                raise TimeoutError("deadline_exceeded")
            rel = f"{rel_prefix}/{fn}" if rel_prefix else fn
            if _is_excluded_rel(rel, excludes):
                continue
            full = os.path.join(dirpath, fn)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            found.append(rel)
            if max_files is not None and len(found) > max_files:
                raise OverflowError("file_budget_exceeded")
    found.sort()
    return found


def _expand_inputs(
    root: Path,
    inputs: list[str],
    excludes: list[str],
    *,
    max_files: int | None = None,
    deadline: float | None = None,
) -> tuple[list[str], list[str], set[str], list[str]]:
    """Expand normalized inputs under `root`.

    Returns `(all_relpaths, empty_inputs, glob_matched_relpaths, literal_inputs)`.
    """
    literals: list[str] = []
    globs: list[str] = []
    for pat in inputs:
        if _is_glob(pat):
            globs.append(pat)
        else:
            literals.append(pat)

    matched: set[str] = set()
    glob_matched: set[str] = set()
    empty_inputs: list[str] = []

    for lit in literals:
        if _is_excluded_rel(lit, excludes):
            empty_inputs.append(lit)
            continue
        if _resolve_contained_file(root, lit) is not None:
            matched.add(lit)
        else:
            empty_inputs.append(lit)

    if globs:
        all_candidates = _walk_pruned_files(root, excludes, max_files=max_files, deadline=deadline)
        for g in globs:
            hits = [rel for rel in all_candidates if _match_glob(unicodedata.normalize("NFC", rel), g)]
            if not hits:
                empty_inputs.append(g)
            else:
                glob_matched.update(hits)
                matched.update(hits)

    return sorted(matched), empty_inputs, glob_matched, literals


def _compute_receipt_id(
    *,
    name: str,
    tier: int,
    verdict: str,
    inputs: list[str],
    excludes: list[str],
    file_hashes: dict[str, str],
    coverage: list[str] | None = None,
    oracle_digest: str = "",
    oracle_exit: int | None = None,
) -> str:
    canonical: dict[str, Any] = {
        "name": name,
        "tier": tier,
        "verdict": verdict,
        "inputs": sorted(inputs),
        "excludes": sorted(excludes),
        "files": [[k, file_hashes[k]] for k in sorted(file_hashes)],
    }
    if coverage:
        canonical["coverage"] = sorted(coverage)
    if oracle_digest or oracle_exit is not None:
        canonical["oracle"] = {"exit_code": oracle_exit, "digest": oracle_digest}
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "a_" + hashlib.sha256(raw).hexdigest()[:16]


@contextlib.contextmanager
def _audits_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / f".{path.name}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _default_store() -> dict[str, Any]:
    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "updated_utc": _now_utc(),
        "audits": {},
    }


def load_audits(path: str | Path) -> dict[str, Any]:
    p = Path(os.path.expanduser(str(path)))
    if not p.is_file():
        return _default_store()
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Corrupt audits JSON (expected object): {p}")
    sv = data.get("schema_version", 1)
    if isinstance(sv, bool) or not isinstance(sv, int) or sv < 1 or sv > AUDIT_SCHEMA_VERSION:
        raise ValueError(f"Unsupported audits schema_version={sv!r} (max {AUDIT_SCHEMA_VERSION}): {p}")
    audits = data.get("audits")
    if not isinstance(audits, dict):
        raise ValueError(f"Corrupt audits map in {p}")
    return data


def _save_unlocked(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data["schema_version"] = AUDIT_SCHEMA_VERSION
    data["updated_utc"] = _now_utc()
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return path


def resolve_audits_path(root: str | Path, audits_path: str | Path | None = None) -> tuple[Path, Path]:
    root_p = Path(os.path.expanduser(str(root))).resolve()
    if audits_path:
        ap = Path(os.path.expanduser(str(audits_path)))
        if not ap.is_absolute():
            ap = (root_p / ap).resolve()
        else:
            ap = ap.resolve()
    else:
        ap = (root_p / DEFAULT_AUDITS_REL).resolve()
    return root_p, ap


def _normalize_coverage(raw: list[str] | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        for part in str(item or "").split(","):
            tok = part.strip().lower()
            if not tok:
                continue
            if not _AXIS_RE.match(tok):
                raise ValueError(f"Invalid coverage axis {tok!r}: use 1-48 chars of [A-Za-z0-9_.:/-].")
            if tok not in seen:
                seen.add(tok)
                out.append(tok)
    if len(out) > MAX_COVERAGE_AXES:
        raise ValueError(f"Too many coverage axes ({len(out)} > {MAX_COVERAGE_AXES}).")
    out.sort()
    return out


def _run_oracle_command(cmd: str, root_p: Path, *, timeout_s: int = DEFAULT_ORACLE_TIMEOUT_S) -> dict[str, Any]:
    """Execute a deterministic oracle command safely without shell=True and hash its output."""
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, int) or not (1 <= timeout_s <= MAX_ORACLE_TIMEOUT_S):
        raise ValueError(f"Invalid oracle_timeout_s {timeout_s!r}: expected int in [1, {MAX_ORACLE_TIMEOUT_S}].")
    clean_cmd = str(cmd or "").strip()
    if not clean_cmd:
        raise ValueError("--run-oracle requires a non-empty command.")
    try:
        argv = shlex.split(clean_cmd)
    except ValueError as exc:
        raise ValueError(f"Invalid --run-oracle command quoting: {exc}") from None
    if not argv:
        raise ValueError("--run-oracle command parsed to empty argv.")
    t0 = time.monotonic()
    timed_out = False
    error_note = ""
    try:
        proc = subprocess.run(
            argv,
            cwd=str(root_p),
            shell=False,
            capture_output=True,
            timeout=timeout_s,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        rc = int(proc.returncode)
        out_s = (proc.stdout or b"").decode("utf-8", errors="replace")
        err_s = (proc.stderr or b"").decode("utf-8", errors="replace")
        combined = f"{out_s}\n---STDERR---\n{err_s}"
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = 124
        out_s = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err_s = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        combined = f"{out_s}\n---STDERR---\n{err_s}\n[TIMEOUT after {timeout_s}s]"
    except OSError as exc:
        rc = 127
        error_note = str(exc)
        combined = f"[EXEC_ERROR: {exc}]"
    duration_ms = max(0, int((time.monotonic() - t0) * 1000))
    digest = hashlib.sha256(combined.encode("utf-8", errors="replace")).hexdigest()
    res: dict[str, Any] = {
        "cmd": redact_text(clean_cmd),
        "exit_code": rc,
        "digest": digest,
        "duration_ms": duration_ms,
        "executed": True,
        "timed_out": timed_out,
    }
    if error_note:
        res["error"] = redact_text(error_note)
    return res


def record_audit(
    name: str,
    inputs: list[str],
    *,
    root: str | Path = ".",
    audits_path: str | Path | None = None,
    tier: int = 3,
    verdict: str = "PASS",
    excludes: list[str] | None = None,
    note: str = "",
    anchor: str = "",
    oracle_cmd: str = "",
    run_oracle: bool = False,
    oracle_timeout_s: int = DEFAULT_ORACLE_TIMEOUT_S,
    oracle_exit: int | None = None,
    oracle_digest: str = "",
    coverage: list[str] | None = None,
    require_oracle: bool = True,
) -> dict[str, Any]:
    """Record a content-addressed, oracle-bound audit receipt over explicit files and/or relative globs.

    Fail-closed policy: requesting `verdict="PASS"` when `require_oracle=True` (default) without verified
    oracle proof (`exit_code == 0` with `--run-oracle` or `--oracle-cmd`/`--oracle-digest`) automatically
    downgrades the stored verdict to `UNVERIFIED`.
    """
    clean_name = _validate_name(name)
    clean_tier = _validate_tier(tier)
    clean_verdict = _validate_verdict(verdict)
    if not inputs:
        raise ValueError("At least one input file or glob pattern is required.")
    norm_inputs = sorted(dict.fromkeys(_normalize_pattern(x) for x in inputs))
    norm_excludes = sorted(dict.fromkeys(_normalize_pattern(x) for x in (excludes or [])))
    norm_coverage = _normalize_coverage(coverage)

    root_p, store_p = resolve_audits_path(root, audits_path)
    matched, empty_inputs, _glob_matched, _literals = _expand_inputs(root_p, norm_inputs, norm_excludes)
    if empty_inputs:
        raise ValueError(
            f"Audit input(s) matched zero regular files under {root_p}: {', '.join(empty_inputs)}"
        )
    if not matched:
        raise ValueError(f"Audit inputs matched zero regular files under {root_p}.")

    file_hashes: dict[str, str] = {}
    stat_cache: dict[str, dict[str, int]] = {}
    for rel in matched:
        try:
            digest, size, mtime_ns = _hash_contained_file(root_p, rel)
        except (OSError, ValueError):
            raise ValueError(f"Input file vanished or became invalid during record: {rel}") from None
        file_hashes[rel] = digest
        stat_cache[rel] = {"size": size, "mtime_ns": mtime_ns}

    oracle_info: dict[str, Any] | None = None
    if run_oracle:
        oracle_info = _run_oracle_command(oracle_cmd, root_p, timeout_s=oracle_timeout_s)
    elif oracle_cmd.strip() or oracle_digest.strip() or oracle_exit is not None:
        if oracle_exit is not None and (isinstance(oracle_exit, bool) or not isinstance(oracle_exit, int)):
            raise ValueError(f"Invalid oracle_exit {oracle_exit!r}: expected integer.")
        oracle_info = {
            "cmd": redact_text(" ".join(oracle_cmd.split())),
            "exit_code": oracle_exit,
            "digest": redact_text(oracle_digest.strip()),
            "executed": False,
        }

    requested_verdict = clean_verdict
    unverified_reason = ""
    if oracle_info is not None and oracle_info.get("exit_code") not in (None, 0):
        # A failing oracle can never produce PASS or UNVERIFIED.
        clean_verdict = "FAIL"

    has_executed_proof = bool(
        oracle_info is not None
        and oracle_info.get("executed") is True
        and oracle_info.get("exit_code") == 0
        and oracle_info.get("digest")
    )
    declared_digest = str((oracle_info or {}).get("digest") or "").strip()
    has_declared_proof = bool(
        oracle_info is not None
        and oracle_info.get("executed") is False
        and oracle_info.get("exit_code") == 0
        and oracle_info.get("cmd")
        and _DIGEST_RE.match(declared_digest)
    )
    has_oracle_proof = has_executed_proof or has_declared_proof
    oracle_proof_mode = "executed" if has_executed_proof else ("declared" if has_declared_proof else "none")
    if clean_verdict == "PASS" and require_oracle and not has_oracle_proof:
        clean_verdict = "UNVERIFIED"
        unverified_reason = "missing_oracle_digest" if (oracle_info is not None and oracle_info.get("exit_code") == 0) else "missing_oracle_proof"

    receipt_id = _compute_receipt_id(
        name=clean_name,
        tier=clean_tier,
        verdict=clean_verdict,
        inputs=norm_inputs,
        excludes=norm_excludes,
        file_hashes=file_hashes,
        coverage=norm_coverage,
        oracle_digest=str((oracle_info or {}).get("digest") or ""),
        oracle_exit=(oracle_info or {}).get("exit_code"),
    )
    receipt: dict[str, Any] = {
        "receipt_id": receipt_id,
        "name": clean_name,
        "tier": clean_tier,
        "verdict": clean_verdict,
        "oracle_verified": has_oracle_proof,
        "oracle_proof_mode": oracle_proof_mode,
        "inputs": norm_inputs,
        "excludes": norm_excludes,
        "files": file_hashes,
        "stat_cache": stat_cache,
        "note": redact_text(" ".join(str(note or "").split())),
        "anchor": " ".join(str(anchor or "").split())[:80],
        "recorded_utc": _now_utc(),
    }
    if oracle_info is not None:
        receipt["oracle"] = oracle_info
    if norm_coverage:
        receipt["coverage"] = norm_coverage
    if unverified_reason:
        receipt["requested_verdict"] = requested_verdict
        receipt["unverified_reason"] = unverified_reason

    with _audits_lock(store_p):
        data = load_audits(store_p)
        data["audits"][clean_name] = receipt
        _save_unlocked(store_p, data)
    return receipt


def remove_audit(
    name: str,
    *,
    root: str | Path = ".",
    audits_path: str | Path | None = None,
) -> bool:
    clean_name = _validate_name(name)
    _root_p, store_p = resolve_audits_path(root, audits_path)
    if not store_p.is_file():
        return False
    with _audits_lock(store_p):
        data = load_audits(store_p)
        if clean_name not in data["audits"]:
            return False
        del data["audits"][clean_name]
        _save_unlocked(store_p, data)
    return True


def _check_single_receipt(
    receipt: dict[str, Any],
    root_p: Path,
    *,
    fast_hook: bool,
    max_files: int | None,
    max_bytes: int | None,
    deadline: float | None,
) -> dict[str, Any]:
    name = str(receipt.get("name") or "")
    tier = int(receipt.get("tier") or 3)
    verdict = str(receipt.get("verdict") or "PASS").upper()
    receipt_id = str(receipt.get("receipt_id") or "")
    recorded_utc = str(receipt.get("recorded_utc") or "")
    raw_inputs = receipt.get("inputs")
    raw_excludes = receipt.get("excludes") or []
    recorded_files = receipt.get("files")
    stat_cache = receipt.get("stat_cache") if isinstance(receipt.get("stat_cache"), dict) else {}

    if not isinstance(raw_inputs, list) or not raw_inputs or not isinstance(recorded_files, dict) or not recorded_files:
        return {
            "name": name,
            "tier": tier,
            "verdict": verdict,
            "receipt_id": receipt_id,
            "recorded_utc": recorded_utc,
            "status": "STALE",
            "changed": [],
            "missing": [],
            "added": [],
            "empty_inputs": ["<corrupt-receipt>"],
            "file_count": 0,
        }

    try:
        norm_inputs = [_normalize_pattern(x) for x in raw_inputs]
        norm_excludes = [_normalize_pattern(x) for x in raw_excludes]
        matched, empty_inputs, glob_matched, _literals = _expand_inputs(
            root_p,
            norm_inputs,
            norm_excludes,
            max_files=max_files if fast_hook else None,
            deadline=deadline if fast_hook else None,
        )
    except (TimeoutError, OverflowError):
        return {
            "name": name,
            "tier": tier,
            "verdict": verdict,
            "receipt_id": receipt_id,
            "recorded_utc": recorded_utc,
            "status": "UNCHECKED",
            "changed": [],
            "missing": [],
            "added": [],
            "empty_inputs": [],
            "file_count": len(recorded_files),
        }
    except ValueError:
        return {
            "name": name,
            "tier": tier,
            "verdict": verdict,
            "receipt_id": receipt_id,
            "recorded_utc": recorded_utc,
            "status": "STALE",
            "changed": [],
            "missing": [],
            "added": [],
            "empty_inputs": ["<invalid-pattern>"],
            "file_count": len(recorded_files),
        }

    recorded_set = set(recorded_files.keys())
    matched_set = set(matched)
    missing = sorted(recorded_set - matched_set)
    # Only files matched by glob patterns count as NEW; explicit literal paths cannot spontaneously appear.
    added = sorted((matched_set - recorded_set) & glob_matched)
    common = sorted(recorded_set & matched_set)

    changed: list[str] = []
    bytes_left = max_bytes if fast_hook else None
    for rel in common:
        if fast_hook and deadline is not None and time.monotonic() > deadline:
            return {
                "name": name,
                "tier": tier,
                "verdict": verdict,
                "receipt_id": receipt_id,
                "recorded_utc": recorded_utc,
                "status": "UNCHECKED",
                "changed": changed,
                "missing": missing,
                "added": added,
                "empty_inputs": empty_inputs,
                "file_count": len(recorded_files),
            }
        expected_hash = str(recorded_files.get(rel) or "")
        if fast_hook:
            try:
                fd = _open_contained_nofollow(root_p, rel)
            except (OSError, ValueError):
                missing.append(rel)
                continue
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    missing.append(rel)
                    continue
                cached = stat_cache.get(rel) if isinstance(stat_cache.get(rel), dict) else None
                if (
                    cached is not None
                    and cached.get("size") == int(st.st_size)
                    and cached.get("mtime_ns") == int(st.st_mtime_ns)
                ):
                    continue
                if bytes_left is not None and st.st_size > bytes_left:
                    return {
                        "name": name,
                        "tier": tier,
                        "verdict": verdict,
                        "receipt_id": receipt_id,
                        "recorded_utc": recorded_utc,
                        "status": "UNCHECKED",
                        "changed": changed,
                        "missing": missing,
                        "added": added,
                        "empty_inputs": empty_inputs,
                        "file_count": len(recorded_files),
                    }
                h = hashlib.sha256()
                read_here = 0
                with os.fdopen(fd, "rb", closefd=False) as fh:
                    while True:
                        buf = fh.read(65536)
                        if not buf:
                            break
                        read_here += len(buf)
                        if bytes_left is not None and read_here > bytes_left:
                            return {
                                "name": name,
                                "tier": tier,
                                "verdict": verdict,
                                "receipt_id": receipt_id,
                                "recorded_utc": recorded_utc,
                                "status": "UNCHECKED",
                                "changed": changed,
                                "missing": missing,
                                "added": added,
                                "empty_inputs": empty_inputs,
                                "file_count": len(recorded_files),
                            }
                        h.update(buf)
                if bytes_left is not None:
                    bytes_left -= read_here
                if h.hexdigest() != expected_hash:
                    changed.append(rel)
            except OSError:
                missing.append(rel)
            finally:
                os.close(fd)
        else:
            try:
                digest, _size, _mt = _hash_contained_file(root_p, rel)
            except (OSError, ValueError):
                missing.append(rel)
                continue
            if digest != expected_hash:
                changed.append(rel)

    missing.sort()
    changed.sort()
    is_stale = bool(changed or missing or added or empty_inputs)
    return {
        "name": name,
        "tier": tier,
        "verdict": verdict,
        "receipt_id": receipt_id,
        "recorded_utc": recorded_utc,
        "status": "STALE" if is_stale else "FRESH",
        "changed": changed,
        "missing": missing,
        "added": added,
        "empty_inputs": empty_inputs,
        "file_count": len(recorded_files),
        "note": str(receipt.get("note") or ""),
        "anchor": str(receipt.get("anchor") or ""),
        "oracle_verified": bool(receipt.get("oracle_verified", False)),
        "oracle": receipt.get("oracle"),
        "coverage": list(receipt.get("coverage") or []),
    }


def check_audits(
    *,
    root: str | Path = ".",
    audits_path: str | Path | None = None,
    name: str | None = None,
    fast_hook: bool = False,
    max_files: int = HOOK_DEFAULT_MAX_FILES,
    max_bytes: int = HOOK_DEFAULT_MAX_BYTES,
    deadline_s: float = HOOK_DEFAULT_DEADLINE_S,
) -> list[dict[str, Any]]:
    """Verify freshness of recorded audit receipts under `root`."""
    root_p, store_p = resolve_audits_path(root, audits_path)
    if not store_p.is_file():
        return []
    data = load_audits(store_p)
    audits: dict[str, Any] = data.get("audits") or {}
    if name is not None:
        clean_name = _validate_name(name)
        if clean_name not in audits:
            raise KeyError(f"Audit receipt {clean_name!r} not found in {store_p}")
        targets = [(clean_name, audits[clean_name])]
    else:
        targets = sorted(audits.items(), key=lambda kv: (-int(kv[1].get("tier", 3)), kv[0]))

    deadline = (time.monotonic() + deadline_s) if fast_hook else None
    results: list[dict[str, Any]] = []
    for _k, rec in targets:
        if not isinstance(rec, dict):
            continue
        results.append(
            _check_single_receipt(
                rec,
                root_p,
                fast_hook=fast_hook,
                max_files=max_files,
                max_bytes=max_bytes,
                deadline=deadline,
            )
        )
    return results


def format_audit_report(results: list[dict[str, Any]]) -> str:
    if not results:
        return "No audit receipts recorded."
    lines: list[str] = []
    for r in results:
        status = r["status"]
        verdict = r["verdict"]
        tier = r["tier"]
        rid = r.get("receipt_id", "")
        header = f"[{status:9s}] T{tier} {r['name']} ({verdict}, {r['file_count']} files, id={rid})"
        details: list[str] = []
        if r.get("coverage"):
            details.append("cov=" + ",".join(r["coverage"][:6]))
        oracle = r.get("oracle")
        if isinstance(oracle, dict) and oracle.get("exit_code") is not None:
            details.append(f"oracle=exit:{oracle['exit_code']}")
        if r.get("changed"):
            details.append("changed=" + ",".join(r["changed"][:4]) + (f"+{len(r['changed'])-4}" if len(r["changed"]) > 4 else ""))
        if r.get("missing"):
            details.append("missing=" + ",".join(r["missing"][:4]) + (f"+{len(r['missing'])-4}" if len(r["missing"]) > 4 else ""))
        if r.get("added"):
            details.append("new=" + ",".join(r["added"][:4]) + (f"+{len(r['added'])-4}" if len(r["added"]) > 4 else ""))
        if r.get("empty_inputs"):
            details.append("empty=" + ",".join(r["empty_inputs"][:3]))
        if details:
            header += " — " + "; ".join(details)
        lines.append(header)
    return "\n".join(lines)


def format_hook_audit_hint(
    cwd: str | Path | None,
    *,
    audits_path: str | Path | None = None,
    max_chars: int = 130,
) -> str:
    """Compact, timestamp-free prompt-hook indicator. Silent when all receipts are FRESH+PASS."""
    if not cwd and not audits_path:
        return ""
    try:
        root_p, store_p = resolve_audits_path(cwd or ".", audits_path)
        if not store_p.is_file():
            return ""
        results = check_audits(root=root_p, audits_path=store_p, fast_hook=True)
    except Exception:
        return ""

    # Surface STALE, non-PASS verdicts (FAIL/DEFER), and UNCHECKED; silent on FRESH+PASS.
    flagged: list[tuple[int, int, dict[str, Any]]] = []
    for r in results:
        st = r["status"]
        vd = r["verdict"]
        tier = int(r.get("tier") or 3)
        if st == "FRESH" and vd == "PASS":
            continue
        if st == "STALE":
            sev = 0
        elif vd == "FAIL":
            sev = 1
        elif vd == "UNVERIFIED":
            sev = 2
        elif vd == "DEFER":
            sev = 3
        else:
            sev = 4
        flagged.append((sev, -tier, r))

    if not flagged:
        return ""
    flagged.sort(key=lambda x: (x[0], x[1], x[2]["name"]))

    tokens: list[str] = []
    for _sev, _nt, r in flagged[:2]:
        st = r["status"]
        vd = r["verdict"]
        nm = r["name"]
        if st == "STALE":
            delta = [os.path.basename(p) for p in (r["changed"] + r["missing"] + r["added"])]
            if not delta and r.get("empty_inputs"):
                delta = [f"empty:{r['empty_inputs'][0]}"]
            shown = ",".join(delta[:2])
            extra = f"+{len(delta) - 2}" if len(delta) > 2 else ""
            tok = f"audit:STALE({nm}: {shown}{extra})" if shown else f"audit:STALE({nm})"
        elif st == "UNCHECKED":
            tok = f"audit:UNCHECKED({nm})"
        else:
            tok = f"audit:{vd}({nm})"
        candidate = "; ".join(tokens + [tok])
        if len(candidate) <= max_chars:
            tokens.append(tok)
        elif not tokens:
            # Never slice mid-token: try complete short form, then bare sentinel, else omit.
            label = st if st != "FRESH" else vd
            short_tok = f"audit:{label}({nm})"
            bare_tok = f"audit:{label}"
            if len(short_tok) <= max_chars:
                tokens.append(short_tok)
            elif len(bare_tok) <= max_chars:
                tokens.append(bare_tok)
            break
        else:
            break

    if not tokens:
        return ""
    rem = len(flagged) - len(tokens)
    out = "; ".join(tokens)
    if rem > 0 and len(out) + len(f" (+{rem})") <= max_chars:
        out += f" (+{rem})"
    return out
