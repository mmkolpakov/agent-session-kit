"""Regex-based secret redaction and Git pre-commit secret gate."""

from __future__ import annotations

import os
import re
import stat

SECRET_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        "jwt",
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{12,}\.eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\b"
        ),
        "[REDACTED_JWT]",
    ),
    (
        "url_credentials",
        re.compile(r"(https?://)([^:\s/@]+):(?!\[REDACTED\])([^@\s/]+)@"),
        r"\1\2:[REDACTED]@",
    ),
    (
        "sk_key",
        re.compile(r"\b(sk-[A-Za-z0-9_-]{16,})\b"),
        "[REDACTED_SK]",
    ),
    (
        "github_token",
        re.compile(r"\b(gh[opsu]_[A-Za-z0-9_]{16,})\b"),
        "[REDACTED_GH]",
    ),
    (
        "google_api_key",
        re.compile(r"\b(AIza[0-9A-Za-z_-]{20,})\b"),
        "[REDACTED_GAPI]",
    ),
    (
        "aws_access_key",
        re.compile(r"\b(AKIA[0-9A-Z]{16})\b"),
        "[REDACTED_AWS_KEY]",
    ),
    (
        "slack_token",
        re.compile(r"\b(xox[baprs]-[A-Za-z0-9-]{10,})\b"),
        "[REDACTED_SLACK]",
    ),
    (
        "provider_prefixed_key",
        re.compile(r"\b((?:jet|qx)_[A-Za-z0-9_-]{12,})\b"),
        "[REDACTED_PROVIDER_KEY]",
    ),
    (
        "bearer_token",
        re.compile(r"(?i)(Bearer\s+)(?!\[REDACTED)([A-Za-z0-9._~+/=-]{20,})"),
        r"\1[REDACTED_TOKEN]",
    ),
    (
        "env_secret_assignment",
        re.compile(
            r"(?i)\b([A-Z][A-Z0-9_]{1,40}_(?:API_KEY|ACCESS_KEY|SECRET_KEY|AUTH_TOKEN|ACCESS_TOKEN|API_TOKEN|TOKEN|PASSWORD|SECRET)\s*[=:]\s*[\"']?)(?!\[REDACTED|<|\$\{?)([A-Za-z0-9._~+/=-]{12,})"
        ),
        r"\1[REDACTED]",
    ),
]


def redact_text(text: str) -> str:
    """Replace matched secret patterns with fixed placeholders."""
    out = text
    for _name, pattern, replacement in SECRET_RULES:
        out = pattern.sub(replacement, out)
    return out


def find_secrets(text: str) -> list[str]:
    """Return names of secret rules that match in `text` (never returns secret values)."""
    hits: list[str] = []
    for name, pattern, _replacement in SECRET_RULES:
        if pattern.search(text):
            hits.append(name)
    return hits


PRE_COMMIT_HOOK_SCRIPT = """#!/usr/bin/env python3
\"\"\"Git pre-commit secret gate installed by agent-session-kit.\"\"\"

import re
import subprocess
import sys

PATTERNS = [
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("jwt", re.compile(r"\\beyJ[A-Za-z0-9_-]{12,}\\.eyJ[A-Za-z0-9_-]{12,}\\.[A-Za-z0-9_-]{12,}\\b")),
    ("url_credentials", re.compile(r"https?://[^:\\s/@]+:(?!\\[REDACTED\\])[^@\\s/]+@")),
    ("sk_key", re.compile(r"\\bsk-[A-Za-z0-9_-]{16,}\\b")),
    ("github_token", re.compile(r"\\bgh[opsu]_[A-Za-z0-9_]{16,}\\b")),
    ("google_api_key", re.compile(r"\\bAIza[0-9A-Za-z_-]{20,}\\b")),
    ("aws_access_key", re.compile(r"\\bAKIA[0-9A-Z]{16}\\b")),
    ("slack_token", re.compile(r"\\bxox[baprs]-[A-Za-z0-9-]{10,}\\b")),
    ("provider_prefixed_key", re.compile(r"\\b(?:jet|qx)_[A-Za-z0-9_-]{12,}\\b")),
    ("bearer_token", re.compile(r"(?i)Bearer\\s+(?!\\[REDACTED)[A-Za-z0-9._~+/=-]{20,}")),
    ("env_secret_assignment", re.compile(r"(?i)\\b[A-Z][A-Z0-9_]{1,40}_(?:API_KEY|ACCESS_KEY|SECRET_KEY|AUTH_TOKEN|ACCESS_TOKEN|API_TOKEN|TOKEN|PASSWORD|SECRET)\\s*[=:]\\s*[\\\"']?(?!\\[REDACTED|<|\\$\\{?)[A-Za-z0-9._~+/=-]{12,}")),
]

diff = subprocess.run(
    ["git", "diff", "--cached", "--unified=0"],
    capture_output=True,
    text=True,
    errors="replace",
    check=False,
).stdout

added_lines = [
    line[1:]
    for line in diff.splitlines()
    if line.startswith("+") and not line.startswith("+++")
]
blob = "\\n".join(added_lines)

hits = [name for name, pat in PATTERNS if pat.search(blob)]
if hits:
    sys.stderr.write(
        "agent-session-kit pre-commit hook blocked commit: detected potential secrets ("
        + ", ".join(hits)
        + ").\\n"
    )
    sys.exit(1)
sys.exit(0)
"""


def _resolve_git_hooks_dir(repo_dir: str) -> str:
    """Resolve the git hooks directory for standard repos, git worktrees, and submodules."""
    dot_git = os.path.join(repo_dir, ".git")
    if os.path.isfile(dot_git):
        with open(dot_git, encoding="utf-8") as fh:
            first = fh.readline().strip()
        if first.startswith("gitdir:"):
            gdir = first.split(":", 1)[1].strip()
            if not os.path.isabs(gdir):
                gdir = os.path.normpath(os.path.join(repo_dir, gdir))
            commondir_file = os.path.join(gdir, "commondir")
            if os.path.isfile(commondir_file):
                with open(commondir_file, encoding="utf-8") as cfh:
                    cdir = cfh.readline().strip()
                if cdir:
                    if not os.path.isabs(cdir):
                        cdir = os.path.normpath(os.path.join(gdir, cdir))
                    return os.path.join(cdir, "hooks")
            return os.path.join(gdir, "hooks")
    return os.path.join(dot_git, "hooks")


def install_pre_commit_hook(repo_dir: str, overwrite: bool = False) -> str:
    """Install executable `.git/hooks/pre-commit` secret scanner into `repo_dir`."""
    hooks_dir = _resolve_git_hooks_dir(repo_dir)
    os.makedirs(hooks_dir, exist_ok=True)
    hook_path = os.path.join(hooks_dir, "pre-commit")
    if not overwrite and os.path.exists(hook_path):
        return hook_path
    with open(hook_path, "w", encoding="utf-8") as fh:
        fh.write(PRE_COMMIT_HOOK_SCRIPT)
    os.chmod(hook_path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return hook_path
