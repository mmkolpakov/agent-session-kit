# Blind Handoff & Cross-Harness Conversion Workflow (`askit`)

Concrete end-to-end example showing how `agent-session-kit` moves context safely across harnesses without leaking secrets or author bias.

## 1. Author-to-Author Continuation (Switching Harnesses Mid-Task)
Suppose you started investigating a bug in Claude Code and want to continue in Codex CLI or GigaCode:
```bash
# Refresh redacted Markdown archive
askit backup

# Convert the latest Claude session into a resumable Codex JSONL
# (set AGENT_MODEL_PROVIDER in your shell if your Codex config uses a named gateway provider)
askit convert claude codex ~/.claude/projects/<project>/<id>.jsonl \
  --install \
  --target-cwd "$PWD" \
  --redact
```

## 2. Blind Disprover / QA Handoff (3-Plane Isolation)
When handing an artifact to a fresh reviewer or blind QA pass, strip author chat history while keeping retrieved standards/logs (World Grounding Plane):
```bash
# 1) Prepare external grounding pack (docs, live logs, primary specs — NO author excuses)
# 2) Export blind handoff pack (redacted + SHA-256 anchored)
askit handoff \
  --view blind \
  --grounding .ai/world-grounding.md \
  --artifact path/to/target.diff \
  --ledger .ai/ledger.json \
  --strict-blind \
  --out .ai/handoff/blind-review.md
```

## 3. Cross-Machine Encrypted Pack
```bash
askit pack antigravity latest --out session-bundle.tar.gz --redact
age -p session-bundle.tar.gz > session-bundle.tar.gz.age
```
