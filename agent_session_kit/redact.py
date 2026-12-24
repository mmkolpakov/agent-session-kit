"""Regex-based secret redaction and Git pre-commit secret gate."""

from __future__ import annotations

import os
import re
import stat

# Single source of truth for secret rules: (name, redact_pattern, replacement, optional_hook_pattern).
# `hook_pattern` defaults to `redact_pattern`; private_key uses header-only detection in diffs so
# single-line key additions are caught without multi-line diff context.
_RAW_SECRET_RULES: list[tuple[str, str, str, str | None]] = [
    (
        "private_key",
        r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----(?:(?!-----BEGIN )[\s\S]){0,16384}?-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----",
        "[REDACTED_PRIVATE_KEY]",
        r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----",
    ),
    (
        "jwt",
        r"\beyJ[A-Za-z0-9_-]{12,}\.eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\b",
        "[REDACTED_JWT]",
        None,
    ),
    (
        "url_credentials",
        r"(https?://)([^:\s/@]+):(?!\[REDACTED\])([^@\s/]+)@",
        r"\1\2:[REDACTED]@",
        None,
    ),
    (
        "sk_key",
        r"\b(sk-[A-Za-z0-9_-]{16,})\b",
        "[REDACTED_SK]",
        None,
    ),
    (
        "github_token",
        r"\b(gh[opsu]_[A-Za-z0-9_]{16,})\b",
        "[REDACTED_GH]",
        None,
    ),
    (
        "google_api_key",
        r"\b(AIza[0-9A-Za-z_-]{20,})\b",
        "[REDACTED_GAPI]",
        None,
    ),
    (
        "aws_access_key",
        r"\b(AKIA[0-9A-Z]{16})\b",
        "[REDACTED_AWS_KEY]",
        None,
    ),
    (
        "slack_token",
        r"\b(xox[baprs]-[A-Za-z0-9-]{10,})\b",
        "[REDACTED_SLACK]",
        None,
    ),
    (
        "provider_prefixed_key",
        r"\b((?:jet|qx)_[A-Za-z0-9_-]{12,})\b",
        "[REDACTED_PROVIDER_KEY]",
        None,
    ),
    (
        "bearer_token",
        r"(?i)(Bearer\s+)(?!\[REDACTED)([A-Za-z0-9._~+/=-]{20,})",
        r"\1[REDACTED_TOKEN]",
        None,
    ),
    (
        "env_secret_assignment",
        r"(?i)\b([A-Z][A-Z0-9_]{1,40}_(?:API_KEY|ACCESS_KEY|SECRET_KEY|AUTH_TOKEN|ACCESS_TOKEN|API_TOKEN|TOKEN|PASSWORD|SECRET)\s*[=:]\s*[\"']?)(?!\[REDACTED|<|\$\{?)([A-Za-z0-9._~+/=-]{12,})",
        r"\1[REDACTED]",
        None,
    ),
]

SECRET_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (name, re.compile(pat), repl) for name, pat, repl, _hook_pat in _RAW_SECRET_RULES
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


def render_pre_commit_hook_script() -> str:
    """Generate the standalone Git pre-commit secret hook directly from `_RAW_SECRET_RULES`."""
    pat_lines = [
        f"    ({name!r}, re.compile({(hook_pat or pat)!r})),"
        for name, pat, _repl, hook_pat in _RAW_SECRET_RULES
    ]
    patterns_block = "\n".join(pat_lines)
    return (
        '#!/usr/bin/env python3\n'
        '"""Git pre-commit secret gate installed by agent-session-kit."""\n\n'
        'import re\n'
        'import subprocess\n'
        'import sys\n\n'
        'PATTERNS = [\n'
        f'{patterns_block}\n'
        ']\n\n'
        'diff = subprocess.run(\n'
        '    ["git", "diff", "--cached", "--unified=0"],\n'
        '    capture_output=True,\n'
        '    text=True,\n'
        '    errors="replace",\n'
        '    check=False,\n'
        ').stdout\n\n'
        'added_lines = [\n'
        '    line[1:]\n'
        '    for line in diff.splitlines()\n'
        '    if line.startswith("+") and not line.startswith("+++")\n'
        ']\n'
        'blob = "\\n".join(added_lines)\n\n'
        'hits = [name for name, pat in PATTERNS if pat.search(blob)]\n'
        'if hits:\n'
        '    sys.stderr.write(\n'
        '        "agent-session-kit pre-commit hook blocked commit: detected potential secrets ("\n'
        '        + ", ".join(hits)\n'
        '        + ").\\n"\n'
        '    )\n'
        '    sys.exit(1)\n'
        'sys.exit(0)\n'
    )


PRE_COMMIT_HOOK_SCRIPT = render_pre_commit_hook_script()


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
