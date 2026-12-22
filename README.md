# agent-session-kit

Zero-dependency Python 3.10+ toolkit to pack, restore, archive, hand off, and convert local coding-agent sessions across Antigravity, Codex, and Claude Code.

## Portability Levels

```mermaid
flowchart TD
    subgraph P1["L1 · Machine-to-Machine"]
        direction LR
        Pack["pack<br/>on Machine A"]
        Archive["Verified Archive<br/>.tar.gz + manifest.json<br/>sha256 · format_version"]
        Restore["restore + path remap<br/>on Machine B"]
        Pack --> Archive --> Restore
    end

    subgraph P2["L2 · Cross-Agent Archive & Handoff"]
        direction LR
        Backup["backup"]
        PrivateGit["Redacted Markdown<br/>Private Git · 0700 · pre-commit secret hook"]
        Handoff["handoff brief<br/>readable by any agent"]
        Backup --> PrivateGit --> Handoff
    end

    subgraph P3["L3 · Experimental Convert"]
        direction LR
        Convert["convert<br/>Codex JSONL ↔ Claude JSONL"]
        Loss["Explicit Loss Report<br/>what cannot be carried over"]
        Convert --> Loss
    end
```

Agent transcripts are not losslessly portable across tools. Provider-signed thinking blocks, encrypted reasoning payloads, and agent-specific tool-call schemas do not translate 1:1 across tools. `agent-session-kit` splits portability into three explicit levels:

| Level | Commands | Scope | Fidelity | Limitations |
|---|---|---|---|---|
| **L1 — Machine-to-Machine** | `pack`, `restore` | Same agent across machines (`Antigravity -> Antigravity`, `Codex -> Codex`, `Claude Code -> Claude Code`) | Raw native files + `manifest.json` (`sha256` per file) + optional `$HOME` / workspace path remap | Raw bundles are not redacted by default; encrypt before transferring over untrusted storage |
| **L2 — Cross-Agent Archive & Handoff** | `backup`, `list`, `search`, `handoff` | Any agent to any agent via redacted Markdown digests in a private Git archive | Readable turns, metadata, and Antigravity Markdown artifacts; `0700` dir, `flock`, `pre-commit` secret hook | Not a native resume format; long turns are clipped to keep the Git archive compact |
| **L3 — Format Convert (`experimental`)** | `convert` | `Codex JSONL <-> Claude Code JSONL` via canonical IR | Text user/assistant turns preserved; prints an explicit loss report | Drops tool calls/results, provider `thinking_signature`, and encrypted reasoning blocks |

## Requirements

- Python 3.10+ (standard library only, no third-party dependencies)
- `git` (for L2 `backup`)

## Install

```bash
git clone https://github.com/mmkolpakov/agent-session-kit.git
cd agent-session-kit
./install.sh                # installs ~/.local/bin/agent-session-kit and alias `askit`
./install.sh --with-systemd # also copies user systemd service + 12h backup timer templates
```

Or install as a standard Python package:

```bash
pip install --user .
```

## Quickstart

### L1: Move a native session to another machine

```bash
# Machine A: pack the latest Codex session into a verified bundle
agent-session-kit pack codex latest --out ~/codex-session.tar.gz

# Optional: encrypt before transferring
age -p -o ~/codex-session.tar.gz.age ~/codex-session.tar.gz

# Machine B: verify sha256 hashes and preview paths first
agent-session-kit restore ~/codex-session.tar.gz \
  --target-home "$HOME" \
  --target-cwd "$HOME/src/my-project" \
  --dry-run

# Machine B: apply restore (refuses to overwrite existing files unless --force is set)
agent-session-kit restore ~/codex-session.tar.gz \
  --target-home "$HOME" \
  --target-cwd "$HOME/src/my-project"
```

### L2: Redacted Git archive and cross-agent handoff

```bash
# Create or update ~/.local/share/ai-sessions-backup (mode 0700 + pre-commit secret hook)
agent-session-kit backup

# Point to a PRIVATE remote if you want off-machine snapshots
git -C ~/.local/share/ai-sessions-backup remote add origin git@github.com:<user>/<private-backup-repo>.git
agent-session-kit backup --push

# List, search, and export a compact handoff brief for another agent
agent-session-kit list --limit 15
agent-session-kit search "migration"
agent-session-kit handoff antigravity latest --turns 12 --out .ai/handoff/current.md
```

### L3: Experimental JSONL conversion (`Codex <-> Claude Code`)

```bash
agent-session-kit convert codex claude \
  ~/.codex/sessions/2026/12/22/rollout-example.jsonl \
  --out /tmp/converted-claude.jsonl
```

The command always prints a loss report listing dropped non-portable items (`tool_call`, `tool_result`, `thinking_signature`, `encrypted_reasoning`).

### Diagnostics

```bash
agent-session-kit doctor
```

## Storage Paths

Default roots (all overridable via environment variables):

- `ASKIT_ANTIGRAVITY_DIR` — `~/.gemini/antigravity/brain`
- `ASKIT_CODEX_DIR` — `~/.codex/sessions`
- `ASKIT_CLAUDE_DIR` — `~/.claude/projects`
- `AI_SESSIONS_BACKUP_DIR` — `~/.local/share/ai-sessions-backup`

## Security Notes

- Always keep your L2 backup remote **private**.
- L2 redaction is regex-based and best-effort; treat it as hygiene, not a DLP control. See [SECURITY.md](SECURITY.md) for the threat model, bundle encryption examples, and restore safety checks.

## Companion Repository

For multi-provider local AI gateway routing (Bifrost) and cross-agent provider policy sync, see [bifrost-agent-kit](https://github.com/mmkolpakov/bifrost-agent-kit). `agent-session-kit` has no dependency on Bifrost.

## v1.0 Stability and Extension Seams

- **Frozen in v1.0:**
  - **L1 bundle manifest (`manifest.json`):** `schema_version` (`1`), per-agent parser `format_version`, per-file `sha256`, and path-traversal/overwrite guards. Bundles created with a newer `format_version` fail closed on older clients instead of restoring broken transcripts silently.
  - **L2 redacted Git archive & Markdown `handoff`:** durable cross-harness format (readable without Codex, Claude Code, or Antigravity).
  - **Harness extension seam (`agent_session_kit/adapters.py`):** add new harnesses via an explicit root env var (`ASKIT_<HARNESS>_DIR`) plus `discover` and `parse` functions targeting the canonical IR.
- **Outside v1.0 compatibility guarantees:**
  - **L3 `convert` stays `experimental`:** pairwise native JSONL conversion cannot preserve provider-signed thinking blocks, encrypted reasoning, or harness-specific tool schemas; rely on L2 Markdown `handoff` when switching harnesses.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
When redistributing or building derivative works, retain the copyright and attribution lines from `NOTICE`.
