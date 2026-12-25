"""Lossless Verified + Refuted Fact Ledger for cross-session rollover.

Inspired by 2akouwu/reverify's ledger discipline: store ONLY grounded facts
(tiered PROVEN > TESTED > VERIFIED > OBSERVED) and negative memory (REFUTED),
with transitive `depends_on` invalidation, file-locked atomic updates, and a
compact lazy rollover index. Unverified prose stays in transcripts, never in
the ledger.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterator

from .redact import redact_text

LEDGER_SCHEMA_VERSION = 1
DEFAULT_LEDGER_PATH = os.path.expanduser(
    os.environ.get("ASKIT_LEDGER_PATH", ".ai/ledger.json")
)

TIERS = ("OBSERVED", "VERIFIED", "TESTED", "PROVEN")
TIER_RANK = {"OBSERVED": 0, "VERIFIED": 1, "TESTED": 2, "PROVEN": 3}
PINNED_RANK = 2  # PROVEN and TESTED stay pinned across bounded rollover views
VALID_STATUSES = ("ACTIVE", "REFUTED", "INVALIDATED")
SOURCES = ("oracle", "human", "synthetic_audience", "stale_cache")
SYNTHETIC_SOURCE = "synthetic_audience"
STALE_CACHE_SOURCE = "stale_cache"
_CAPPED_OBSERVED_SOURCES = frozenset({SYNTHETIC_SOURCE, STALE_CACHE_SOURCE})
SCOPES = ("author_internal", "world_grounding")
DEFAULT_SCOPE = "author_internal"
WORLD_SCOPE = "world_grounding"

INVARIANT_KINDS = ("NEVER", "MUST")
INVARIANT_AUTHORITIES = ("human", "oracle", "agent")
_INVARIANT_AUTH_RANK = {"human": 0, "oracle": 1, "agent": 2}
_INVARIANT_KIND_RANK = {"NEVER": 0, "MUST": 1}
_INVARIANT_SCOPE_RE = re.compile(r"\A[A-Za-z0-9_.:/-]{1,64}\Z")
_MIN_INVARIANT_CHARS = 4

_MIN_CLAIM_CHARS = 8
_WS_RE = re.compile(r"\s+")
_MAX_ROOT_WALK = 24


def find_workspace_root(start: str | Path | None = None) -> Path:
    """Walk upward from `start` to locate `.ai/ledger.json` or the nearest `.git` boundary.

    Stops at the nearest `.git` root (directory or worktree file) so nested repositories never
    silently inherit an ancestor repo's ledger. Falls back to `start.resolve()` if none is found.
    """
    cur = Path(os.path.expanduser(str(start))).resolve() if start else Path.cwd().resolve()
    if cur.is_file():
        cur = cur.parent
    probe = cur
    for _ in range(_MAX_ROOT_WALK):
        if (probe / ".ai" / "ledger.json").is_file():
            return probe
        if (probe / ".git").exists():
            return probe
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    return cur


def resolve_default_ledger_path(
    cwd: str | Path | None = None,
    explicit: str | Path | None = None,
) -> Path:
    """Resolve the target ledger path dynamically (explicit > ASKIT_LEDGER_PATH > git/workspace root)."""
    if explicit:
        return Path(os.path.expanduser(str(explicit)))
    env_path = os.environ.get("ASKIT_LEDGER_PATH", "").strip()
    if env_path:
        return Path(os.path.expanduser(env_path))
    return find_workspace_root(cwd) / ".ai" / "ledger.json"


def _configured_ephemeral_roots() -> list[Path]:
    """Derive ephemeral session/temp roots dynamically from SourceRoots, OS tempdir, and ASKIT_EPHEMERAL_ROOTS."""
    from .adapters import SourceRoots

    roots: list[Path] = [Path(tempfile.gettempdir()).resolve()]
    sr = SourceRoots()
    for raw in (sr.antigravity_dir, sr.codex_dir, sr.claude_dir, sr.qwen_dir, sr.gigacode_dir):
        if raw:
            roots.append(Path(os.path.expanduser(raw)).resolve())
    for extra in (os.environ.get("ASKIT_EPHEMERAL_ROOTS") or "").split(os.pathsep):
        if extra.strip():
            roots.append(Path(os.path.expanduser(extra.strip())).resolve())
    return roots


def is_ephemeral_session_dir(
    path: str | Path,
    *,
    ephemeral_roots: list[Path] | None = None,
) -> bool:
    """Return True if `path` sits inside an ephemeral agent-session or temp root outside any git repo."""
    p = Path(os.path.expanduser(str(path))).resolve()
    probe = p.parent if p.is_file() or p.suffix else p
    for _ in range(_MAX_ROOT_WALK):
        if (probe / ".git").exists():
            return False
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    roots = ephemeral_roots if ephemeral_roots is not None else _configured_ephemeral_roots()
    return any(p == root or p.is_relative_to(root) for root in roots)


def check_world_grounding_structure(entries: list[dict[str, Any]]) -> list[str]:
    """Check structural plane-isolation invariants for ACTIVE world_grounding entries (zero regex)."""
    by_id = {str(e.get("id") or ""): e for e in entries}
    issues: list[str] = []
    for e in entries:
        if e.get("scope", DEFAULT_SCOPE) != WORLD_SCOPE or e.get("status") != "ACTIVE":
            continue
        eid = str(e.get("id") or "?")
        if e.get("source") in _CAPPED_OBSERVED_SOURCES:
            issues.append(f"ledger:{eid} has source={e.get('source')!r} (not allowed in {WORLD_SCOPE})")
        for dep in e.get("depends_on") or []:
            parent = by_id.get(dep)
            if parent is not None and parent.get("scope", DEFAULT_SCOPE) != WORLD_SCOPE:
                issues.append(
                    f"ledger:{eid} depends on {parent.get('scope', DEFAULT_SCOPE)!r} entry {dep!r} (cross-plane leak)"
                )
        if str(e.get("oracle_hash") or "").strip():
            issues.append(
                f"ledger:{eid} carries local oracle_hash (candidate test runs belong in {DEFAULT_SCOPE!r})"
            )
        if not str(e.get("evidence") or "").strip():
            issues.append(
                f"ledger:{eid} missing external --evidence provenance required for {WORLD_SCOPE!r}"
            )
    return issues


def _now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_claim(text: str) -> str:
    return _WS_RE.sub(" ", text.strip()).lower()


def _entry_id(claim: str) -> str:
    return "f_" + hashlib.sha256(_normalize_claim(claim).encode("utf-8")).hexdigest()[:10]


def _invariant_id(kind: str, rule: str) -> str:
    norm = f"{kind.strip().upper()}::{_normalize_claim(rule)}"
    return "p_" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:10]


def _default_payload(name: str = "default") -> dict[str, Any]:
    return {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "name": name,
        "updated_utc": _now_utc(),
        "entries": [],
        "invariants": [],
    }


@contextlib.contextmanager
def _ledger_lock(path: str | Path) -> Iterator[None]:
    """Serialize read-modify-write mutations across concurrent sessions via flock."""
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


def _validate_entry(raw: Any, idx: int, path: Path) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"Corrupt ledger entry #{idx} (expected object) in {path}")
    eid = raw.get("id")
    claim = raw.get("claim")
    if not isinstance(eid, str) or not eid.strip():
        raise ValueError(f"Corrupt ledger entry #{idx} (missing string id) in {path}")
    if not isinstance(claim, str) or not claim.strip():
        raise ValueError(f"Corrupt ledger entry #{idx} (missing string claim) in {path}")
    st = str(raw.get("status", "")).strip().upper()
    if st not in VALID_STATUSES:
        raise ValueError(f"Corrupt ledger entry {eid!r} (invalid status {raw.get('status')!r}) in {path}")
    tier = str(raw.get("tier", "")).strip().upper()
    if tier not in TIER_RANK:
        raise ValueError(f"Corrupt ledger entry {eid!r} (invalid tier {raw.get('tier')!r}) in {path}")
    deps = raw.get("depends_on", [])
    if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
        raise ValueError(f"Corrupt ledger entry {eid!r} (invalid depends_on) in {path}")
    src_raw = raw.get("source")
    if "source" in raw:
        if not isinstance(src_raw, str) or not src_raw.strip():
            raise ValueError(f"Corrupt ledger entry {eid!r} (invalid source {src_raw!r}) in {path}")
        src = src_raw.strip().lower()
    else:
        if raw.get("promoted_from"):
            raise ValueError(
                f"Corrupt ledger entry {eid!r} (promoted_from set without explicit source) in {path}"
            )
        src = "oracle"
    if src not in SOURCES:
        raise ValueError(f"Corrupt ledger entry {eid!r} (invalid source {src_raw!r}) in {path}")
    pf_norm: str | None = None
    pf_raw = raw.get("promoted_from")
    if pf_raw is not None:
        if not isinstance(pf_raw, str) or pf_raw.strip().lower() not in SOURCES:
            raise ValueError(f"Corrupt ledger entry {eid!r} (invalid promoted_from {pf_raw!r}) in {path}")
        pf_norm = pf_raw.strip().lower()
        if pf_norm in _CAPPED_OBSERVED_SOURCES and src in _CAPPED_OBSERVED_SOURCES:
            raise ValueError(
                f"Corrupt ledger entry {eid!r} (promoted_from={pf_norm!r} with unpromoted source {src!r}) in {path}"
            )
    scope_raw = raw.get("scope")
    if "scope" in raw:
        if not isinstance(scope_raw, str) or not scope_raw.strip():
            raise ValueError(f"Corrupt ledger entry {eid!r} (invalid scope {scope_raw!r}) in {path}")
        scope = scope_raw.strip().lower()
    else:
        scope = DEFAULT_SCOPE
    if scope not in SCOPES:
        raise ValueError(f"Corrupt ledger entry {eid!r} (invalid scope {scope_raw!r}) in {path}")
    if src in _CAPPED_OBSERVED_SOURCES and scope == WORLD_SCOPE:
        raise ValueError(
            f"Corrupt ledger entry {eid!r}: source={src!r} cannot populate scope={WORLD_SCOPE!r} in {path}"
        )
    if src in _CAPPED_OBSERVED_SOURCES and TIER_RANK[tier] > TIER_RANK["OBSERVED"]:
        raise ValueError(
            f"Corrupt ledger entry {eid!r}: source={src!r} cannot exceed OBSERVED tier (got {tier!r}) in {path}"
        )
    if src in _CAPPED_OBSERVED_SOURCES and st == "REFUTED":
        raise ValueError(
            f"Corrupt ledger entry {eid!r}: source={src!r} cannot hold REFUTED status in {path}"
        )
    norm = dict(raw)
    norm["id"] = eid.strip()
    norm["status"] = st
    norm["tier"] = tier
    norm["source"] = src
    norm["scope"] = scope
    if pf_norm is not None:
        norm["promoted_from"] = pf_norm
    norm["depends_on"] = [d.strip() for d in deps if d.strip()]
    return norm


def _validate_invariant(raw: Any, idx: int, path: Path) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"Corrupt invariant #{idx} (expected object) in {path}")
    pid = raw.get("id")
    rule = raw.get("rule")
    if not isinstance(pid, str) or not pid.strip():
        raise ValueError(f"Corrupt invariant #{idx} (missing string id) in {path}")
    if not isinstance(rule, str) or not rule.strip():
        raise ValueError(f"Corrupt invariant {pid!r} (missing string rule) in {path}")
    kind = str(raw.get("kind", "")).strip().upper()
    if kind not in INVARIANT_KINDS:
        raise ValueError(f"Corrupt invariant {pid!r} (invalid kind {raw.get('kind')!r}) in {path}")
    auth = str(raw.get("authority", "human")).strip().lower()
    if auth not in INVARIANT_AUTHORITIES:
        raise ValueError(f"Corrupt invariant {pid!r} (invalid authority {raw.get('authority')!r}) in {path}")
    scope = str(raw.get("scope", "global")).strip()
    if not _INVARIANT_SCOPE_RE.match(scope):
        raise ValueError(f"Corrupt invariant {pid!r} (invalid scope {raw.get('scope')!r}) in {path}")
    active = raw.get("active", True)
    if not isinstance(active, bool):
        raise ValueError(f"Corrupt invariant {pid!r} (invalid active {active!r}) in {path}")
    norm = dict(raw)
    norm["id"] = pid.strip()
    norm["kind"] = kind
    norm["rule"] = rule.strip()
    norm["scope"] = scope
    norm["authority"] = auth
    norm["active"] = active
    return norm


def load_ledger(path: str | Path) -> dict[str, Any]:
    p = Path(os.path.expanduser(str(path)))
    if not p.is_file():
        return _default_payload(p.stem or "default")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Corrupt ledger JSON (expected object): {p}")
    sv = data.get("schema_version", 1)
    if isinstance(sv, bool) or not isinstance(sv, int) or sv < 1 or sv > LEDGER_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported ledger schema_version={sv!r} (max supported: {LEDGER_SCHEMA_VERSION}): {p}"
        )
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        raise ValueError(f"Corrupt ledger entries list: {p}")
    data["entries"] = [_validate_entry(e, i, p) for i, e in enumerate(raw_entries)]
    raw_invs = data.get("invariants", [])
    if not isinstance(raw_invs, list):
        raise ValueError(f"Corrupt ledger invariants list: {p}")
    data["invariants"] = [_validate_invariant(inv, i, p) for i, inv in enumerate(raw_invs)]
    return data


def _save_ledger_unlocked(path: str | Path, data: dict[str, Any]) -> Path:
    p = Path(os.path.expanduser(str(path))).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    data["schema_version"] = LEDGER_SCHEMA_VERSION
    data["updated_utc"] = _now_utc()
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".ledger.", suffix=".tmp")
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


def save_ledger(path: str | Path, data: dict[str, Any]) -> Path:
    with _ledger_lock(path):
        return _save_ledger_unlocked(path, data)


def _cascade_invalidate(entries: list[dict[str, Any]], root_id: str) -> list[str]:
    """Transitively mark ACTIVE entries whose `depends_on` references `root_id` as INVALIDATED."""
    invalidated: list[str] = []
    frontier = {root_id}
    while frontier:
        next_frontier: set[str] = set()
        for e in entries:
            if e.get("status") != "ACTIVE":
                continue
            deps = set(e.get("depends_on") or [])
            if deps & frontier:
                e["status"] = "INVALIDATED"
                e["invalidated_by"] = root_id
                e["updated_utc"] = _now_utc()
                eid = str(e.get("id") or "")
                if eid:
                    invalidated.append(eid)
                    next_frontier.add(eid)
        frontier = next_frontier
    return invalidated


def _check_dependencies(entries: list[dict[str, Any]], deps: list[str]) -> tuple[list[str], list[str]]:
    by_id = {str(e.get("id") or ""): e for e in entries}
    missing: list[str] = []
    bad: list[str] = []
    for d in deps:
        parent = by_id.get(d)
        if parent is None:
            missing.append(d)
        elif parent.get("status") in ("REFUTED", "INVALIDATED"):
            bad.append(f"{d}({parent['status']})")
    return missing, bad


def add_entry(
    path: str | Path,
    *,
    claim: str,
    tier: str = "VERIFIED",
    evidence: str = "",
    depends_on: list[str] | None = None,
    refuted: bool = False,
    reason: str = "",
    oracle_hash: str = "",
    entry_id: str | None = None,
    source: str = "oracle",
    scope: str = DEFAULT_SCOPE,
    strict_blind: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Record a grounded fact or REFUTED negative-memory entry with lock, dedup, & cascade."""
    clean_claim = redact_text(_WS_RE.sub(" ", claim.strip()))
    if len(clean_claim) < _MIN_CLAIM_CHARS:
        raise ValueError(
            f"Claim too short/trivial (<{_MIN_CLAIM_CHARS} chars); refusing to pad ledger: {clean_claim!r}"
        )
    tier_u = tier.strip().upper()
    if tier_u not in TIER_RANK:
        raise ValueError(f"Invalid tier {tier!r}; expected one of {', '.join(TIERS)}")
    src_l = source.strip().lower()
    if src_l not in SOURCES:
        raise ValueError(f"Invalid source {source!r}; expected one of {', '.join(SOURCES)}")
    scope_l = scope.strip().lower()
    if scope_l not in SCOPES:
        raise ValueError(f"Invalid scope {scope!r}; expected one of {', '.join(SCOPES)}")
    if src_l in _CAPPED_OBSERVED_SOURCES and scope_l == WORLD_SCOPE:
        raise ValueError(
            f"source={src_l!r} cannot write to scope={WORLD_SCOPE!r}; "
            "world grounding must come from oracle or human evidence."
        )
    if src_l in _CAPPED_OBSERVED_SOURCES and refuted:
        raise ValueError(
            f"source={src_l!r} cannot emit REFUTED verdicts; verify with an oracle or human first."
        )
    if src_l in _CAPPED_OBSERVED_SOURCES and TIER_RANK[tier_u] > TIER_RANK["OBSERVED"]:
        raise ValueError(
            f"source={src_l!r} is capped at OBSERVED tier (got {tier_u}); "
            "verify with an oracle or human before promoting."
        )
    clean_ev = redact_text(evidence.strip())
    clean_reason = redact_text(reason.strip())
    clean_hash = redact_text(oracle_hash.strip())
    if scope_l == WORLD_SCOPE and strict_blind:
        if clean_hash:
            raise ValueError(
                f"Refusing --oracle-hash in scope={WORLD_SCOPE!r} (--strict-blind): "
                f"candidate test runs belong in scope={DEFAULT_SCOPE!r}."
            )
        if not clean_ev and not refuted:
            raise ValueError(
                f"scope={WORLD_SCOPE!r} under --strict-blind requires non-empty external --evidence provenance."
            )
    if tier_u in ("PROVEN", "TESTED") and not clean_ev and not refuted:
        raise ValueError(f"Tier {tier_u} requires non-empty --evidence (command/path:line/hash).")
    if refuted and not (clean_reason or clean_ev):
        raise ValueError("REFUTED entry requires non-empty --reason or --evidence.")

    deps = [d.strip() for d in (depends_on or []) if d and d.strip()]
    norm = _normalize_claim(clean_claim)
    req_id = entry_id.strip() if entry_id and entry_id.strip() else None

    with _ledger_lock(path):
        data = load_ledger(path)
        entries: list[dict[str, Any]] = data["entries"]

        # Precedence: check both explicit entry_id and normalized claim independently.
        by_id_match = next((e for e in entries if req_id and e.get("id") == req_id), None)
        by_claim_match = next((e for e in entries if _normalize_claim(str(e.get("claim") or "")) == norm), None)

        if by_id_match is not None and _normalize_claim(str(by_id_match.get("claim") or "")) != norm:
            raise ValueError(
                f"Entry id {req_id!r} already exists with a different claim; refusing silent claim overwrite."
            )
        if not refuted and by_claim_match is not None and by_claim_match.get("status") == "REFUTED":
            raise ValueError(
                f"Refusing to silently reactivate REFUTED claim {by_claim_match['id']!r}; negative memory is sticky."
            )
        existing = by_id_match if by_id_match is not None else by_claim_match

        merged_deps = list(dict.fromkeys((list(existing.get("depends_on") or []) if existing else []) + deps))
        missing_deps, bad_deps = _check_dependencies(entries, merged_deps)
        if missing_deps:
            raise ValueError(f"Unknown depends_on parent IDs not found in ledger: {', '.join(missing_deps)}")
        if not refuted and bad_deps:
            raise ValueError(
                f"Cannot record ACTIVE entry depending on REFUTED/INVALIDATED parents: {', '.join(bad_deps)}"
            )
        if scope_l == WORLD_SCOPE and merged_deps:
            by_id_cur = {str(e.get("id") or ""): e for e in entries}
            cross_plane = [
                f"{d}({by_id_cur[d].get('scope', DEFAULT_SCOPE)})"
                for d in merged_deps
                if d in by_id_cur and by_id_cur[d].get("scope", DEFAULT_SCOPE) != WORLD_SCOPE
            ]
            if cross_plane:
                raise ValueError(
                    f"Cannot record {WORLD_SCOPE!r} entry depending on non-world parents: {', '.join(cross_plane)}"
                )
        if not refuted and existing is not None and existing.get("status") == "REFUTED":
            raise ValueError(
                f"Refusing to silently reactivate REFUTED entry {existing['id']!r}; negative memory is sticky."
            )

        now = _now_utc()
        status = "REFUTED" if refuted else "ACTIVE"
        if existing is not None:
            prev_src = str(existing.get("source") or "oracle")
            if prev_src not in _CAPPED_OBSERVED_SOURCES and src_l in _CAPPED_OBSERVED_SOURCES:
                raise ValueError(
                    f"Refusing to mutate {prev_src!r} ledger entry {existing['id']!r} from source={src_l!r}."
                )
            if prev_src in _CAPPED_OBSERVED_SOURCES and src_l not in _CAPPED_OBSERVED_SOURCES:
                if not clean_ev and not refuted:
                    raise ValueError(
                        f"Promoting {prev_src!r} entry {existing['id']!r} to {src_l!r} requires non-empty --evidence."
                    )
                existing["promoted_from"] = prev_src
                existing["source"] = src_l
            else:
                existing["source"] = src_l
            if not refuted and existing.get("status") == "ACTIVE":
                if TIER_RANK[tier_u] > TIER_RANK.get(str(existing.get("tier") or "OBSERVED"), 0):
                    existing["tier"] = tier_u
            else:
                existing["tier"] = tier_u
            if scope_l == WORLD_SCOPE or existing.get("scope", DEFAULT_SCOPE) != WORLD_SCOPE:
                existing["scope"] = scope_l
            existing["status"] = status
            if clean_ev:
                existing["evidence"] = clean_ev
            if deps:
                existing["depends_on"] = merged_deps
            if clean_reason:
                existing["reason"] = clean_reason
            if clean_hash:
                existing["oracle_hash"] = clean_hash
            existing["updated_utc"] = now
            existing.pop("invalidated_by", None)
            target = existing
        else:
            eid = req_id or _entry_id(clean_claim)
            existing_ids = {str(e.get("id") or "") for e in entries}
            suffix = 1
            base_eid = eid
            while eid in existing_ids:
                suffix += 1
                eid = f"{base_eid}_{suffix}"
            target = {
                "id": eid,
                "status": status,
                "tier": tier_u,
                "source": src_l,
                "scope": scope_l,
                "claim": clean_claim,
                "evidence": clean_ev,
                "depends_on": deps,
                "created_utc": now,
                "updated_utc": now,
            }
            if clean_reason:
                target["reason"] = clean_reason
            if clean_hash:
                target["oracle_hash"] = clean_hash
            entries.append(target)

        invalidated: list[str] = []
        if refuted:
            invalidated = _cascade_invalidate(entries, str(target["id"]))

        _save_ledger_unlocked(path, data)
        return target, invalidated


def refute_entry(
    path: str | Path,
    *,
    entry_id: str,
    reason: str,
    evidence: str = "",
    oracle_hash: str = "",
    source: str = "oracle",
) -> tuple[dict[str, Any], list[str]]:
    """Mark an existing ledger entry REFUTED and cascade-invalidate dependents."""
    src_l = source.strip().lower()
    if src_l not in SOURCES:
        raise ValueError(f"Invalid source {source!r}; expected one of {', '.join(SOURCES)}")
    if src_l in _CAPPED_OBSERVED_SOURCES:
        raise ValueError(
            f"source={src_l!r} cannot emit REFUTED verdicts; verify with an oracle or human first."
        )
    clean_reason = redact_text(reason.strip())
    clean_ev = redact_text(evidence.strip())
    clean_hash = redact_text(oracle_hash.strip())
    if not (clean_reason or clean_ev):
        raise ValueError("refute_entry requires non-empty --reason or --evidence.")

    with _ledger_lock(path):
        data = load_ledger(path)
        entries: list[dict[str, Any]] = data["entries"]
        target = next((e for e in entries if e.get("id") == entry_id), None)
        if target is None:
            raise KeyError(f"Ledger entry not found: {entry_id!r}")
        if target.get("source") == SYNTHETIC_SOURCE:
            target["promoted_from"] = SYNTHETIC_SOURCE
            target["source"] = src_l
        target["status"] = "REFUTED"
        if clean_reason:
            target["reason"] = clean_reason
        if clean_ev:
            target["evidence"] = clean_ev
        if clean_hash:
            target["oracle_hash"] = clean_hash
        target["updated_utc"] = _now_utc()
        invalidated = _cascade_invalidate(entries, entry_id)
        _save_ledger_unlocked(path, data)
        return target, invalidated


def is_human_authorized(explicit_grant: bool | None = None) -> bool:
    """Return True only for an explicit grant, ASKIT_HUMAN_GRANT=1, or interactive human TTY (not agent mode)."""
    if explicit_grant is not None:
        return bool(explicit_grant)
    if os.environ.get("ASKIT_HUMAN_GRANT", "").strip() == "1":
        return True
    if os.environ.get("ASKIT_AGENT_MODE", "").strip() == "1":
        return False
    try:
        return bool(hasattr(sys.stdin, "isatty") and sys.stdin.isatty())
    except Exception:
        return False


def add_invariant(
    path: str | Path,
    *,
    kind: str,
    rule: str,
    scope: str = "global",
    authority: str = "agent",
    reason: str = "",
    invariant_id: str | None = None,
    human_authorized: bool | None = None,
) -> dict[str, Any]:
    """Pin or update a durable NEVER/MUST invariant in `.ai/ledger.json` (data-driven, atomic, secret-redacted).

    Non-nagging authority protection:
    - Agents can freely pin operational invariants (`authority="agent"`) without human approval.
    - Non-interactive `authority="human"` claims are transparently recorded as `authority="agent"` with
      `claimed_authority="human"` (tamper-evident, zero workflow stall).
    - Existing `authority="human"` invariants are immutable to unattested agent calls.
    """
    kind_u = str(kind or "").strip().upper()
    if kind_u not in INVARIANT_KINDS:
        raise ValueError(f"Invalid invariant kind {kind!r}; expected one of {', '.join(INVARIANT_KINDS)}")
    auth_l = str(authority or "agent").strip().lower()
    if auth_l not in INVARIANT_AUTHORITIES:
        raise ValueError(f"Invalid authority {authority!r}; expected one of {', '.join(INVARIANT_AUTHORITIES)}")
    human_ok = is_human_authorized(human_authorized)
    claimed_authority = ""
    if auth_l == "human" and not human_ok:
        claimed_authority = "human"
        auth_l = "agent"
    clean_scope = str(scope or "global").strip()
    if not _INVARIANT_SCOPE_RE.match(clean_scope):
        raise ValueError(f"Invalid invariant scope {scope!r}: use 1-64 chars of [A-Za-z0-9_.:/-].")
    clean_rule = redact_text(_WS_RE.sub(" ", str(rule or "").strip()))
    if len(clean_rule) < _MIN_INVARIANT_CHARS:
        raise ValueError(f"Invariant rule too short (min {_MIN_INVARIANT_CHARS} chars).")
    clean_reason = redact_text(_WS_RE.sub(" ", str(reason or "").strip()))

    with _ledger_lock(path):
        data = load_ledger(path)
        invs: list[dict[str, Any]] = data.setdefault("invariants", [])
        pid = (invariant_id or "").strip() or _invariant_id(kind_u, clean_rule)
        now = _now_utc()
        existing = next(
            (
                x
                for x in invs
                if x.get("id") == pid
                or (
                    x.get("kind") == kind_u
                    and _normalize_claim(str(x.get("rule") or "")) == _normalize_claim(clean_rule)
                )
            ),
            None,
        )
        if existing is not None:
            if existing.get("authority") == "human" and not human_ok:
                raise PermissionError(
                    f"Cannot modify human-authorized invariant {existing['id']!r} without interactive TTY "
                    "or ASKIT_HUMAN_GRANT=1."
                )
            existing["kind"] = kind_u
            existing["rule"] = clean_rule
            existing["scope"] = clean_scope
            existing["authority"] = auth_l
            existing["active"] = True
            if claimed_authority:
                existing["claimed_authority"] = claimed_authority
            else:
                existing.pop("claimed_authority", None)
            if clean_reason:
                existing["reason"] = clean_reason
            existing["updated_utc"] = now
            target = existing
        else:
            target = {
                "id": pid,
                "kind": kind_u,
                "rule": clean_rule,
                "scope": clean_scope,
                "authority": auth_l,
                "active": True,
                "created_utc": now,
                "updated_utc": now,
            }
            if claimed_authority:
                target["claimed_authority"] = claimed_authority
            if clean_reason:
                target["reason"] = clean_reason
            invs.append(target)
        _save_ledger_unlocked(path, data)
        return dict(target)


def list_invariants(
    path: str | Path,
    *,
    active_only: bool = True,
    scope: str | None = None,
    include_global: bool = True,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """Return pinned invariants sorted by authority (human first), kind (NEVER before MUST), then recency."""
    data = load_ledger(path)
    invs = list(data.get("invariants") or [])
    if active_only:
        invs = [x for x in invs if x.get("active", True)]
    if scope is not None:
        sc = scope.strip()
        if sc:
            allowed = ("global", sc) if include_global else (sc,)
            invs = [x for x in invs if x.get("scope") in allowed]
    if kind is not None:
        ku = kind.strip().upper()
        if ku not in INVARIANT_KINDS:
            raise ValueError(f"Invalid invariant kind {kind!r}; expected one of {', '.join(INVARIANT_KINDS)}")
        invs = [x for x in invs if x.get("kind") == ku]
    invs.sort(key=lambda x: str(x.get("updated_utc") or ""), reverse=True)
    invs.sort(
        key=lambda x: (
            _INVARIANT_AUTH_RANK.get(str(x.get("authority") or "agent"), 9),
            _INVARIANT_KIND_RANK.get(str(x.get("kind") or "MUST"), 9),
        )
    )
    return invs


def remove_invariant(
    path: str | Path,
    *,
    invariant_id: str,
    disable_only: bool = False,
    human_authorized: bool | None = None,
) -> bool:
    """Remove or soft-disable a pinned invariant by ID (human-owned pins require human TTY or ASKIT_HUMAN_GRANT=1)."""
    target_id = str(invariant_id or "").strip()
    if not target_id:
        raise ValueError("Invariant ID is required.")
    p = Path(os.path.expanduser(str(path)))
    if not p.is_file():
        return False
    with _ledger_lock(path):
        data = load_ledger(path)
        invs: list[dict[str, Any]] = data.get("invariants") or []
        idx = next((i for i, x in enumerate(invs) if x.get("id") == target_id), None)
        if idx is None:
            return False
        if invs[idx].get("authority") == "human" and not is_human_authorized(human_authorized):
            raise PermissionError(
                f"Cannot remove or disable human-authorized invariant {target_id!r} without interactive TTY "
                "or ASKIT_HUMAN_GRANT=1."
            )
        if disable_only:
            invs[idx]["active"] = False
            invs[idx]["updated_utc"] = _now_utc()
        else:
            del invs[idx]
        _save_ledger_unlocked(path, data)
        return True


def ledger_counts(data: dict[str, Any]) -> dict[str, int]:
    counts = {
        "pins": 0,
        "unattested_human_claims": 0,
        "proven": 0,
        "tested": 0,
        "verified": 0,
        "observed": 0,
        "synthetic": 0,
        "stale_cache": 0,
        "refuted": 0,
        "invalidated": 0,
    }
    for inv in data.get("invariants") or []:
        if inv.get("active", True):
            counts["pins"] += 1
            if inv.get("claimed_authority") == "human" and inv.get("authority") != "human":
                counts["unattested_human_claims"] += 1
    for e in data.get("entries") or []:
        st = str(e.get("status") or "ACTIVE").upper()
        if st == "REFUTED":
            counts["refuted"] += 1
        elif st == "INVALIDATED":
            counts["invalidated"] += 1
        elif st == "ACTIVE":
            t = str(e.get("tier") or "OBSERVED").lower()
            if t in counts:
                counts[t] += 1
            if e.get("source") == SYNTHETIC_SOURCE:
                counts["synthetic"] += 1
            elif e.get("source") == STALE_CACHE_SOURCE:
                counts["stale_cache"] += 1
    return counts


def format_rollover_index(
    path: str | Path,
    *,
    max_facts: int = 12,
    scope: str | None = None,
) -> str:
    """Emit a 1-line lazy rollover index plus pinned invariants and PROVEN/TESTED/REFUTED entries."""
    p = Path(os.path.expanduser(str(path)))
    data = load_ledger(p)
    entries: list[dict[str, Any]] = data.get("entries") or []
    active_invs = [x for x in (data.get("invariants") or []) if x.get("active", True)]
    active_invs.sort(key=lambda x: str(x.get("updated_utc") or ""), reverse=True)
    active_invs.sort(
        key=lambda x: (
            _INVARIANT_AUTH_RANK.get(str(x.get("authority") or "agent"), 9),
            _INVARIANT_KIND_RANK.get(str(x.get("kind") or "MUST"), 9),
        )
    )
    scope_part = ""
    if scope is not None:
        scope_l = scope.strip().lower()
        if scope_l not in SCOPES:
            raise ValueError(f"Invalid scope {scope!r}; expected one of {', '.join(SCOPES)}")
        entries = [e for e in entries if e.get("scope", DEFAULT_SCOPE) == scope_l]
        scope_part = f" scope={scope_l}"
    counts = ledger_counts({"entries": entries, "invariants": active_invs})
    name = str(data.get("name") or p.stem or "default")
    pin_part = f" pins={counts['pins']}" if counts["pins"] else ""
    syn_part = f" synthetic={counts['synthetic']}" if counts["synthetic"] else ""
    sc_part = f" stale_cache={counts['stale_cache']}" if counts["stale_cache"] else ""
    hdr = (
        f"[ledger:{name}{scope_part}{pin_part} proven={counts['proven']} tested={counts['tested']} "
        f"verified={counts['verified']} observed={counts['observed']}{syn_part}{sc_part} "
        f"refuted={counts['refuted']} invalidated={counts['invalidated']} file={p}]"
    )
    pinned_active = [
        e for e in entries
        if e["status"] == "ACTIVE" and TIER_RANK[e["tier"]] >= PINNED_RANK
    ]
    refuted = [e for e in entries if e["status"] == "REFUTED"]
    other_active = [
        e for e in entries
        if e["status"] == "ACTIVE" and TIER_RANK[e["tier"]] < PINNED_RANK
    ]
    # Highest tier first; within same tier, most recently updated first.
    pinned_active.sort(key=lambda e: str(e.get("updated_utc") or ""), reverse=True)
    pinned_active.sort(key=lambda e: -TIER_RANK[e["tier"]])
    refuted.sort(key=lambda e: str(e.get("updated_utc") or ""), reverse=True)
    other_active.sort(key=lambda e: str(e.get("updated_utc") or ""), reverse=True)

    budget_other = max(0, max_facts - len(pinned_active) - len(refuted))
    recent_other = other_active[:budget_other]

    lines = [hdr]
    if active_invs:
        lines.append("\n### Pinned Invariants (NEVER / MUST)")
        for inv in active_invs:
            sc_tag = f" ({inv['scope']})" if inv.get("scope") and inv["scope"] != "global" else ""
            rsn = f" — {inv['reason']}" if inv.get("reason") else ""
            lines.append(f"- `{inv['id']}` **[{inv['kind']}:{inv['authority']}]**{sc_tag} {inv['rule']}{rsn}")
    if pinned_active:
        lines.append("\n### Pinned Grounded Facts (PROVEN / TESTED)")
        for e in pinned_active:
            ev = f" — `{e['evidence']}`" if e.get("evidence") else ""
            lines.append(f"- `{e['id']}` **[{e['tier']}]** {e['claim']}{ev}")
    if refuted:
        lines.append("\n### Negative Memory (REFUTED — Do Not Re-Propose)")
        for e in refuted:
            rsn = f" | reason: {e['reason']}" if e.get("reason") else ""
            oh = f" | hash: `{e['oracle_hash']}`" if e.get("oracle_hash") else ""
            lines.append(f"- `{e['id']}` **[REFUTED]** {e['claim']}{rsn}{oh}")
    if recent_other:
        lines.append("\n### Recent Verified / Observed")
        for e in recent_other:
            ev = f" — `{e['evidence']}`" if e.get("evidence") else ""
            if e.get("source") == SYNTHETIC_SOURCE:
                src_badge = " [SYNTHETIC · NOT EVIDENCE]"
            elif e.get("source") == STALE_CACHE_SOURCE:
                src_badge = " [STALE-CACHE]"
            else:
                src_badge = ""
            lines.append(f"- `{e['id']}` [{e['tier']}]{src_badge} {e['claim']}{ev}")
    return "\n".join(lines).rstrip() + "\n"
