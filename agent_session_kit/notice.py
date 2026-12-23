"""Cross-session Shared Decisions & Release Notices feed with METR anti-contagion controls.

Append-only, file-locked (`fcntl.flock`), `0600`-hardened, secret-redacted JSON store at
`~/.local/share/ai-sessions-backup/notices.json` (overridable via `ASKIT_NOTICES_PATH`).

Anti-contagion & multi-team seams:
- Required `namespace` (default `local/default`) and `ttl_hours` (default 72h; finite required for agents).
- Non-expanding authority: `authority="agent"` may ONLY post `observation` or `release` reports
  (rendered with `[UNTRUSTED-PEER]`); `policy` and `decision` require `authority="human"` and
  optionally fail-closed SSH signature verification via `ASKIT_ALLOWED_SIGNERS`.
- Cross-namespace reads (`include_external=True`) expose ONLY `observation`/`release` (never `policy`).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Iterator

from .redact import redact_text
from .signing import verify_human_authority

NOTICES_SCHEMA_VERSION = 1
DEFAULT_NOTICES_PATH = os.path.expanduser(
    os.environ.get("ASKIT_NOTICES_PATH", "~/.local/share/ai-sessions-backup/notices.json")
)
NOTICE_TAGS = ("observation", "release", "decision", "policy", "warning")
AGENT_ALLOWED_TAGS = ("observation", "release")
AUTHORITIES = ("agent", "human")
DEFAULT_NAMESPACE = "local/default"
DEFAULT_TTL_HOURS = 72.0
MAX_AGENT_TTL_HOURS = 168.0
MAX_HUMAN_TTL_HOURS = 87600.0  # 10 years; prevents timedelta OverflowError on huge floats
_NS_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,63}$")
_WS_RE = re.compile(r"\s+")


def _now_dt() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _fmt_utc(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return dt.datetime.fromisoformat(s).astimezone(dt.timezone.utc)
    except ValueError:
        return None


def _norm_msg(text: str) -> str:
    return _WS_RE.sub(" ", text.strip()).lower()


def _notice_id(namespace: str, message: str) -> str:
    return "n_" + hashlib.sha256(f"{namespace}|{_norm_msg(message)}".encode("utf-8")).hexdigest()[:10]


def _validate_namespace(ns: str) -> str:
    clean = ns.strip()
    if (
        not clean
        or not _NS_RE.fullmatch(clean)
        or ".." in clean
        or "//" in clean
        or clean.endswith("/")
        or "." in clean.split("/")
    ):
        raise ValueError(
            f"Invalid namespace {ns!r}: use 1-64 chars matching [A-Za-z0-9_][A-Za-z0-9_./-]* without '..', '//', or trailing '/'."
        )
    return clean


@contextlib.contextmanager
def _notices_lock(path: str | Path) -> Iterator[None]:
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


def _validate_notice_record(raw: Any, idx: int, path: Path) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"Corrupt notice #{idx} in {path}")
    has_explicit_auth = "authority" in raw and raw.get("authority") is not None and str(raw.get("authority")).strip() != ""
    auth = str(raw.get("authority") or "agent").strip().lower()
    if auth not in AUTHORITIES:
        raise ValueError(f"Corrupt notice #{idx} (invalid authority {auth!r}) in {path}")
    tag = str(raw.get("tag") or "observation").strip().lower()
    if tag not in NOTICE_TAGS:
        raise ValueError(f"Corrupt notice #{idx} (invalid tag {tag!r}) in {path}")
    legacy_tag: str | None = None
    if auth == "agent" and tag not in AGENT_ALLOWED_TAGS:
        if not has_explicit_auth:
            # Backward-compatible migration for v1.4.0 records written before `authority` existed:
            # NEVER elevate unauthenticated legacy records to `human`; demote to untrusted observation.
            legacy_tag = tag
            tag = "observation"
        else:
            raise ValueError(
                f"Corrupt notice #{idx}: authority='agent' cannot hold tag={tag!r} in {path}"
            )
    ns = _validate_namespace(str(raw.get("namespace") or DEFAULT_NAMESPACE))
    if auth == "human" and not ns.startswith("local/"):
        sig = raw.get("signature")
        if not isinstance(sig, dict) or sig.get("status") != "ssh-verified":
            raise ValueError(
                f"Corrupt notice #{idx}: non-local human notice in {ns!r} must have ssh-verified signature in {path}"
            )
    norm = dict(raw)
    norm["authority"] = auth
    norm["tag"] = tag
    norm["namespace"] = ns
    if legacy_tag is not None:
        norm["legacy_tag"] = legacy_tag
    return norm


def load_notices(path: str | Path = DEFAULT_NOTICES_PATH) -> dict[str, Any]:
    p = Path(os.path.expanduser(str(path)))
    if not p.is_file():
        return {"schema_version": NOTICES_SCHEMA_VERSION, "updated_utc": _fmt_utc(_now_dt()), "notices": []}
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Corrupt notices JSON (expected object): {p}")
    sv = data.get("schema_version", 1)
    if isinstance(sv, bool) or not isinstance(sv, int) or sv < 1 or sv > NOTICES_SCHEMA_VERSION:
        raise ValueError(f"Unsupported notices schema_version={sv!r} (max {NOTICES_SCHEMA_VERSION}): {p}")
    items = data.get("notices")
    if not isinstance(items, list):
        raise ValueError(f"Corrupt notices list in {p}")
    data["notices"] = [_validate_notice_record(x, i, p) for i, x in enumerate(items)]
    return data


def _save_unlocked(path: str | Path, data: dict[str, Any]) -> Path:
    p = Path(os.path.expanduser(str(path))).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    data["schema_version"] = NOTICES_SCHEMA_VERSION
    data["updated_utc"] = _fmt_utc(_now_dt())
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".notices.", suffix=".tmp")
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


def post_notice(
    message: str,
    *,
    path: str | Path = DEFAULT_NOTICES_PATH,
    tag: str = "observation",
    authority: str = "agent",
    namespace: str = DEFAULT_NAMESPACE,
    ttl_hours: float = DEFAULT_TTL_HOURS,
    source: str = "",
    ref: str = "",
    principal: str | None = None,
    signature_file: str | None = None,
    allowed_signers: str | None = None,
    extensions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Post a scoped, TTL-bounded, anti-contagion cross-session notice."""
    clean_msg = redact_text(_WS_RE.sub(" ", message.strip()))
    if len(clean_msg) < 6:
        raise ValueError("Notice message too short (<6 chars).")
    tag_l = tag.strip().lower()
    if tag_l not in NOTICE_TAGS:
        raise ValueError(f"Invalid notice tag {tag!r}; expected one of {', '.join(NOTICE_TAGS)}")
    auth_l = authority.strip().lower()
    if auth_l not in AUTHORITIES:
        raise ValueError(f"Invalid authority {authority!r}; expected one of {', '.join(AUTHORITIES)}")
    ns = _validate_namespace(namespace)
    if extensions is not None and not isinstance(extensions, dict):
        raise ValueError("extensions must be a JSON object.")

    if auth_l == "agent" and tag_l not in AGENT_ALLOWED_TAGS:
        raise ValueError(
            f"authority='agent' may only post {AGENT_ALLOWED_TAGS}; "
            f"tag={tag_l!r} requires --authority human (non-expanding authority)."
        )
    if not math.isfinite(ttl_hours) or ttl_hours < 0 or ttl_hours > MAX_HUMAN_TTL_HOURS:
        raise ValueError(f"ttl_hours must be finite and in [0, {MAX_HUMAN_TTL_HOURS:g}].")
    if auth_l == "agent" and (ttl_hours == 0 or ttl_hours > MAX_AGENT_TTL_HOURS):
        raise ValueError(
            f"authority='agent' requires a finite ttl_hours in (0, {MAX_AGENT_TTL_HOURS:g}] (got {ttl_hours})."
        )

    sig_info: dict[str, str] | None = None
    if auth_l == "human":
        sig_info = verify_human_authority(
            kind="notice",
            fields={"namespace": ns, "tag": tag_l, "message": clean_msg},
            principal=principal,
            signature_file=signature_file,
            allowed_signers=allowed_signers,
            require_verified=(not ns.startswith("local/")),
        )

    clean_src = redact_text(source.strip())
    clean_ref = redact_text(ref.strip())
    now_dt = _now_dt()
    now_s = _fmt_utc(now_dt)
    exp_s = _fmt_utc(now_dt + dt.timedelta(hours=float(ttl_hours))) if ttl_hours > 0 else ""

    with _notices_lock(path):
        data = load_notices(path)
        items: list[dict[str, Any]] = data["notices"]
        norm = _norm_msg(clean_msg)
        existing = next(
            (x for x in items if x.get("namespace") == ns and _norm_msg(str(x.get("message") or "")) == norm),
            None,
        )
        if existing is not None:
            if existing.get("authority") == "human" and auth_l == "agent":
                raise ValueError(
                    f"Refusing to overwrite human notice {existing['id']!r} from authority='agent'."
                )
            existing["tag"] = tag_l
            existing["authority"] = auth_l
            existing["ttl_hours"] = float(ttl_hours)
            existing["expires_utc"] = exp_s
            if sig_info is not None:
                existing["signature"] = sig_info
            if clean_src:
                existing["source"] = clean_src
            if clean_ref:
                existing["ref"] = clean_ref
            if extensions is not None:
                existing["extensions"] = extensions
            existing["updated_utc"] = now_s
            target = existing
        else:
            target = {
                "id": _notice_id(ns, clean_msg),
                "namespace": ns,
                "authority": auth_l,
                "tag": tag_l,
                "message": clean_msg,
                "source": clean_src,
                "ref": clean_ref,
                "ttl_hours": float(ttl_hours),
                "expires_utc": exp_s,
                "created_utc": now_s,
                "updated_utc": now_s,
            }
            if sig_info is not None:
                target["signature"] = sig_info
            if extensions is not None:
                target["extensions"] = extensions
            items.append(target)
        _save_unlocked(path, data)
        return target


def list_notices(
    path: str | Path = DEFAULT_NOTICES_PATH,
    *,
    limit: int = 10,
    tag: str | None = None,
    namespace: str | None = None,
    include_external: bool = False,
    include_expired: bool = False,
) -> list[dict[str, Any]]:
    data = load_notices(path)
    items: list[dict[str, Any]] = list(data.get("notices") or [])
    now_dt = _now_dt()

    if not include_expired:
        active: list[dict[str, Any]] = []
        for x in items:
            exp = _parse_utc(x.get("expires_utc"))
            if exp is not None and exp <= now_dt:
                continue
            active.append(x)
        items = active

    if namespace is not None:
        ns = _validate_namespace(namespace)
        scoped: list[dict[str, Any]] = []
        for x in items:
            if x.get("namespace") == ns:
                scoped.append(x)
            elif include_external and x.get("tag") in AGENT_ALLOWED_TAGS:
                # Cross-namespace reads NEVER propagate policy/decision norms
                scoped.append(x)
        items = scoped

    if tag:
        tag_l = tag.strip().lower()
        if tag_l not in NOTICE_TAGS:
            raise ValueError(f"Invalid notice tag {tag!r}; expected one of {', '.join(NOTICE_TAGS)}")
        items = [x for x in items if str(x.get("tag") or "").lower() == tag_l]

    items.sort(key=lambda x: str(x.get("updated_utc") or x.get("created_utc") or ""), reverse=True)
    return items[: max(0, int(limit))]


def format_notices_markdown(
    path: str | Path = DEFAULT_NOTICES_PATH,
    *,
    limit: int = 8,
    tag: str | None = None,
    namespace: str | None = None,
    include_external: bool = False,
) -> str:
    items = list_notices(
        path,
        limit=limit,
        tag=tag,
        namespace=namespace,
        include_external=include_external,
    )
    if not items:
        return ""
    lines = []
    for n in items:
        auth = str(n.get("authority") or "agent")
        if auth == "agent":
            auth_badge = " [UNTRUSTED-PEER]"
        else:
            sig = n.get("signature") if isinstance(n.get("signature"), dict) else {}
            if sig.get("status") == "ssh-verified":
                auth_badge = f" [SSH-VERIFIED:{sig.get('principal', 'human')}]"
            else:
                auth_badge = " [unsigned-local]"
        ns_badge = f" `[ns:{n.get('namespace', DEFAULT_NAMESPACE)}]`"
        src = f" ({n['source']})" if n.get("source") else ""
        ref = f" — `{n['ref']}`" if n.get("ref") else ""
        ts = str(n.get("updated_utc") or n.get("created_utc") or "")[:16]
        lines.append(
            f"- `{n['id']}` **[{str(n.get('tag', 'observation')).upper()}]**{auth_badge}{ns_badge}{src} "
            f"{n['message']}{ref} _({ts})_"
        )
    return "\n".join(lines) + "\n"
