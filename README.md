# agent-session-kit

Claude Code, Codex, Qwen Code, GigaCode, and Antigravity each store session history in their own format, so a conversation started in one tool is stuck there. `agent-session-kit` packs sessions into verified archives for another machine, keeps a redacted local Git backup, and hands off or converts transcripts between tools. Plain Python 3.10+, zero third-party dependencies.

```mermaid
flowchart LR
    Src["Local session files"] -->|pack| Tar[("Verified .tar.gz")]
    Tar -->|restore| Same["Same agent, new machine"]
    Src -->|backup| Git[("Private Git archive")]
    Git -->|handoff| Any["Any other agent"]
    Src -.->|"convert (lossy)"| Other["Target CLI format"]
```

Supported tools: Antigravity, Codex CLI, Claude Code, Qwen Code CLI, and GigaCode CLI (plus stdin handoff to DeepSeek Harness `dsh`). See [docs/compatibility.md](docs/compatibility.md) for the full matrix and verification dates.

## Install

Requires Python 3.10+ and `git` (for `backup`).

```bash
git clone https://github.com/mmkolpakov/agent-session-kit.git
cd agent-session-kit
./install.sh                # installs ~/.local/bin/agent-session-kit and alias `askit`
./install.sh --with-systemd # optional: installs a 12h user systemd backup timer
```

Or install as a standard Python package:

```bash
pip install --user .
```

## Quickstart

### 1. Move a native session to another machine (`pack` / `restore`)

```bash
# Machine A: pack the latest session (raw files + manifest.json with per-file sha256)
askit pack codex latest --out ~/codex-session.tar.gz

# Optional: encrypt raw bundles before uploading anywhere
age -p -o ~/codex-session.tar.gz.age ~/codex-session.tar.gz

# Machine B: verify hashes, preview remapped paths, then restore
askit restore ~/codex-session.tar.gz --target-home "$HOME" --target-cwd "$HOME/src/my-repo" --dry-run
askit restore ~/codex-session.tar.gz --target-home "$HOME" --target-cwd "$HOME/src/my-repo"
```

### 2. Archive and hand off across agents (`backup` / `handoff`)

```bash
# Incremental redacted Markdown archive in ~/.local/share/ai-sessions-backup (mode 0700 + pre-commit hook)
askit backup

askit list --limit 10
askit search "migration"
askit handoff antigravity latest --turns 12 --out .ai/handoff/current.md
```

Keep any remote attached to your archive repository **private**. Regex redaction is best-effort hygiene, not a DLP guarantee; see [SECURITY.md](SECURITY.md).

### 3. Convert transcripts between CLIs (`convert`, lossy)

```bash
askit convert codex qwen ~/.codex/sessions/2026/12/23/rollout-demo.jsonl \
  --target-cwd "$HOME/src/my-repo" \
  --install
```

Sample output:

```text
[EXPERIMENTAL] Converted codex -> qwen: 12 turns written to ~/.qwen/projects/-home-alice-src-my-repo/chats/<uuid>.jsonl
  Session ID: 494191e8-204e-4423-aa04-57285abe47d5
  Resume: Run (from /home/alice/src/my-repo): qwen --resume 494191e8-204e-4423-aa04-57285abe47d5
  Dropped non-portable items:
    - tool_call: 4
    - encrypted_reasoning: 2
```

Convert is lossy by nature: provider-signed thinking blocks, encrypted reasoning, and agent-specific tool calls cannot translate 1:1 across tools. Use `pack`/`restore` for lossless same-agent moves and `handoff` when switching tools cleanly.

## Commands

| Command | Purpose |
|---|---|
| `pack` / `restore` | Lossless same-agent `.tar.gz` bundle with SHA-256 verification and path remapping |
| `backup` / `list` / `search` | Redacted Markdown archive in a private local Git repository |
| `handoff` | Compact cross-agent Markdown summary (also supports `--out -` piping to other CLIs) |
| `convert` | Best-effort JSONL conversion across Codex, Claude Code, Qwen Code, and GigaCode |
| `doctor` | Checks local session directories, archive permissions, and pre-commit secret hook |
| `prompt-hook` / `install-hooks` | Optional 1-line `UserPromptSubmit` hook for Claude Code / Codex CLI ([docs/workflows.md](docs/workflows.md)) |
| `ledger` / `cycle` / `audit` / `notice` / `metrics` | Optional structured-memory, audit-freshness, and multi-session helpers ([docs/workflows.md](docs/workflows.md)) |

Run `askit --help` or `askit <command> --help` for flags.

## Storage paths

All default paths can be overridden with environment variables:

- `ASKIT_ANTIGRAVITY_DIR` (`~/.gemini/antigravity/brain`)
- `ASKIT_CODEX_DIR` (`~/.codex/sessions`)
- `ASKIT_CLAUDE_DIR` (`~/.claude/projects`)
- `ASKIT_QWEN_DIR` (`~/.qwen/projects`)
- `ASKIT_GIGACODE_DIR` (`~/.gigacode/projects`)
- `ASKIT_ARCHIVE_DIR` (`~/.local/share/ai-sessions-backup`; legacy alias `AI_SESSIONS_BACKUP_DIR` still supported)
- Optional interop paths (gateway-agnostic): `AGENT_ROLES_PATH` (`~/.config/agent/roles.json`), `AGENT_MODEL_PROVIDER` (default `model_provider` when converting to Codex), and `AGENT_RECEIPTS_DIR` / `AGENT_STATE_HOME` (`~/.local/state/agent/receipts`) for verifying external `receipt/v1` council files.

## Skills, examples, and companion repos

- [skills/agent-sessions/SKILL.md](skills/agent-sessions/SKILL.md) — portable `agentskills.io` skill for `pack`/`restore`, `handoff`, and `convert`
- [examples/blind-handoff-workflow.md](examples/blind-handoff-workflow.md) — cross-agent blind handoff & L3 conversion workflow recipe
- [examples/harbor_arm_d_external_verifier.py](examples/harbor_arm_d_external_verifier.py) — reproducible Harbor 0.31+ external post-exit fresh-context verifier (`effort=low`, `PASS | ENV_MISSING | FAIL`, max 1 repair turn)
- [docs/compatibility.md](docs/compatibility.md) — full support matrix, sidecar handling, and alternatives
- [docs/workflows.md](docs/workflows.md) — optional `ledger`, blind review packs, `cycle`, `notice`, and `metrics`
- [SECURITY.md](SECURITY.md) — threat model, redaction limits, and bundle encryption
- [CHANGELOG.md](CHANGELOG.md) and [CONTRIBUTING.md](CONTRIBUTING.md)
- Companion projects: [agent-evidence-kit](https://github.com/mmkolpakov/agent-evidence-kit) (offline evidence leaf) and [bifrost-agent-kit](https://github.com/mmkolpakov/bifrost-agent-kit) (replaceable model gateway & council MCP). `agent-session-kit` has zero hard dependency on either.

## Tests

```bash
python3 -W error -m unittest discover -s tests -v
```

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
