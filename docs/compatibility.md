# Compatibility Matrix and Alternatives

Last verified: **2026-12-24**.

## Portability levels

- **L1 (`pack` / `restore`)** — lossless same-agent moves. Copies raw native files plus `manifest.json` (`schema_version`, per-agent `format_version`, SHA-256 per file) and applies boundary-aware `$HOME` and workspace path remapping. For Qwen Code and GigaCode, packs all 13 official sibling sidecars (`.cwd.json`, `.title.json`, `.runtime.json`, `.telemetry.json`, etc.) with `O_NOFOLLOW`, single-link, and 16 MiB caps, recording any skipped sidecars in the manifest.
- **L2 (`backup` / `handoff`)** — cross-agent redacted Markdown digests in a private local Git repository (`0700`, pre-commit secret hook). Readable by any tool, including DeepSeek Harness via `askit handoff ... --out - | dsh headless -`.
- **L3 (`convert`, lossy)** — converts text user/assistant turns via canonical IR into target CLI JSONL, printing an explicit loss report. Supports `--target-cwd` and atomic `--install`.

## Support matrix

| Source / Target | Antigravity | Codex CLI (`0.178+`) | Claude Code (`2.1+`) | Qwen Code (`0.31+`) | GigaCode (`26.11+`) | DeepSeek Harness (`dsh`) |
|---|---|---|---|---|---|---|
| **Antigravity** | L1 (live) | L3 (live `codex exec resume`) | L3 (live `claude -p --resume`) | L3 (live `qwen --resume`) | L3 (CLI loader verified) | L2 pipe (`dsh headless -`) |
| **Codex CLI** | L2 handoff | L1 (unit) | L3 (live `claude -p --resume`) | L3 (live `qwen --resume`) | L3 (CLI loader verified) | L2 pipe |
| **Claude Code** | L2 handoff | L3 (live `codex exec resume`) | L1 (unit) | L3 (live `qwen --resume`) | L3 (CLI loader verified) | L2 pipe |
| **Qwen Code** | L2 handoff | L3 (unit) | L3 (unit) | L1 (live sidecars) | L3 (CLI loader verified) | L2 pipe |
| **GigaCode** | L2 handoff | L3 (unit) | L3 (unit) | L3 (live `qwen --resume`) | L1 (CLI loader verified) | L2 pipe |
| **DeepSeek Harness** | external | external | external | external | external | native `dsh --session-id` |

Notes on verification scope:
- **Qwen Code `0.31.0`:** verified end-to-end with `askit convert --target-cwd --install` followed by live `qwen --resume <id> -p ...` from a moved directory (model recalled conversation history and appended records cleanly) and live L1 pack/restore of all sidecars.
- **GigaCode `26.11.141`:** verified against live `gigacode sessions list` and native `SessionService.loadSession()` (`loaded: true`, `gaps: []`). Live online LLM completion requires Sber/GitVerse OAuth.
- **DeepSeek Harness (`dsh`):** uses a compressed versioned store (`.v4.jsonl.zstd`). Rather than reverse-engineering its binary format, pipe L2 Markdown briefs to `dsh headless -`, use `@deepseek-ai/dsh-session-log-export` for exports, or use [`sjh9714/dsh-movein`](https://github.com/sjh9714/dsh-movein) for migrating skills and configs.

## Measured L3 conversion fidelity

Measured continuously by `test_l3_measured_conversion_fidelity_all_16_pairs` in `tests/test_kit.py` on realistic 2-turn transcripts containing tool calls, tool results, and provider-specific reasoning/thinking blocks across all 16 directed `(source -> target)` pairs:

| Source | Targets tested (`-> codex / claude / qwen / gigacode`) | Text turns retained (round-trip re-parsed) | Explicitly reported dropped items per fixture |
|---|---|---|---|
| **Antigravity** | `codex`, `claude`, `qwen`, `gigacode` (4/4) | `2/2` (100%) | `antigravity_event:TOOL_CALL: 1`, `antigravity_event:TOOL_RESULT: 1` |
| **Codex CLI** | `claude`, `qwen`, `gigacode` (3/3) | `2/2` (100%) | `encrypted_reasoning: 1`, `tool_call: 1`, `tool_result: 1` |
| **Claude Code** | `codex`, `qwen`, `gigacode` (3/3) | `2/2` (100%) | `thinking_signature: 1`, `tool_call: 1`, `tool_result: 1` |
| **Qwen Code** | `codex`, `claude`, `gigacode` (3/3) | `2/2` (100%) | `thought_block: 1`, `tool_call: 1`, `tool_result: 1` |
| **GigaCode** | `codex`, `claude`, `qwen` (3/3) | `2/2` (100%) | `thought_block: 1`, `tool_call: 1`, `tool_result: 1` |

What L3 preserves: user/assistant text turns, role ordering, timestamps, workspace `cwd` (with `--target-cwd` override), model metadata where supported, and valid target UUID/parentUuid chains. What L3 intentionally drops and counts in `dropped_items`: signed thinking blocks, encrypted reasoning blobs, and agent-specific tool calls/results.

## Alternatives

- For broad pairwise conversion across 18+ coding CLIs, check [`xhluca/session-migrate`](https://github.com/xhluca/session-migrate) (MIT).
- `agent-session-kit` focuses on staying dependency-free, keeping verified L1 bundles with integrity checks, and maintaining a private redacted Git archive.
