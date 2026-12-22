# Security Policy

## Threat Model

Coding-agent transcripts often contain API keys, bearer tokens, private repository paths, stack traces, and internal snippets. `agent-session-kit` treats session data as sensitive by default.

## Archive Safety (L2)

- Keep your session backup repository **private**. Never push `backup` archives to a public remote.
- `backup` enforces mode `0700` on the archive root, acquires a non-blocking `flock` lock, sets `GIT_TERMINAL_PROMPT=0`, and installs a `.git/hooks/pre-commit` scanner that rejects common secret patterns before commit.
- Note that local `.git/hooks/pre-commit` hooks can be bypassed with `git commit --no-verify`. If you push to a remote, consider pairing it with a `pre-push` hook or server-side push protection.
- L2 redaction is regex-based and best-effort; treat it as hygiene, not a DLP control. Custom tokens, high-entropy strings without known prefixes, or secrets split across lines can bypass pattern matching.

## Bundle Transfer Safety (L1)

- `pack` preserves raw session files so the target agent can resume them natively. By default, raw bundles are **not** redacted because mutating JSONL payloads can break native resume state.
- Pass `--redact` if you only need scrubbed archives, or encrypt bundles before moving them over cloud storage or chat:
  ```bash
  age -p -o session.tar.gz.age session.tar.gz
  # or
  gpg --symmetric --cipher-algo AES256 session.tar.gz
  ```
- `restore` verifies every member path against path traversal (`..`, absolute paths, symlinks, hardlinks, device files) and validates every file's `sha256` against `manifest.json` before writing anything to disk.
- `restore` refuses to overwrite existing files unless `--force` is passed. Always preview with `--dry-run` first.

## Reporting Issues

Open an issue or contact the maintainer via GitHub (`https://github.com/mmkolpakov/agent-session-kit`). Do not attach raw transcripts or unredacted secrets to bug reports.
