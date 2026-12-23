"""Cross-session Shared Decisions & Release Notices feed (eliminates manual copy-paste webhooks).

Append-only, file-locked (`fcntl.flock`), `0600`-hardened, secret-redacted JSON store at
`~/.local/share/ai-sessions-backup/notices.json` (overridable via `ASKIT_NOTICES_PATH`).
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

NOTICES_SCHEMA_VERSION = 1
DEFAULT_NOTICES_PATH = os.path.expanduser(
    os.environ.get("ASKIT_NOTICES_PATH", "~/.local/share/ai-sessions-backup/notices.json")
)
NOTICE_TAGS = ("release", "decision", "policy", "warning")
_WS_RE = re.compile(r"\s+")


def _now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_msg(text: str) -> str:
    return _WS_RE.sub(" ", text.strip()).lower()


def _notice_id(message: str) -> str:
    return "n_" + hashlib.sha256(_norm_msg(message).encode("utf-8")).hexdigest()[:10]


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


def load_notices(path: str | Path = DEFAULT_NOTICES_PATH) -> dict[str, Any]:
    p = Path(os.path.expanduser(str(path)))
    if not p.is_file():
        return {"schema_version": NOTICES_SCHEMA_VERSION, "updated_utc": _now_utc(), "notices": []}
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Corrupt notices JSON (expected object): {p}")
    sv = data.get("schema_version", 1)
    if isinstance(sv, bool) or not isinstance(sv, int) or sv < 1 or sv > NOTICES_SCHEMA_VERSION:
        raise ValueError(f"Unsupported notices schema_version={sv!r} (max {NOTICES_SCHEMA_VERSION}): {p}")
    items = data.get("notices")
    if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
        raise ValueError(f"Corrupt notices list in {p}")
    return data


def _save_unlocked(path: str | Path, data: dict[str, Any]) -> Path:
    p = Path(os.path.expanduser(str(path))).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    data["schema_version"] = NOTICES_SCHEMA_VERSION
    data["updated_utc"] = _now_utc()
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
    tag: str = "decision",
    source: str = "",
    ref: str = "",
) -> dict[str, Any]:
    """Post a deduplicated, secret-redacted cross-session notice."""
    clean_msg = redact_text(_WS_RE.sub(" ", message.strip()))
    if len(clean_msg) < 6:
        raise ValueError("Notice message too short (<6 chars).")
    tag_l = tag.strip().lower()
    if tag_l not in NOTICE_TAGS:
        raise ValueError(f"Invalid notice tag {tag!r}; expected one of {', '.join(NOTICE_TAGS)}")
    clean_src = redact_text(source.strip())
    clean_ref = redact_text(ref.strip())

    with _notices_lock(path):
        data = load_notices(path)
        items: list[dict[str, Any]] = data["notices"]
        norm = _norm_msg(clean_msg)
        existing = next((x for x in items if _norm_msg(str(x.get("message") or "")) == norm), None)
        now = _now_utc()
        if existing is not None:
            existing["tag"] = tag_l
            if clean_src:
                existing["source"] = clean_src
            if clean_ref:
                existing["ref"] = clean_ref
            existing["updated_utc"] = now
            target = existing
        else:
            target = {
                "id": _notice_id(clean_msg),
                "tag": tag_l,
                "message": clean_msg,
                "source": clean_src,
                "ref": clean_ref,
                "created_utc": now,
                "updated_utc": now,
            }
            items.append(target)
        _save_unlocked(path, data)
        return target


def list_notices(
    path: str | Path = DEFAULT_NOTICES_PATH,
    *,
    limit: int = 10,
    tag: str | None = None,
) -> list[dict[str, Any]]:
    data = load_notices(path)
    items: list[dict[str, Any]] = list(data.get("notices") or [])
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
) -> str:
    items = list_notices(path, limit=limit, tag=tag)
    if not items:
        return ""
    lines = []
    for n in items:
        src = f" ({n['source']})" if n.get("source") else ""
        ref = f" — `{n['ref']}`" if n.get("ref") else ""
        ts = str(n.get("updated_utc") or n.get("created_utc") or "")[:16]
        lines.append(f"- `{n['id']}` **[{str(n.get('tag', 'decision')).upper()}]**{src} {n['message']}{ref} _({ts})_")
    return "\n".join(lines) + "\n"
