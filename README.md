# agent-session-kit

Zero-dependency Python 3.10+ toolkit to pack, restore, archive, hand off, and convert local coding-agent sessions across Antigravity, Codex, Claude Code, Qwen Code CLI, and GigaCode CLI.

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
        Convert["convert<br/>Antigravity / Codex / Claude / Qwen / GigaCode → Codex / Claude / Qwen / GigaCode"]
        Loss["Explicit Loss Report<br/>what cannot be carried over"]
        Convert --> Loss
    end
```

Agent transcripts are not losslessly portable across tools. Provider-signed thinking blocks, encrypted reasoning payloads, and agent-specific tool-call schemas do not translate 1:1 across tools. `agent-session-kit` splits portability into three explicit levels:

| Level | Commands | Scope | Fidelity | Limitations |
|---|---|---|---|---|
| **L1 — Machine-to-Machine** | `pack`, `restore` | Same agent across machines (`Antigravity`, `Codex`, `Claude Code`, `Qwen Code`, `GigaCode`) | Raw native files + `manifest.json` (`sha256` per file) + boundary-aware `$HOME` / workspace path remap (including escaped project dirs & all official Qwen/GigaCode sidecars with symlink/hardlink guards) | Raw bundles are not redacted by default; encrypt before transferring over untrusted storage |
| **L2 — Cross-Agent Archive, Handoff & Fact Ledger** | `backup`, `list`, `search`, `handoff`, `ledger` | Any agent to any agent via redacted Markdown digests + lossless Verified/Refuted JSON ledger | Readable turns + tiered facts (`PROVEN > TESTED > VERIFIED > OBSERVED`), negative memory (`REFUTED`), transitive `depends_on` invalidation, and lazy 1-line rollover index | Prose turns are clipped to keep the Git archive compact; put durable ground truth in `ledger` |
| **L3 — Format Convert (`experimental`, lossy)** | `convert` | `Antigravity / Codex / Claude Code / Qwen Code / GigaCode -> Codex / Claude Code / Qwen Code / GigaCode` JSONL via canonical IR (supports `--target-cwd` & atomic `--install`) | Text user/assistant turns preserved (`Codex 0.178+` live-verified with `codex exec resume`; `Claude Code 2.1+` live-verified with `claude -p --resume`; `Qwen Code 0.31+` live-verified with `qwen --resume -p`; `GigaCode 26.11+` live-verified with `gigacode sessions list` + native `SessionService.loadSession()`); prints explicit loss report + resume hint | Lossy by nature: drops tool calls/results, provider `thinking_signature`, `thought` blocks, non-active rewind branches, and encrypted reasoning blocks |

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

# List, search, and export a compact handoff brief for another agent (including DeepSeek Harness via stdin)
agent-session-kit list --limit 15
agent-session-kit search "migration"
agent-session-kit handoff antigravity latest --turns 12 --out .ai/handoff/current.md
agent-session-kit handoff antigravity latest --turns 12 --ledger .ai/ledger.json --out - | dsh headless -

# Export a Blind Review Pack (strips author transcript; requires World Grounding Pack or world_grounding ledger facts)
agent-session-kit handoff --view blind --grounding docs/world-pack.md --artifact docs/draft.md --ledger .ai/ledger.json --out -

# Record grounded facts (author_internal or world_grounding) and negative memory (REFUTED) across context resets
agent-session-kit ledger --file .ai/ledger.json add "Unit suite passes 21/21 under -W error" --tier TESTED --evidence "python3 -W error -m unittest (exit 0)"
agent-session-kit ledger --file .ai/ledger.json add "RFC 9110 forbids request bodies on GET semantics" --tier VERIFIED --scope world_grounding --evidence "https://www.rfc-editor.org/rfc/rfc9110"
agent-session-kit ledger --file .ai/ledger.json add "Slide 4 math mismatch spotted by blind persona" --tier OBSERVED --source synthetic_audience
agent-session-kit ledger --file .ai/ledger.json add "Approach X broke ABI" --refuted --reason "Changed MetaSerializer.serialName" --oracle-hash "sha256:abc123"
agent-session-kit ledger --file .ai/ledger.json index
agent-session-kit ledger --file .ai/ledger.json index --scope world_grounding

# Track autonomous loop convergence, contract integrity, and sticky EXCEPTIONs (Management-by-Exception)
agent-session-kit cycle --file .ai/cycle.json record --artifact docs/draft.md --contract docs/spec.md --defects d1,d2 --oracle-exit 0
agent-session-kit cycle --file .ai/cycle.json ack --actor maksim --reason "Approved contract delta"
agent-session-kit cycle --file .ai/cycle.json status

# Broadcast scoped, TTL-bounded cross-session notices (anti-contagion; optional SSH signing via ASKIT_ALLOWED_SIGNERS)
agent-session-kit notice post "Released bifrost-agent-kit v1.6.0 with runtime fallback_models" --tag release --namespace local/ai-kits --source bifrost-agent-kit
agent-session-kit notice post "Freeze VM migration until dedicated mini-PC" --tag policy --authority human --namespace local/home-infra
agent-session-kit notice list --namespace local/home-infra --include-external --limit 5
agent-session-kit handoff antigravity latest --turns 12 --notices --out .ai/handoff/current.md

# Measure human-turn cadence / micromanagement KPIs across local sessions
agent-session-kit metrics --hours 24
```

> **Blind to Author ≠ Blind to World:** `--view blind` strips author rationale and transcript turns while requiring external world grounding (`--grounding` or `ACTIVE` `--scope world_grounding` facts). Entries with `--source synthetic_audience` are hard-capped at `OBSERVED`, blocked from writing to `--scope world_grounding`, and tagged `[SYNTHETIC · NOT EVIDENCE]` until promoted with evidence by `--source oracle` or `--source human`.

### L3: Experimental JSONL conversion (`Antigravity / Codex / Claude / Qwen / GigaCode -> Codex / Claude / Qwen / GigaCode`)

```bash
# Convert to a standalone file
agent-session-kit convert antigravity codex \
  ~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl \
  --max-turns 20 --model-provider bifrost \
  --out /tmp/converted-codex.jsonl

# Or install directly into the target CLI's canonical project chat directory for a target repo
agent-session-kit convert codex qwen ~/.codex/sessions/.../rollout.jsonl \
  --target-cwd /path/to/repo --install
```

The command prints a loss report listing dropped non-portable items (`tool_call`, `tool_result`, `thinking_signature`, `encrypted_reasoning`) and the exact placement and resume hint (or installs directly via `--install` with atomic `0600` writes and symlink/overwrite guards). For harnesses with strict versioned/compressed session stores such as DeepSeek Harness (`dsh`), rely on L2 Markdown `handoff` piped to stdin (`dsh headless -`) rather than synthetic JSONL rewriting.

### Diagnostics

```bash
agent-session-kit doctor
```

## Storage Paths

Default roots (all overridable via environment variables):

- `ASKIT_ANTIGRAVITY_DIR` — `~/.gemini/antigravity/brain`
- `ASKIT_CODEX_DIR` — `~/.codex/sessions`
- `ASKIT_CLAUDE_DIR` — `~/.claude/projects`
- `ASKIT_QWEN_DIR` — `~/.qwen/projects`
- `ASKIT_GIGACODE_DIR` — `~/.gigacode/projects`
- `AI_SESSIONS_BACKUP_DIR` — `~/.local/share/ai-sessions-backup`

## Security Notes

- Always keep your L2 backup remote **private**.
- L2 redaction is regex-based and best-effort; treat it as hygiene, not a DLP control. See [SECURITY.md](SECURITY.md) for the threat model, bundle encryption examples, and restore safety checks.

## Companion Repository

For multi-provider local AI gateway routing (Bifrost) and cross-agent provider policy sync, see [bifrost-agent-kit](https://github.com/mmkolpakov/bifrost-agent-kit). `agent-session-kit` has no dependency on Bifrost.

## Verified Portability Matrix

Status legend: **`built-in`** = handled by `askit` directly (`L1`/`L2`/`L3`) · **`external`** = delegated to the harness's own CLI/plugin or upstream tool.

| Source ↓ / Target → | Antigravity | Codex CLI (`0.178+`) | Claude Code (`2.1+`) | Qwen Code CLI (`0.31+`) | GigaCode CLI (`26.11+`) | DeepSeek Harness (`dsh`) |
|---|---|---|---|---|---|---|
| **Antigravity** | `built-in` **L1** *(live-verified)* | `built-in` **L3** *(live-verified `rc=0`, exp.)* | `built-in` **L3** *(live-verified `rc=0`, exp.)* | `built-in` **L3** *(live-verified, exp.)* | `built-in` **L3** *(CLI-loader verified, exp.)* | `built-in` **L2** `handoff` → `dsh headless -` *(live-verified)* |
| **Codex CLI** | `built-in` **L2** `handoff` | `built-in` **L1** *(unit-tested)* | `built-in` **L3** *(live-verified `rc=0`, exp.)* | `built-in` **L3** *(live-verified `--resume`, exp.)* | `built-in` **L3** *(CLI-loader verified, exp.)* | `built-in` **L2** `handoff` → `dsh headless -` |
| **Claude Code** | `built-in` **L2** `handoff` | `built-in` **L3** *(live-verified `rc=0`, exp.)* | `built-in` **L1** *(unit-tested)* | `built-in` **L3** *(live-verified, exp.)* | `built-in` **L3** *(CLI-loader verified, exp.)* | `built-in` **L2** `handoff` → `dsh headless -` |
| **Qwen Code CLI** | `built-in` **L2** `handoff` | `built-in` **L3** *(unit-tested, exp.)* | `built-in` **L3** *(unit-tested, exp.)* | `built-in` **L1** *(live-verified sidecars)* | `built-in` **L3** *(CLI-loader verified, exp.)* | `built-in` **L2** `handoff` → `dsh headless -` |
| **GigaCode CLI** | `built-in` **L2** `handoff` | `built-in` **L3** *(unit-tested, exp.)* | `built-in` **L3** *(unit-tested, exp.)* | `built-in` **L3** *(live-verified, exp.)* | `built-in` **L1** *(CLI-loader verified)* | `built-in` **L2** `handoff` → `dsh headless -` |
| **DeepSeek Harness** | `external` (`dsh-session-log-export`) | `external` | `external` | `external` | `external` | `external` (native `dsh --session-id`) |

## Upstream Alternatives and Kill-Switch

`agent-session-kit` intentionally stays small (L1 verified bundles, L2 redacted private-Git archive/handoff, and minimal L3 text-turn conversion). Do not rebuild broad ecosystem tooling here:

- **Broad multi-harness conversion (18+ harnesses):** evaluate [`xhluca/session-migrate`](https://github.com/xhluca/session-migrate) (MIT). Kill-switch: retire `askit convert` if upstream covers Antigravity and live-verified Codex resume.
- **Native DeepSeek Harness (`dsh`) sessions:** never hand-craft `.v4.jsonl.zstd` files externally. Use L2 Markdown piping (`askit handoff ... --out - | dsh headless -`) today, built-in `@deepseek-ai/dsh-session-log-export` for exports, or—if native stored `dsh` sessions are ever required—write a thin Cordis plugin using `dsh`'s official `ctx.sessionPersistence` seam (modeled on first-party `@deepseek-ai/dsh-deepseek-chat-import`). For migrating skills/configs into `dsh`, see [`sjh9714/dsh-movein`](https://github.com/sjh9714/dsh-movein) (MIT).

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
