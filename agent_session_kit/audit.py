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
import math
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
AUDIT_CLASSES = ("code", "design", "ops")
AUDIT_VERDICTS = ("PASS", "FAIL", "DEFER", "UNVERIFIED")
DEFAULT_ORACLE_TIMEOUT_S = 120
MAX_ORACLE_TIMEOUT_S = 3600
MAX_COVERAGE_AXES = 24
DEFAULT_RECEIPTS_SUBPATH = ".local/state/agent/receipts"
_DOC_EXTS = frozenset({".md", ".markdown", ".txt", ".rst", ".adoc"})
_INLINE_EVAL_BINS = frozenset({"python", "python3", "node", "sh", "bash", "zsh", "dash", "perl", "ruby"})
_TRIVIAL_NOOP_BINS = frozenset({"true", "echo", "printf", ":"})
_CMD_WRAPPERS = frozenset({"env", "command", "nohup", "nice", "time", "timeout"})
_SHELL_OPS = frozenset({"&&", "||", ";", "|"})


def _is_inline_eval_cmd(cmd: str, root_p: Path) -> bool:
    """Fail-closed check for inline/self-attested interpreter or trivial no-op commands on doc-only inputs.

    Inspects every command segment (split on shell operators `&&`, `||`, `;`, `|`):
    - Trivial no-op binaries (`true`, `echo`, `printf`, `:`) fail closed (`True`).
    - Known interpreters (`python*`, `node`, `sh`, `bash`, `zsh`, `dash`, `perl`, `ruby`) return `False`
      ONLY when zero eval/stdin flags appear before `--` AND a regular script file inside `root_p` is passed.
    """
    try:
        tokens = shlex.split(str(cmd or "").strip())
    except ValueError:
        return True
    if not tokens:
        return False

    # Split into segments on shell control operators so compound strings never hide an inline segment
    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in _SHELL_OPS:
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    if not segments:
        return False

    root_res = root_p.resolve()

    def _is_repo_script(tok: str) -> bool:
        if not tok or tok.startswith("-"):
            return False
        p = Path(os.path.expanduser(tok))
        cand = p if p.is_absolute() else (root_res / p)
        try:
            res = cand.resolve()
            return res.is_file() and res.is_relative_to(root_res)
        except OSError:
            return False

    for argv in segments:
        idx = 0
        while idx < len(argv):
            tok = argv[idx]
            if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].replace("_", "").isalnum():
                idx += 1
                continue
            base = os.path.basename(tok).lower()
            if base in _CMD_WRAPPERS:
                idx += 1
                while idx < len(argv) and argv[idx].startswith("-"):
                    opt = argv[idx]
                    idx += 1
                    if base == "env" and (opt in ("-S", "--split-string") or opt.startswith("-S")):
                        return True
                    if base == "env" and opt in ("-u", "--unset", "-C", "--chdir") and idx < len(argv):
                        idx += 1
                    elif base in ("nice", "timeout") and opt in ("-n", "-s", "-k", "--signal", "--kill-after") and idx < len(argv):
                        idx += 1
                if base == "timeout" and idx < len(argv) and not argv[idx].startswith("-"):
                    idx += 1
                continue
            break
        if idx >= len(argv):
            continue
        base = os.path.basename(argv[idx]).lower()
        if base.startswith("python3.") or base.startswith("python2."):
            base = "python3"
        if base in _TRIVIAL_NOOP_BINS:
            return True
        if base not in _INLINE_EVAL_BINS:
            continue

        def _is_eval_flag(tok: str) -> bool:
            if tok in ("-", "-c", "-e", "-p", "--eval", "--print") or tok.startswith(("--eval=", "--print=")):
                return True
            if tok.startswith("-") and not tok.startswith("--") and len(tok) >= 2:
                short = tok[1:]
                if base in ("python", "python3", "sh", "bash", "zsh", "dash") and "c" in short:
                    return True
                if base in ("node", "perl", "ruby") and ("e" in short or "p" in short):
                    return True
            return False

        after_dd = False
        has_repo_script = False
        for tok in argv[idx + 1 :]:
            if not after_dd:
                if tok == "--":
                    after_dd = True
                    continue
                if _is_eval_flag(tok):
                    return True
                if tok.startswith("-"):
                    continue
            if _is_repo_script(tok):
                has_repo_script = True
        if not has_repo_script:
            return True
    return False
_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z")
_AXIS_RE = re.compile(r"\A[A-Za-z0-9_.:/-]{1,48}\Z")
_DIGEST_RE = re.compile(r"\A(?:sha256:)?[0-9a-fA-F]{16,128}\Z")
_RECEIPT_ID_RE = re.compile(r"\Aq_[0-9a-fA-F]{8,64}\Z")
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


def _validate_audit_class(audit_class: str) -> str:
    c = str(audit_class or "code").strip().lower()
    if c not in AUDIT_CLASSES:
        raise ValueError(f"Invalid audit class {audit_class!r}: expected one of {', '.join(AUDIT_CLASSES)}.")
    return c


def _all_doc_files(relpaths: list[str]) -> bool:
    return bool(relpaths) and all(Path(p).suffix.lower() in _DOC_EXTS for p in relpaths)


def _verify_council_receipt(
    receipt_id: str,
    receipts_path: str | Path | None = None,
    *,
    root: str | Path | None = None,
) -> tuple[bool, str]:
    """Verify a quorum receipt_id across `.agent/receipts/*.jsonl` (receipt/v1) and optional legacy JSONL store."""
    rid = str(receipt_id or "").strip()
    if not _RECEIPT_ID_RE.match(rid):
        return False, "invalid_format"
    candidates: list[Path] = []
    if receipts_path:
        candidates.append(Path(os.path.expanduser(str(receipts_path))))
    else:
        if root is not None:
            rdir = Path(os.path.expanduser(str(root))).resolve() / ".agent" / "receipts"
            if rdir.is_dir():
                candidates.extend(sorted(rdir.glob("*.jsonl")))
        env_paths = (os.environ.get("AEK_RECEIPTS_PATHS") or "").strip()
        for part in env_paths.split(os.pathsep):
            if part.strip():
                candidates.append(Path(os.path.expanduser(part.strip())))
        state_dir_raw = os.environ.get("AGENT_RECEIPTS_DIR", "").strip()
        if state_dir_raw:
            sdir = Path(os.path.expanduser(state_dir_raw))
        else:
            st_home = os.environ.get("AGENT_STATE_HOME") or os.environ.get("XDG_STATE_HOME")
            sdir = (
                Path(os.path.expanduser(st_home)) / ("receipts" if os.environ.get("AGENT_STATE_HOME") else "agent/receipts")
                if st_home
                else Path.home() / DEFAULT_RECEIPTS_SUBPATH
            )
        if sdir.is_dir():
            candidates.extend(sorted(sdir.glob("*.jsonl")))

    existing = [p for p in candidates if p.is_file()]
    if not existing:
        return False, "store_missing"
    matched: dict[str, Any] | None = None
    unreadable = False
    for store in existing:
        try:
            with store.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        rec = json.loads(s)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(rec, dict) and rec.get("receipt_id") == rid:
                        matched = rec
        except OSError:
            unreadable = True
        if matched is not None:
            break
    if matched is None:
        return False, "store_unreadable" if unreadable else "not_found"
    q_obj = matched.get("quorum") if isinstance(matched.get("quorum"), dict) else {}
    q_met = q_obj.get("quorum_met") if "quorum_met" in q_obj else matched.get("quorum_met")
    if q_met is not True:
        return False, "quorum_not_met"
    prod_obj = matched.get("producer") if isinstance(matched.get("producer"), dict) else {}
    raw_tr = prod_obj.get("transport") if "transport" in prod_obj else matched.get("transport")
    transport = str(raw_tr or "").strip().lower()
    if transport not in ("mcp-stdio", "mcp-http"):
        return False, f"untrusted_transport:{transport or 'unknown'}"
    return True, "verified"


def _validate_skip_ledger(skip_ledger_path: str | Path, root_p: Path) -> tuple[bool, list[str]]:
    """Validate a fail-closed skip-ledger.json (every test skip needs id/test, reason, owner, future expires_utc)."""
    raw_p = Path(os.path.expanduser(str(skip_ledger_path)))
    lp = raw_p if raw_p.is_absolute() else (root_p / raw_p)
    if not lp.is_file():
        return False, [f"skip_ledger_missing:{skip_ledger_path}"]
    try:
        data = json.loads(lp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, [f"skip_ledger_invalid:{exc}"]
    entries = data.get("skips") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return False, ["skip_ledger_expected_list_or_skips_key"]
    now = dt.datetime.now(dt.timezone.utc)
    violations: list[str] = []
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            violations.append(f"entry[{idx}]:not_object")
            continue
        tid = str(item.get("test") or item.get("id") or "").strip()
        reason = str(item.get("reason") or "").strip()
        owner = str(item.get("owner") or "").strip()
        exp_raw = str(item.get("expires_utc") or "").strip()
        if not tid:
            violations.append(f"entry[{idx}]:missing_test_id")
        if not reason:
            violations.append(f"{tid or f'entry[{idx}]'}:missing_reason")
        if not owner:
            violations.append(f"{tid or f'entry[{idx}]'}:missing_owner")
        if not exp_raw:
            violations.append(f"{tid or f'entry[{idx}]'}:missing_expires_utc")
        else:
            try:
                iso = exp_raw[:-1] + "+00:00" if exp_raw.endswith("Z") else exp_raw
                exp_dt = dt.datetime.fromisoformat(iso)
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=dt.timezone.utc)
                if exp_dt.astimezone(dt.timezone.utc) <= now:
                    violations.append(f"{tid or f'entry[{idx}]'}:expired({exp_raw})")
            except ValueError:
                violations.append(f"{tid or f'entry[{idx}]'}:bad_expires_utc({exp_raw})")
    return (len(violations) == 0), violations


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


_MAX_FUTURE_SKEW_S = 300  # Allow up to 5 min NTP clock skew; reject further-future snapshot timestamps.


def _parse_snapshot_ts(raw: str) -> tuple[str, dt.datetime | None]:
    """Validate optional snapshot timestamp: '' -> ('', None), 'unknown' -> ('unknown', None), else ISO-8601 UTC."""
    s = str(raw or "").strip()
    if not s:
        return "", None
    if s.lower() == "unknown":
        return "unknown", None
    try:
        parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"Invalid --snapshot-ts {raw!r}: expected ISO-8601 UTC timestamp (e.g. 2026-12-25T10:00:00Z) or 'unknown'.") from None
    if parsed.tzinfo is None:
        raise ValueError(f"Invalid --snapshot-ts {raw!r}: timezone offset or 'Z' suffix is required.")
    utc_dt = parsed.astimezone(dt.timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), utc_dt


def _validate_max_age_hours(raw: float | int | None) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"Invalid max_input_age_hours {raw!r}: expected positive number.")
    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"Invalid max_input_age_hours {raw!r}: expected finite number > 0.")
    return val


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
    audit_class: str = "code",
    snapshot_ts: str = "",
) -> str:
    canonical: dict[str, Any] = {
        "name": name,
        "tier": tier,
        "verdict": verdict,
        "inputs": sorted(inputs),
        "excludes": sorted(excludes),
        "files": [[k, file_hashes[k]] for k in sorted(file_hashes)],
    }
    if audit_class and audit_class != "code":
        canonical["class"] = audit_class
    if coverage:
        canonical["coverage"] = sorted(coverage)
    if oracle_digest or oracle_exit is not None:
        canonical["oracle"] = {"exit_code": oracle_exit, "digest": oracle_digest}
    if snapshot_ts:
        canonical["snapshot_ts"] = snapshot_ts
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
    audit_class: str = "code",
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
    council_receipt: str = "",
    quorum_receipts_path: str | Path | None = None,
    skip_ledger: str | Path | None = None,
    snapshot_ts: str = "",
    max_input_age_hours: float | None = None,
    require_oracle: bool = True,
) -> dict[str, Any]:
    """Record a content-addressed, oracle-bound audit receipt over explicit files and/or relative globs.

    Fail-closed anti-gaming policy (`require_oracle=True`, default):
    - Only an actually executed oracle (`--run-oracle`, `executed=True`, `exit_code == 0`) produces
      `oracle_verified=True` and `PASS`; declared-only (`executed=False`) proof is downgraded to `UNVERIFIED`.
    - `audit_class="code"` rejects doc-only (`*.md`/`*.txt`/`*.rst`) `--inputs` for `PASS`.
    - Doc-only `--inputs` with inline code-eval (`python -c`/`node -e`/`bash -c`) oracles are flagged as
      `self_attested` and downgraded to `UNVERIFIED` (blocks tautological self-report checks).
    - Tier 3 `PASS` requires at least one `--coverage` axis.
    - Optional `--council-receipt` must verify as `quorum_met=True` over `mcp-stdio` transport.
    - Optional `--skip-ledger` fails closed to `FAIL` if any skip lacks owner/reason or has expired.
    """
    clean_name = _validate_name(name)
    clean_tier = _validate_tier(tier)
    clean_class = _validate_audit_class(audit_class)
    clean_verdict = _validate_verdict(verdict)
    norm_snapshot_ts, parsed_snapshot_dt = _parse_snapshot_ts(snapshot_ts)
    norm_max_age_h = _validate_max_age_hours(max_input_age_hours)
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

    now_dt = dt.datetime.now(dt.timezone.utc)
    oldest_mtime_ns = min(v["mtime_ns"] for v in stat_cache.values())
    oldest_mtime_dt = dt.datetime.fromtimestamp(oldest_mtime_ns / 1e9, tz=dt.timezone.utc)
    oldest_mtime_utc = oldest_mtime_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if norm_snapshot_ts == "unknown":
        age_source = "unknown"
        age_hours: float | None = None
    elif parsed_snapshot_dt is not None:
        if (parsed_snapshot_dt - now_dt).total_seconds() > _MAX_FUTURE_SKEW_S:
            raise ValueError(
                f"Future --snapshot-ts is not allowed (>{_MAX_FUTURE_SKEW_S}s ahead of UTC now): {snapshot_ts!r}"
            )
        age_source = "explicit"
        age_hours = max(0.0, (now_dt - parsed_snapshot_dt).total_seconds() / 3600.0)
    else:
        age_source = "mtime"
        age_hours = max(0.0, (now_dt - oldest_mtime_dt).total_seconds() / 3600.0)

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

    council_info: dict[str, Any] | None = None
    if str(council_receipt or "").strip():
        c_ok, c_detail = _verify_council_receipt(council_receipt, receipts_path=quorum_receipts_path, root=root_p)
        council_info = {"id": str(council_receipt).strip(), "verified": c_ok, "detail": c_detail}

    skip_ledger_info: dict[str, Any] | None = None
    if skip_ledger is not None and str(skip_ledger).strip():
        sl_ok, sl_viol = _validate_skip_ledger(skip_ledger, root_p)
        skip_ledger_info = {
            "path": redact_text(str(skip_ledger).strip()),
            "ok": sl_ok,
            "violations": sl_viol[:20],
        }

    requested_verdict = clean_verdict
    unverified_reason = ""
    if oracle_info is not None and oracle_info.get("exit_code") not in (None, 0):
        # A failing oracle can never produce PASS or UNVERIFIED.
        clean_verdict = "FAIL"
    if skip_ledger_info is not None and not skip_ledger_info["ok"]:
        # Expired or unowned skips fail closed.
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
    doc_only_inputs = _all_doc_files(matched)
    inline_doc_oracle = bool(has_executed_proof and doc_only_inputs and _is_inline_eval_cmd(oracle_cmd, root_p=root_p))
    oracle_verified = has_executed_proof and not inline_doc_oracle
    oracle_proof_mode = (
        "self_attested"
        if inline_doc_oracle
        else ("executed" if has_executed_proof else ("declared" if has_declared_proof else "none"))
    )

    if clean_verdict == "PASS" and require_oracle:
        if not has_executed_proof:
            clean_verdict = "UNVERIFIED"
            if has_declared_proof:
                unverified_reason = "unexecuted_declared_oracle"
            elif oracle_info is not None and oracle_info.get("exit_code") == 0:
                unverified_reason = "missing_oracle_digest"
            else:
                unverified_reason = "missing_oracle_proof"
        elif clean_class == "code" and doc_only_inputs:
            clean_verdict = "UNVERIFIED"
            unverified_reason = "md_only_code_inputs"
        elif inline_doc_oracle:
            clean_verdict = "UNVERIFIED"
            unverified_reason = "self_attested_inline_doc_oracle"
        elif clean_tier == 3 and not norm_coverage:
            clean_verdict = "UNVERIFIED"
            unverified_reason = "missing_tier3_coverage"
        elif council_info is not None and not council_info["verified"]:
            clean_verdict = "UNVERIFIED"
            unverified_reason = f"council_receipt_{council_info['detail']}"

    if clean_verdict == "PASS" and norm_max_age_h is not None and (age_hours is None or age_hours > norm_max_age_h):
        clean_verdict = "UNVERIFIED"
        unverified_reason = "stale_cache_unknown_age" if age_hours is None else "stale_cache_age_exceeded"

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
        audit_class=clean_class,
        snapshot_ts=norm_snapshot_ts,
    )
    receipt: dict[str, Any] = {
        "receipt_id": receipt_id,
        "name": clean_name,
        "tier": clean_tier,
        "audit_class": clean_class,
        "verdict": clean_verdict,
        "oracle_verified": oracle_verified,
        "oracle_proof_mode": oracle_proof_mode,
        "inputs": norm_inputs,
        "excludes": norm_excludes,
        "files": file_hashes,
        "stat_cache": stat_cache,
        "oldest_input_mtime_utc": oldest_mtime_utc,
        "note": redact_text(" ".join(str(note or "").split())),
        "anchor": " ".join(str(anchor or "").split())[:80],
        "recorded_utc": _now_utc(),
    }
    if norm_snapshot_ts:
        receipt["snapshot_ts"] = norm_snapshot_ts
    if norm_max_age_h is not None:
        receipt["max_input_age_hours"] = norm_max_age_h
    if norm_snapshot_ts or norm_max_age_h is not None:
        receipt["age_source"] = age_source
        receipt["recorded_age_hours"] = round(age_hours, 2) if age_hours is not None else None
    if oracle_info is not None:
        receipt["oracle"] = oracle_info
    if norm_coverage:
        receipt["coverage"] = norm_coverage
    if council_info is not None:
        receipt["council_receipt"] = council_info
    if skip_ledger_info is not None:
        receipt["skip_ledger"] = skip_ledger_info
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
    reason: str = "",
) -> bool:
    clean_name = _validate_name(name)
    _root_p, store_p = resolve_audits_path(root, audits_path)
    if not store_p.is_file():
        return False
    with _audits_lock(store_p):
        data = load_audits(store_p)
        if clean_name not in data["audits"]:
            return False
        prior = data["audits"][clean_name]
        if not isinstance(prior, dict):
            prior = {}
        if not isinstance(data.get("tombstones"), list):
            data["tombstones"] = []
        data["tombstones"].append({
            "name": clean_name,
            "receipt_id": str(prior.get("receipt_id") or ""),
            "tier": prior.get("tier"),
            "verdict": str(prior.get("verdict") or ""),
            "recorded_utc": str(prior.get("recorded_utc") or ""),
            "removed_utc": _now_utc(),
            "reason": redact_text(" ".join(str(reason or "").split()))[:200],
        })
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
    max_input_age_hours: float | None = None,
) -> dict[str, Any]:
    name = str(receipt.get("name") or "")
    raw_tier = receipt.get("tier")
    tier = raw_tier if (isinstance(raw_tier, int) and not isinstance(raw_tier, bool)) else -1
    verdict = str(receipt.get("verdict") or "").strip().upper()
    receipt_id = str(receipt.get("receipt_id") or "")
    recorded_utc = str(receipt.get("recorded_utc") or "")
    raw_inputs = receipt.get("inputs")
    raw_excludes = receipt.get("excludes") or []
    recorded_files = receipt.get("files")
    stat_cache = receipt.get("stat_cache") if isinstance(receipt.get("stat_cache"), dict) else {}

    integrity_issues: list[str] = []
    legacy_issues: list[str] = []
    if tier not in AUDIT_TIERS:
        integrity_issues.append(f"invalid_tier:{raw_tier!r}")
        tier = 3
    if verdict not in AUDIT_VERDICTS:
        integrity_issues.append(f"invalid_verdict:{receipt.get('verdict')!r}")
        verdict = "UNVERIFIED"
    raw_class = receipt.get("audit_class")
    if raw_class is None:
        legacy_issues.append("missing_audit_class")
        eff_class = "code"
    else:
        eff_class = str(raw_class).strip().lower()
        if eff_class not in AUDIT_CLASSES:
            integrity_issues.append(f"invalid_audit_class:{raw_class!r}")
            eff_class = "code"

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

    # Read-path receipt_id recomputation (catches accidental edits, corruption, and manual verdict flips)
    oracle = receipt.get("oracle")
    oracle_digest = str(oracle.get("digest") or "") if isinstance(oracle, dict) else ""
    oracle_exit = oracle.get("exit_code") if isinstance(oracle, dict) else None
    cov_list = [str(c) for c in (receipt.get("coverage") or [])] if isinstance(receipt.get("coverage"), list) else []
    raw_snap_ts = str(receipt.get("snapshot_ts") or "").strip()
    expected_rid = _compute_receipt_id(
        name=name,
        tier=tier,
        verdict=verdict,
        inputs=norm_inputs,
        excludes=norm_excludes,
        file_hashes={str(k): str(v) for k, v in recorded_files.items()},
        coverage=cov_list,
        oracle_digest=oracle_digest,
        oracle_exit=oracle_exit,
        audit_class=eff_class,
        snapshot_ts=raw_snap_ts,
    )
    if not receipt_id or receipt_id != expected_rid:
        integrity_issues.append("receipt_id_mismatch")

    # Fail-closed v1.11+ invariants on PASS receipts (prevents legacy/unexecuted PASS from reading FRESH+PASS)
    has_exec_oracle = bool(
        isinstance(oracle, dict)
        and oracle.get("executed") is True
        and oracle.get("exit_code") == 0
        and oracle_digest.strip()
    )
    if verdict == "PASS":
        if isinstance(oracle, dict) and oracle.get("executed") is False and oracle.get("exit_code") == 0:
            legacy_issues.append("unexecuted_declared_oracle")
        if not bool(receipt.get("oracle_verified", False)) or not has_exec_oracle:
            legacy_issues.append("unverified_oracle")
        if tier == 3 and not cov_list:
            legacy_issues.append("missing_tier3_coverage")
        if eff_class == "code" and _all_doc_files(list(recorded_files.keys())):
            legacy_issues.append("md_only_code_inputs")

    # Snapshot age evaluation (explicit snapshot_ts takes priority over filesystem mtime)
    eff_max_age_h = max_input_age_hours
    if eff_max_age_h is None and receipt.get("max_input_age_hours") is not None:
        try:
            eff_max_age_h = _validate_max_age_hours(receipt.get("max_input_age_hours"))
        except ValueError:
            integrity_issues.append("invalid_max_input_age_hours")
            eff_max_age_h = None

    now_dt = dt.datetime.now(dt.timezone.utc)
    age_hours: float | None = None
    age_source = "unknown"
    if raw_snap_ts:
        if raw_snap_ts.lower() == "unknown":
            age_source = "unknown"
            age_hours = None
        else:
            try:
                _norm_s, snap_dt = _parse_snapshot_ts(raw_snap_ts)
                if snap_dt is not None:
                    if (snap_dt - now_dt).total_seconds() > _MAX_FUTURE_SKEW_S:
                        integrity_issues.append("future_snapshot_ts")
                    else:
                        age_source = "explicit"
                        age_hours = max(0.0, (now_dt - snap_dt).total_seconds() / 3600.0)
            except ValueError:
                integrity_issues.append("invalid_snapshot_ts")
    else:
        mtime_ns_vals: list[int] = []
        for rel in common:
            cached = stat_cache.get(rel) if isinstance(stat_cache.get(rel), dict) else None
            if cached and isinstance(cached.get("mtime_ns"), int):
                mtime_ns_vals.append(int(cached["mtime_ns"]))
        if not mtime_ns_vals and receipt.get("oldest_input_mtime_utc"):
            try:
                _, mdt = _parse_snapshot_ts(str(receipt["oldest_input_mtime_utc"]))
                if mdt is not None:
                    age_source = "mtime"
                    age_hours = max(0.0, (now_dt - mdt).total_seconds() / 3600.0)
            except ValueError:
                pass
        elif mtime_ns_vals:
            oldest_dt = dt.datetime.fromtimestamp(min(mtime_ns_vals) / 1e9, tz=dt.timezone.utc)
            age_source = "mtime"
            age_hours = max(0.0, (now_dt - oldest_dt).total_seconds() / 3600.0)

    stale_cache_exceeded = bool(
        eff_max_age_h is not None and (age_hours is None or age_hours > eff_max_age_h)
    )

    all_issues = list(integrity_issues) + list(legacy_issues)
    if stale_cache_exceeded:
        all_issues.append("stale_cache_unknown_age" if age_hours is None else "stale_cache_age_exceeded")

    effective_verdict = verdict
    effective_oracle_verified = bool(receipt.get("oracle_verified", False)) and (has_exec_oracle if verdict == "PASS" else True)
    if integrity_issues:
        status = "INVALID"
        effective_verdict = "UNVERIFIED"
        effective_oracle_verified = False
    elif is_stale:
        status = "STALE"
        if verdict == "PASS" and (legacy_issues or stale_cache_exceeded):
            effective_verdict = "UNVERIFIED"
            effective_oracle_verified = False
    elif stale_cache_exceeded:
        status = "STALE-CACHE"
        if effective_verdict == "PASS":
            effective_verdict = "UNVERIFIED"
    elif verdict == "PASS" and legacy_issues:
        status = "LEGACY"
        effective_verdict = "UNVERIFIED"
        effective_oracle_verified = False
    else:
        status = "FRESH"

    return {
        "name": name,
        "tier": tier,
        "audit_class": eff_class,
        "verdict": effective_verdict,
        "recorded_verdict": verdict,
        "receipt_id": receipt_id,
        "recorded_utc": recorded_utc,
        "status": status,
        "changed": changed,
        "missing": missing,
        "added": added,
        "empty_inputs": empty_inputs,
        "file_count": len(recorded_files),
        "note": str(receipt.get("note") or ""),
        "anchor": str(receipt.get("anchor") or ""),
        "oracle_verified": effective_oracle_verified,
        "oracle": oracle,
        "coverage": cov_list,
        "issues": all_issues,
        "age_source": age_source,
        "age_hours": round(age_hours, 2) if age_hours is not None else None,
        "snapshot_ts": raw_snap_ts,
        "max_input_age_hours": eff_max_age_h,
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
    max_input_age_hours: float | None = None,
) -> list[dict[str, Any]]:
    """Verify freshness, integrity, snapshot age, and v1.11+ invariants of recorded audit receipts under `root`."""
    norm_max_age_h = _validate_max_age_hours(max_input_age_hours)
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
                max_input_age_hours=norm_max_age_h,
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
        header = f"[{status:11s}] T{tier} {r['name']} ({verdict}, {r['file_count']} files, id={rid})"
        details: list[str] = []
        if r.get("coverage"):
            details.append("cov=" + ",".join(r["coverage"][:6]))
        oracle = r.get("oracle")
        if isinstance(oracle, dict) and oracle.get("exit_code") is not None:
            details.append(f"oracle=exit:{oracle['exit_code']}")
        if r.get("max_input_age_hours") is not None or r.get("snapshot_ts"):
            age_s = "UNKNOWN" if r.get("age_hours") is None else f"{r['age_hours']:.1f}h"
            lim_s = f"/max={r['max_input_age_hours']:.1f}h" if r.get("max_input_age_hours") is not None else ""
            details.append(f"age={age_s}{lim_s}({r.get('age_source', 'unknown')})")
        if r.get("issues"):
            details.append("issues=" + ",".join(r["issues"][:4]))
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
    """Compact, timestamp-free prompt-hook indicator. Silent ONLY when all receipts are verified FRESH+PASS."""
    if not cwd and not audits_path:
        return ""
    try:
        root_p, store_p = resolve_audits_path(cwd or ".", audits_path)
        if not store_p.is_file():
            return ""
        results = check_audits(root=root_p, audits_path=store_p, fast_hook=True)
    except Exception:
        return ""

    # Fail-closed allowlist: silence ONLY on verified FRESH+PASS with zero invariant/integrity issues.
    flagged: list[tuple[int, int, dict[str, Any]]] = []
    for r in results:
        st = r["status"]
        vd = r["verdict"]
        tier = int(r.get("tier") or 3)
        if st == "FRESH" and vd == "PASS" and r.get("oracle_verified") and not r.get("issues"):
            continue
        if st in ("STALE", "INVALID"):
            sev = 0
        elif st == "STALE-CACHE" or vd == "FAIL":
            sev = 1
        elif st == "LEGACY" or vd == "UNVERIFIED":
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
        elif st in ("INVALID", "LEGACY", "STALE-CACHE", "UNCHECKED"):
            tok = f"audit:{st}({nm})"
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


def prune_legacy_audits(
    *,
    root: str | Path = ".",
    audits_path: str | Path | None = None,
    reason: str = "archived legacy pre-v1.11 receipt",
    dry_run: bool = False,
) -> list[str]:
    """Archive all LEGACY receipts into append-only `tombstones` in one atomic pass."""
    root_p, store_p = resolve_audits_path(root, audits_path)
    if not store_p.is_file():
        return []
    checked = check_audits(root=root_p, audits_path=store_p, fast_hook=False)
    legacy_names = [str(r["name"]) for r in checked if r.get("status") == "LEGACY"]
    if not legacy_names or dry_run:
        return legacy_names
    pruned: list[str] = []
    for nm in legacy_names:
        if remove_audit(nm, root=root_p, audits_path=store_p, reason=reason):
            pruned.append(nm)
    return pruned
