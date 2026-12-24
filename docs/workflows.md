# Optional Structured Workflows

Beyond session backup, restore, and conversion, `agent-session-kit` includes four optional commands for long-running or multi-session agent work. You do not need any of them to use `pack`, `restore`, `backup`, `handoff`, or `convert`.

## Fact ledger (`ledger`)

Keep durable facts and rejected approaches in a small JSON file so context resets do not repeat failed experiments.

```bash
# Record verified facts with evidence
askit ledger --file .ai/ledger.json add \
  "Unit suite passes under -W error" \
  --tier TESTED \
  --evidence "python3 -W error -m unittest (exit 0)"

# Record external facts usable in blind reviews
askit ledger --file .ai/ledger.json add \
  "RFC 9110 forbids request bodies on GET semantics" \
  --tier VERIFIED \
  --scope world_grounding \
  --evidence "https://www.rfc-editor.org/rfc/rfc9110"

# Record a rejected approach so later sessions do not retry it
askit ledger --file .ai/ledger.json add \
  "Approach X broke ABI" \
  --refuted \
  --reason "Changed wire field name" \
  --oracle-hash "sha256:abc123"

# Print a 1-line rollover summary or inject into a handoff brief
askit ledger --file .ai/ledger.json index
askit handoff codex latest --turns 12 --ledger .ai/ledger.json --out .ai/handoff/current.md
```

Tiers follow `PROVEN > TESTED > VERIFIED > OBSERVED`, plus `REFUTED` with transitive `depends_on` invalidation. Entries added with `--source synthetic_audience` stay capped at `OBSERVED` and cannot write to `--scope world_grounding`.

## Blind review packs (`handoff --view blind`)

Strip the author's conversation transcript while keeping the external specification/grounding file and the artifact under review:

```bash
askit handoff --view blind \
  --grounding docs/spec.md \
  --artifact docs/draft.md \
  --ledger .ai/ledger.json \
  --strict-blind \
  --out -
```

Keep `--scope world_grounding` entries strictly candidate-independent (domain standards, user constraints, external specs). Candidate-specific oracle results (for example, `"Cycle 7 palette APCA PASS"`) belong in `author_internal`; `ledger add --scope world_grounding` and `handoff --view blind` warn on candidate-specific phrasing by default and fail closed when `--strict-blind` is set.

## Iteration loop tracking (`cycle`)

Track whether an automated fix loop is making progress, oscillating, regressing a passing test, or mutating its spec:

```bash
askit cycle --file .ai/cycle.json record \
  --artifact docs/draft.md \
  --contract docs/spec.md \
  --defects d1,d2 \
  --oracle-exit 0

askit cycle --file .ai/cycle.json ack --actor alice --reason "Approved spec update"
askit cycle --file .ai/cycle.json status
```

Once a cycle enters `EXCEPTION`, further `record` calls fail until a human acknowledges it with `ack`.

## Scoped cross-session notices (`notice`)

Share short, expiring notes across parallel local sessions with namespace isolation (`local/<project>` or `team/<project>`):

```bash
askit notice post "Released companion tool v1.6.3" \
  --tag release \
  --namespace local/my-project \
  --source companion-tool

askit notice post "Hold production deploy until migration tests pass" \
  --tag policy \
  --authority human \
  --namespace local/my-project

askit notice list --namespace local/my-project --limit 5
askit handoff codex latest --turns 12 --notices --out .ai/handoff/current.md
```

Agent-posted notices cannot use `policy` or `decision` tags and always require a finite TTL. Team namespaces (`team/*`) require SSH signature verification via `ASKIT_ALLOWED_SIGNERS`.

## Session cadence (`metrics`)

Inspect recent human-turn volume and transcript sizes across local sessions:

```bash
askit metrics --hours 24
```
