"""Level 1 portability: machine-to-machine session bundle pack and verified restore."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import posixpath
import re
import stat
import tarfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from .adapters import (
    QWEN_FAMILY_AGENTS,
    SUPPORTED_AGENTS,
    SourceRoots,
    discover_session_files,
    escape_project_dir,
    parse_session,
)
from .redact import redact_text

MANIFEST_NAME = "manifest.json"
SCHEMA_VERSION = 1
PARSER_FORMAT_VERSIONS: dict[str, int] = {
    "antigravity": 1,
    "codex": 1,
    "claude": 1,
    "qwen": 1,
    "gigacode": 1,
}
TEXT_EXTENSIONS = {".jsonl", ".json", ".md", ".txt", ".toml", ".yaml", ".yml"}
# Official session sidecar suffixes audited from @qwen-code/qwen-code@0.31.0 & gigacode-cli@26.11.141
QWEN_SIDECAR_SUFFIXES = (
    ".runtime.json",
    ".cwd.json",
    ".title.json",
    ".branch.json",
    ".worktree.json",
    ".recency.json",
    ".prompt-time.json",
    ".attribution.json",
    ".telemetry.json",
    ".artifacts.json",
    ".goal.json",
    ".pr.json",
    ".bookmarks.json",
)
MAX_SIDECAR_BYTES = 16 * 1024 * 1024


def _read_regular_file_nofollow(path: str, *, max_bytes: int | None = None, require_single_link: bool = False) -> tuple[bytes, int]:
    """Read a regular file without following symlinks (O_NOFOLLOW + fstat)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise BundleError(f"Refusing to read unsafe or missing file {path!r}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise BundleError(f"Refusing to pack non-regular file: {path!r}")
        if require_single_link and st.st_nlink != 1:
            raise BundleError(f"Refusing to pack hardlinked sidecar file (st_nlink={st.st_nlink}): {path!r}")
        if max_bytes is not None and st.st_size > max_bytes:
            raise BundleError(f"Sidecar file exceeds {max_bytes} byte safety cap: {path!r}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(max_bytes + 1 if max_bytes is not None else -1)
        if max_bytes is not None and len(data) > max_bytes:
            raise BundleError(f"Sidecar file exceeds {max_bytes} byte safety cap: {path!r}")
        return data, int(st.st_mtime)
    finally:
        if fd >= 0:
            os.close(fd)


class BundleError(RuntimeError):
    """Raised when packing or restoring a session bundle fails safety or integrity checks."""


@dataclass
class PackResult:
    bundle_path: str
    agent: str
    session_id: str
    files_packed: int
    total_bytes: int
    redacted: bool
    format_version: int = 1
    skipped_sidecars: list[str] = field(default_factory=list)


@dataclass
class RestoreResult:
    agent: str
    session_id: str
    dry_run: bool
    files_restored: list[str] = field(default_factory=list)
    remaps_applied: list[tuple[str, str]] = field(default_factory=list)
    format_version: int = 1


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_session_source(agent: str, session_ref: str, roots: SourceRoots) -> str:
    expanded = os.path.expanduser(session_ref)
    if os.path.exists(expanded):
        if agent == "antigravity" and os.path.isdir(expanded):
            candidate = os.path.join(expanded, ".system_generated", "logs", "transcript.jsonl")
            if os.path.isfile(candidate):
                return candidate
        if os.path.isfile(expanded):
            return expanded
        raise BundleError(f"Path exists but is not a valid {agent} session transcript: {expanded}")

    files = discover_session_files(agent, roots)
    if not files:
        raise BundleError(f"No local {agent} sessions found.")
    if session_ref == "latest":
        return files[0]
    for path in files:
        if session_ref in path:
            return path
    raise BundleError(f"Session {session_ref!r} not found for agent {agent!r}.")


def _collect_files(
    agent: str, transcript_path: str, roots: SourceRoots, include_artifacts: bool
) -> tuple[str, str, list[tuple[str, str]], list[str]]:
    """Return (session_id, default_target_subdir, list[(abs_src, relpath)], skipped_sidecars)."""
    transcript_path = os.path.abspath(transcript_path)
    if agent == "antigravity":
        conv_dir = os.path.dirname(os.path.dirname(os.path.dirname(transcript_path)))
        session_id = os.path.basename(conv_dir)
        default_subdir = posixpath.join(".gemini", "antigravity", "brain", session_id)
        entries: list[tuple[str, str]] = []
        logs_dir = os.path.join(conv_dir, ".system_generated", "logs")
        for fn in sorted(os.listdir(logs_dir)):
            full = os.path.join(logs_dir, fn)
            if os.path.isfile(full) and fn.endswith(".jsonl"):
                rel = posixpath.join(".system_generated", "logs", fn)
                entries.append((full, rel))
        if include_artifacts and os.path.isdir(conv_dir):
            for fn in sorted(os.listdir(conv_dir)):
                full = os.path.join(conv_dir, fn)
                if os.path.isfile(full) and fn.endswith(".md"):
                    entries.append((full, fn))
        return session_id, default_subdir, entries, []

    if agent == "codex":
        session_id = os.path.splitext(os.path.basename(transcript_path))[0]
        rel_from_codex = ""
        codex_root = os.path.abspath(roots.codex_dir)
        try:
            common = os.path.commonpath([codex_root, transcript_path])
        except ValueError:
            common = ""
        if common == codex_root:
            rel_dir = os.path.relpath(os.path.dirname(transcript_path), codex_root)
            rel_from_codex = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        default_subdir = (
            posixpath.join(".codex", "sessions", rel_from_codex)
            if rel_from_codex
            else posixpath.join(".codex", "sessions")
        )
        return session_id, default_subdir, [(transcript_path, os.path.basename(transcript_path))], []

    if agent == "claude":
        session_id = os.path.splitext(os.path.basename(transcript_path))[0]
        project_dir_name = os.path.basename(os.path.dirname(transcript_path))
        default_subdir = posixpath.join(".claude", "projects", project_dir_name)
        return session_id, default_subdir, [(transcript_path, os.path.basename(transcript_path))], []

    if agent in QWEN_FAMILY_AGENTS:
        session_id = os.path.splitext(os.path.basename(transcript_path))[0]
        parent = os.path.dirname(transcript_path)
        if os.path.basename(parent) == "archive" and os.path.basename(os.path.dirname(parent)) == "chats":
            project_dir_name = os.path.basename(os.path.dirname(os.path.dirname(parent)))
            chat_tail = posixpath.join("chats", "archive")
        elif os.path.basename(parent) == "chats":
            project_dir_name = os.path.basename(os.path.dirname(parent))
            chat_tail = "chats"
        else:
            project_dir_name = os.path.basename(parent)
            chat_tail = "chats"
        dot_root = ".qwen" if agent == "qwen" else ".gigacode"
        default_subdir = posixpath.join(dot_root, "projects", project_dir_name, chat_tail)
        files_out = [(transcript_path, os.path.basename(transcript_path))]
        skipped: list[str] = []
        for suffix in QWEN_SIDECAR_SUFFIXES:
            sidecar_name = f"{session_id}{suffix}"
            sidecar = os.path.join(parent, sidecar_name)
            try:
                st = os.lstat(sidecar)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                skipped.append(f"{sidecar_name}:non_regular_or_symlink")
                continue
            if st.st_nlink != 1:
                skipped.append(f"{sidecar_name}:hardlink(nlink={st.st_nlink})")
                continue
            if st.st_size > MAX_SIDECAR_BYTES:
                skipped.append(f"{sidecar_name}:exceeds_size_cap({st.st_size})")
                continue
            files_out.append((sidecar, sidecar_name))
        return session_id, default_subdir, files_out, skipped

    raise BundleError(f"Unsupported agent: {agent!r}")


def pack_session(
    agent: str,
    session_ref: str,
    out_path: str,
    *,
    roots: SourceRoots | None = None,
    source_home: str | None = None,
    source_cwd: str | None = None,
    include_artifacts: bool = True,
    redact: bool = False,
) -> PackResult:
    """Pack a native agent session into a `.tar.gz` bundle with `manifest.json`."""
    if agent not in SUPPORTED_AGENTS:
        raise BundleError(f"Unsupported agent: {agent!r}")
    roots = roots or SourceRoots()
    transcript_path = _resolve_session_source(agent, session_ref, roots)
    ir = parse_session(agent, transcript_path)
    session_id, default_subdir, file_list, skipped_sidecars = _collect_files(
        agent, transcript_path, roots, include_artifacts=include_artifacts
    )
    if not file_list:
        raise BundleError(f"No files found to pack for session {session_id!r}.")

    resolved_home = os.path.abspath(os.path.expanduser(source_home or "~"))
    resolved_cwd = os.path.abspath(os.path.expanduser(source_cwd)) if source_cwd else ir.cwd

    manifest_files: list[dict[str, Any]] = []
    payloads: list[tuple[str, bytes, int]] = []
    total_bytes = 0

    for src_abs, relpath in file_list:
        arcname = posixpath.join("data", relpath)
        is_qwen_sidecar = agent in QWEN_FAMILY_AGENTS and relpath.endswith(".json")
        if is_qwen_sidecar:
            raw, mtime = _read_regular_file_nofollow(
                src_abs,
                max_bytes=MAX_SIDECAR_BYTES,
                require_single_link=True,
            )
        else:
            with open(src_abs, "rb") as fh:
                raw = fh.read()
            mtime = int(os.path.getmtime(src_abs))
        ext = os.path.splitext(src_abs)[1].lower()
        if redact and ext in TEXT_EXTENSIONS:
            raw = redact_text(raw.decode("utf-8", errors="replace")).encode("utf-8")
        digest = _sha256_bytes(raw)
        manifest_files.append(
            {
                "arcname": arcname,
                "relpath": relpath,
                "sha256": digest,
                "size": len(raw),
            }
        )
        payloads.append((arcname, raw, mtime))
        total_bytes += len(raw)

    fmt_ver = PARSER_FORMAT_VERSIONS.get(agent, 1)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "format_version": fmt_ver,
        "tool": "agent-session-kit",
        "agent": agent,
        "session_id": session_id,
        "created_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_home": resolved_home,
        "source_cwd": resolved_cwd,
        "default_target_subdir": default_subdir,
        "redacted": redact,
        "files": manifest_files,
    }
    if skipped_sidecars:
        manifest["skipped_sidecars"] = skipped_sidecars
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=False) + "\n").encode("utf-8")

    out_abs = os.path.abspath(os.path.expanduser(out_path))
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)
    now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp())

    with tarfile.open(out_abs, "w:gz") as tf:
        m_info = tarfile.TarInfo(name=MANIFEST_NAME)
        m_info.size = len(manifest_bytes)
        m_info.mtime = now_ts
        m_info.mode = 0o600
        tf.addfile(m_info, io.BytesIO(manifest_bytes))

        for arcname, raw, mtime in payloads:
            info = tarfile.TarInfo(name=arcname)
            info.size = len(raw)
            info.mtime = mtime
            info.mode = 0o600
            tf.addfile(info, io.BytesIO(raw))

    os.chmod(out_abs, 0o600)
    return PackResult(
        bundle_path=out_abs,
        agent=agent,
        session_id=session_id,
        files_packed=len(payloads),
        total_bytes=total_bytes,
        redacted=redact,
        format_version=fmt_ver,
        skipped_sidecars=skipped_sidecars,
    )


def _validate_safe_relpath(raw_path: str, label: str) -> str:
    if not raw_path or raw_path.startswith("/") or "\\" in raw_path:
        raise BundleError(f"Unsafe {label} path in bundle: {raw_path!r}")
    parts = PurePosixPath(raw_path).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise BundleError(f"Path traversal rejected in {label}: {raw_path!r}")
    return posixpath.join(*parts)


def _validate_tar_members(members: list[tarfile.TarInfo]) -> dict[str, tarfile.TarInfo]:
    """Reject symlinks, hardlinks, devices, absolute paths, and traversal before any read."""
    by_name: dict[str, tarfile.TarInfo] = {}
    for m in members:
        if m.issym() or m.islnk() or m.isdev() or m.isfifo():
            raise BundleError(f"Unsupported non-regular tar member rejected: {m.name!r}")
        if m.isdir():
            _validate_safe_relpath(m.name.rstrip("/"), "directory")
            continue
        if not m.isfile():
            raise BundleError(f"Unsupported tar member type rejected: {m.name!r}")
        norm = _validate_safe_relpath(m.name, "member")
        if norm in by_name:
            raise BundleError(f"Duplicate tar member rejected: {norm!r}")
        by_name[norm] = m
    return by_name


def _apply_remaps(raw: bytes, relpath: str, remaps: list[tuple[str, str]]) -> bytes:
    if not remaps:
        return raw
    ext = os.path.splitext(relpath)[1].lower()
    if ext not in TEXT_EXTENSIONS:
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    for src, dst in remaps:
        if src and dst and src != dst:
            # Path-boundary-aware replacement so `/a/proj` does not corrupt `/a/project2`
            pattern = re.compile(re.escape(src) + r"(?=$|[^A-Za-z0-9_.-])")
            text = pattern.sub(lambda _m, rep=dst: rep, text)
    return text.encode("utf-8")


def restore_bundle(
    bundle_path: str,
    *,
    target_dir: str | None = None,
    target_home: str | None = None,
    target_cwd: str | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> RestoreResult:
    """Verify and restore a `.tar.gz` session bundle with path-traversal and sha256 guards."""
    bundle_abs = os.path.abspath(os.path.expanduser(bundle_path))
    if not os.path.isfile(bundle_abs):
        raise BundleError(f"Bundle file not found: {bundle_abs}")

    with tarfile.open(bundle_abs, "r:gz") as tf:
        members = _validate_tar_members(tf.getmembers())
        if MANIFEST_NAME not in members:
            raise BundleError(f"Bundle missing required {MANIFEST_NAME}.")
        manifest_fh = tf.extractfile(members[MANIFEST_NAME])
        if manifest_fh is None:
            raise BundleError(f"Unable to read {MANIFEST_NAME} from bundle.")
        try:
            manifest = json.loads(manifest_fh.read().decode("utf-8"))
        except Exception as exc:
            raise BundleError(f"Invalid {MANIFEST_NAME}: {exc}") from exc

        if manifest.get("schema_version") != SCHEMA_VERSION:
            raise BundleError(
                f"Unsupported manifest schema_version: {manifest.get('schema_version')!r}"
            )
        agent = str(manifest.get("agent") or "")
        if agent not in SUPPORTED_AGENTS:
            raise BundleError(f"Unsupported agent in manifest: {agent!r}")
        max_fmt = PARSER_FORMAT_VERSIONS.get(agent, 1)
        fmt_ver = manifest.get("format_version", 1)
        if not isinstance(fmt_ver, int) or isinstance(fmt_ver, bool) or fmt_ver < 1 or fmt_ver > max_fmt:
            raise BundleError(
                f"Unsupported {agent} parser format_version={fmt_ver!r} (max supported: {max_fmt})"
            )
        session_id = str(manifest.get("session_id") or "")
        files_spec = manifest.get("files")
        if not isinstance(files_spec, list) or not files_spec:
            raise BundleError("Manifest contains no files.")

        # Verify every manifest file exists, matches sha256, and no unlisted files lurk in bundle.
        expected_arcnames = {MANIFEST_NAME}
        verified_entries: list[tuple[str, bytes, int]] = []
        for item in files_spec:
            if not isinstance(item, dict):
                raise BundleError("Malformed file entry in manifest.")
            arcname = _validate_safe_relpath(str(item.get("arcname") or ""), "manifest arcname")
            relpath = _validate_safe_relpath(str(item.get("relpath") or ""), "manifest relpath")
            expected_sha = str(item.get("sha256") or "")
            if arcname not in members:
                raise BundleError(f"Manifest entry missing from archive: {arcname}")
            expected_arcnames.add(arcname)
            fh = tf.extractfile(members[arcname])
            if fh is None:
                raise BundleError(f"Unable to extract member: {arcname}")
            raw = fh.read()
            actual_sha = _sha256_bytes(raw)
            if actual_sha != expected_sha:
                raise BundleError(
                    f"SHA-256 mismatch for {arcname}: expected {expected_sha}, got {actual_sha}"
                )
            verified_entries.append((relpath, raw, int(members[arcname].mtime)))

        unexpected = sorted(set(members.keys()) - expected_arcnames)
        if unexpected:
            raise BundleError(f"Archive contains unlisted members not in manifest: {unexpected}")

    source_home = str(manifest.get("source_home") or "")
    source_cwd = str(manifest.get("source_cwd") or "")
    resolved_target_home = os.path.abspath(os.path.expanduser(target_home or "~"))
    resolved_target_cwd = (
        os.path.abspath(os.path.expanduser(target_cwd)) if target_cwd else ""
    )

    # Order remaps longest-first so workspace path replaces cleanly before $HOME prefix.
    remaps: list[tuple[str, str]] = []
    if source_cwd and resolved_target_cwd and source_cwd != resolved_target_cwd:
        remaps.append((source_cwd, resolved_target_cwd))
    if source_home and resolved_target_home and source_home != resolved_target_home:
        remaps.append((source_home, resolved_target_home))
    remaps.sort(key=lambda pair: len(pair[0]), reverse=True)

    if target_dir:
        dest_root = os.path.abspath(os.path.expanduser(target_dir))
    else:
        default_subdir = _validate_safe_relpath(
            str(manifest.get("default_target_subdir") or ""), "default_target_subdir"
        )
        if agent == "claude" and resolved_target_cwd:
            default_subdir = posixpath.join(
                ".claude", "projects", escape_project_dir(resolved_target_cwd)
            )
        elif agent in QWEN_FAMILY_AGENTS and resolved_target_cwd:
            dot_root = ".qwen" if agent == "qwen" else ".gigacode"
            chat_tail = (
                posixpath.join("chats", "archive")
                if default_subdir.endswith("/archive")
                else "chats"
            )
            default_subdir = posixpath.join(
                dot_root, "projects", escape_project_dir(resolved_target_cwd), chat_tail
            )
        dest_root = os.path.abspath(os.path.join(resolved_target_home, *default_subdir.split("/")))

    planned: list[tuple[str, bytes, int]] = []
    collisions: list[str] = []
    for relpath, raw, mtime in verified_entries:
        dest_path = os.path.abspath(os.path.join(dest_root, *relpath.split("/")))
        if os.path.commonpath([dest_root, dest_path]) != dest_root:
            raise BundleError(f"Resolved destination escapes target root: {dest_path}")
        if os.path.exists(dest_path) and not force:
            collisions.append(dest_path)
        remapped = _apply_remaps(raw, relpath, remaps)
        planned.append((dest_path, remapped, mtime))

    if collisions:
        joined = ", ".join(collisions)
        raise BundleError(
            f"Refusing to overwrite existing file(s) without --force: {joined}"
        )

    restored_paths: list[str] = []
    for dest_path, data, mtime in planned:
        restored_paths.append(dest_path)
        if dry_run:
            continue
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        with open(dest_path, "wb") as out_fh:
            out_fh.write(data)
        os.chmod(dest_path, 0o600)
        if mtime > 0:
            try:
                os.utime(dest_path, (mtime, mtime))
            except OSError:
                pass

    return RestoreResult(
        agent=agent,
        session_id=session_id,
        dry_run=dry_run,
        files_restored=restored_paths,
        remaps_applied=remaps,
        format_version=fmt_ver,
    )
