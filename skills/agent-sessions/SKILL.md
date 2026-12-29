---
name: agent-sessions
description: Pack, restore, incrementally archive, redact, convert across coding harnesses (Antigravity, OpenCode, Codex, Claude Code, Qwen Code, GigaCode), and export author or blind handoffs using agent-session-kit (askit).
---

# Agent Session Portability Workflow (`askit`)

Use this skill when moving a coding session across machines or harnesses, backing up transcripts safely, or exporting a blind review pack.

## Core Workflows

1. **L1 Same-Agent Pack & Restore (cross-machine):**
   ```bash
   askit pack codex latest --out /tmp/session.tar.gz --redact
   askit restore /tmp/session.tar.gz --target-cwd /path/to/repo
   ```
2. **L2 Redacted Git Archive & Search:**
   ```bash
   askit backup
   askit search "migration" --limit 10
   ```
3. **L3 Cross-Harness Conversion (Antigravity ↔ Codex ↔ Claude ↔ Qwen ↔ GigaCode):**
   ```bash
   askit convert claude codex /path/to/session.jsonl --install --target-cwd /path/to/repo
   ```
   Pass `--model-provider <name>` (or set `AGENT_MODEL_PROVIDER`) when targeting Codex with a custom gateway provider.
4. **Blind Review Handoff (strips author turns & excuses; enforces World Grounding Plane):**
   ```bash
   askit handoff --view blind --grounding GROUNDING_PACK.md --artifact path/to/draft.md --strict-blind --out .ai/handoff/blind.md
   ```
5. **Overnight Disk Continuity & Health Check (`tasks` / `inbox` / `digest` / `status` / `sleep-loop` / `doctor`):**
   ```bash
   askit tasks ready
   askit status
   askit sleep-loop --worker-cmd ./worker.sh --budget-usd 5
   askit digest
   askit doctor
   ```
