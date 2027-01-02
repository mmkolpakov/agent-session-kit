# Changelog

All notable changes to `agent-session-kit` are documented in this file.

## [2.3.1] - 2027-01-02

### Fixed
- **Exclusive queue runner lock (`agent_session_kit/overnight.py`):** `run_sleep_loop` now acquires an exclusive `flock` (`.<tasks>.runner.lock`) across the entire unattended run so two concurrent `sleep-loop` processes cannot race on the same task queue.
- **Strict receipt binding (`agent_session_kit/overnight.py`):** `_receipt_is_pass` now rejects unbound `PASS` receipts that omit `task_id` or `oracle_cmd`, requiring exact matches against the expected task and oracle command.

## [2.3.0] - 2026-12-29

### Added
- **Read-only OpenCode / OpenChamber session adapter (`adapters.py`, `archive.py`, `cli.py`):** discovers and parses OpenCode SQLite sessions (`~/.local/share/opencode/opencode.db`, overridable via `ASKIT_OPENCODE_DB`; supports v2 `session_v2`/`session_message`/`session_part` and v1 `session`/`message`/`part` schemas via `mode=ro` URI) for `askit backup`, `list`, `search`, `handoff`, and `doctor`.
- **Cleaner `askit list` defaults (`--include-empty`):** skips empty/subagent stubs titled `(no user text)` before applying `--limit` so real user conversations are not buried under subagent transcripts (pass `--include-empty` to include them).

### Fixed
- **Zero CSS false positives on `sk-` secret redaction & pre-commit hook (`redact.py`):** tightened `sk_key` to match real API key formats (`sk-proj-`/`sk-ant-`/`sk-svcacct-`/`sk-or-v1-`/`sk-live-`/`sk-test-`/`sk-admin-` or 20+ alphanumeric chars) so hyphenated CSS identifiers like `sk-detail-header-row` no longer break `askit backup` git commits.
- **Managed pre-commit hook auto-upgrade (`redact.py`):** `install_pre_commit_hook(..., overwrite=False)` now upgrades older `agent-session-kit` managed hooks (including legacy bash hooks) in place while never overwriting custom user-authored hooks.

## [2.2.4] - 2026-12-29

### Fixed
- **`askit doctor` on fresh machines:** fixed an early return when the backup archive repository was not yet initialized so `systemd` timer and client hook checks always run.

### Added
- **Zero-false-positive client hook executable check & `--strict` flag:** `askit doctor` now verifies explicit absolute/`~`/`$HOME` executable paths inside `~/.claude/settings.json` and `~/.cursor/hooks.json` (skipping relative paths, bare PATH names, and shell pipelines/wrappers) and supports `askit doctor --strict` (exits `1` on invalid JSON or broken/removed hooks).

## [2.2.3] - 2026-12-29

- **Removed legacy `askit prompt-hook` compatibility shim (`agent_session_kit/cli.py`):** keeps `agent-session-kit` free of stale hook shims (remove obsolete `askit prompt-hook` lines from client settings directly or delegate hooks to `aek hook` / native client setup).
- **JSON-parsed `check_client_hooks` (`askit doctor`):** parses `~/.claude/settings.json` and `~/.cursor/hooks.json` as structured JSON (inspecting active `command` entries and reporting malformed JSON instead of raw substring matching).

## [2.2.2] - 2026-12-28

- **PEP 621 packaging fix (`pyproject.toml`):** removed invalid `url` key from `project.authors` so `uv tool install` / `pip install` builds cleanly with modern `setuptools`.

## [2.2.1] - 2026-12-28

- **Fail-open `askit prompt-hook` compatibility shim (`agent_session_kit/cli.py`):** added a deprecated fail-open no-op `prompt-hook` subcommand (always exits `0`) so legacy `~/.claude/settings.json` or Cursor hooks referencing `askit prompt-hook` can never hard-block prompts with `exit 2`.
- **Client hook diagnostics (`askit doctor`, `check_client_hooks`):** `askit doctor` now inspects `~/.claude/settings.json` and `~/.cursor/hooks.json` and warns when deprecated `askit prompt-hook` entries are still present.

## [2.2.0] - 2026-12-27

- **Live 1-screen status & velocity board (`askit status`, `build_live_status`):** inspects `.ai/tasks.json`, `.ai/inbox.jsonl`, and `.ai/heartbeat.json` in `<50ms` (zero LLM calls) to show live runner PID state (`RUNNING` / `STALE_CRASHED` / `IDLE`), active task, queue counts, wave velocity (`waves/hr`, avg wave duration), budget usage, transient retries, and open decisions.
- **Network-resilient auto-resume in `askit sleep-loop`:** writes `.ai/heartbeat.json` atomically across wave lifecycle transitions and automatically backs off & retries transient network/VPN/5xx/429 worker failures (`--retry-backoff-s`, `--max-transient-retries`, `.ai/STOP`-interruptible) without burning task `attempts` or creating false escalation tickets.

## [2.1.1] - 2026-12-26

- **Locale-independent `askit inbox resolve --action` (`agent_session_kit/overnight.py`, `cli.py`):** added explicit `--action {auto,retry,skip,none}` (`action` persisted on resolved tickets) so custom/non-English `--choice` text deterministically unblocks (`retry`), skips (`skip`), or leaves untouched (`none`) tasks in `tasks.json` without relying on English string-prefix matching.

## [2.1.0] - 2026-12-26

- **Sleep-safe overnight continuity primitives (`agent_session_kit/overnight.py`, `askit tasks|inbox|digest|sleep-loop`):**
  - Added dependency-aware JSON task ledger (`askit tasks init|add|ready|complete|fail`) with Default-FAIL completion (requires passing JSON receipt when `oracle_cmd` is set) and automatic escalation at `max_attempts`.
  - Added non-blocking async escalation inbox (`askit inbox add|list|resolve`, append-only `inbox.jsonl` with 2–3 concrete options and a safe default) so unattended loops advance to the next `ready` task instead of blocking on a human.
  - Added 1-screen morning summary (`askit digest`) and vendor-agnostic fresh-context outer loop (`askit sleep-loop`) with hard 100% budget pause and `.ai/STOP` support, with zero gateway or sibling-repo coupling.

## [2.0.0] - 2026-12-26

- **Breaking — strict single-responsibility trim (~66% code reduction):** removed duplicated evidence/verification modules and commodity wrappers so `agent-session-kit` focuses exclusively on cross-agent session portability (`pack`, `restore`, `backup`, `list`, `search`, `handoff`, `convert`, `doctor` across Antigravity, Codex CLI, Claude Code, Qwen Code CLI, and GigaCode CLI):
  - Removed `audit.py`, `ledger.py`, `notice.py`, and `signing.py` (now owned exclusively by [agent-evidence-kit](https://github.com/mmkolpakov/agent-evidence-kit) `v0.5.0+`).
  - Removed `hooks.py` (`prompt-hook` / `install-hooks`, superseded by `aek hook` and `caliber-labs/ai-setup`), `metrics.py` (superseded by `wesm/agentsview`), `cycle.py`, and `examples/harbor_arm_d_external_verifier.py`.
- **Preserved interop without duplication (`archive.py`):** `askit handoff --ledger <path> --notices <path> --view author|blind [--strict-blind]` now renders external `aek` `.ai/ledger.json` and `notices.json` files read-only with structural blind plane isolation, with zero shared code or imports.

## [1.15.0] - 2026-12-25

- **Portable `PREFIX` / `ASKIT_BIN_DIR` relocation (`install.sh`, `hooks.py`):** supports `./install.sh --prefix <dir>` (and `PREFIX` / `ASKIT_PREFIX` / `ASKIT_BIN_DIR` / `AGENT_BIN_DIR`) for locked-down or non-executable `$HOME` workstations; `_default_askit_bin()` resolves from `ASKIT_BIN_DIR` / `AGENT_BIN_DIR` / `PREFIX` / `PATH` before falling back to `~/.local/bin/askit`.
- **Optional `ASKIT_NO_GIT_HOOK=1` (`archive.py`, `cli.py`):** allows skipping executable `.git/hooks/pre-commit` installation inside restricted archive directories where user-space scripts cannot execute.

## [1.14.1] - 2026-12-25

- **`ENV_MISSING` decision in `askit cycle record` (`cycle.py`, `cli.py`):** distinguishes missing runtime dependencies (`--env-missing` or conservative auto-detection on `ModuleNotFoundError: No module named`, `command not found`, `AgentSetupTimeoutError`) from solver regressions so post-exit verification loops skip pointless repair turns without tripping sticky `EXCEPTION` halts.
- **Reproducible Harbor post-exit verifier example (`examples/harbor_arm_d_external_verifier.py`):** standalone gateway-agnostic `CodexExternalVerifier` implementing clean solver + fresh-context post-exit verifier (`effort=low`, `PASS | ENV_MISSING | FAIL`) + hard cap of 1 bounded repair turn.

## [1.14.0] - 2026-12-25

- **100% gateway-agnostic XDG neutrality:** removed all hardcoded `bifrost` defaults from `agent_session_kit/` (`convert.py` reads optional `--model-provider` / `$AGENT_MODEL_PROVIDER`; `hooks.py` reads `$AGENT_ROLES_PATH` / `~/.config/agent/roles.json`; `audit.py` reads `.agent/receipts/*.jsonl`, `$AGENT_RECEIPTS_DIR`, `$AGENT_STATE_HOME/receipts`, and `AEK_RECEIPTS_PATHS`). Enforced by a CI test verifying zero `bifrost` references across `agent_session_kit/*.py`.
- **Self-contained session-portability skill & workflow guide:** added `skills/agent-sessions/SKILL.md` (`agentskills.io`) and `examples/blind-handoff-workflow.md` while keeping all bidirectional L1/L2/L3 session conversion features intact.

## [1.13.0] - 2026-12-25

- **3-repo unidirectional DAG alignment with `agent-evidence-kit` (`aek`) and `receipt/v1`:**
  - Upgraded `_verify_council_receipt` in `audit.py` to discover and verify self-describing `receipt/v1` records under `.agent/receipts/*.jsonl` (accepting both `mcp-stdio` and `mcp-http` transports) before falling back to legacy `~/.cache/bifrost/quorum-receipts.jsonl`.
  - Added `askit audit prune-legacy [--dry-run] [--reason ...]` to archive all pre-v1.11 `LEGACY` receipts into append-only `tombstones` in one pass.
  - Added `CONTRIBUTING.md` documenting the Context Plane boundary and anti-harness-creep rules, plus CI AST import-boundary test guaranteeing zero imports of `bifrost*`.

## [1.12.0] - 2026-12-25

- **Fail-closed read-path receipt validation & hook gate (`askit audit check`, `askit prompt-hook`):**
  - `_check_single_receipt` now recomputes `receipt_id` over canonical fields on read (detecting manual verdict flips or corrupted JSON as `INVALID` / `UNVERIFIED`) and enforces v1.11+ invariants on `PASS` receipts (`oracle.executed == True` with non-empty digest, non-empty Tier-3 `coverage`, valid `audit_class`, no `executed=False` + `exit_code=0`).
  - Pre-v1.11 receipts remain preserved on disk for history, but resolve to `LEGACY` (`verdict=UNVERIFIED`) rather than silently passing as `FRESH PASS`.
  - Replaced the `FRESH + PASS` skip in `format_hook_audit_hint` with a strict allowlist requiring `oracle_verified=True` and zero invariant/integrity issues; `audit check --strict` enforces the same invariant.
- **Explicit `STALE-CACHE` snapshot freshness gating (`audit.py` + `ledger.py`):**
  - Added `--snapshot-ts <ISO-8601-UTC|unknown>` (strict priority over filesystem `mtime`, which `cp`/`git checkout`/`rsync` can reset) and `--max-input-age-hours <H>` to `askit audit record` and `askit audit check`; exceeded or unknown snapshot age fails closed to `STALE-CACHE` (`verdict=UNVERIFIED`) and surfaces in `format_audit_report` / `prompt-hook`.
  - Added `--source stale_cache` to `askit ledger add`, capping entries strictly at `OBSERVED` (cannot populate `world_grounding`, cannot emit `REFUTED`, cannot mutate `oracle`/`human` entries) and rendering explicit `[STALE-CACHE]` badges in CLI output and rollover indices.

## [1.11.0] - 2026-12-25

- **Fail-closed anti-gaming receipts (`askit audit record|remove`):**
  - Removed unexecuted `--oracle-cmd`/`--oracle-digest` (`declared`) proof from `oracle_verified=True` — only an actually executed `--run-oracle` (`exit_code == 0`) yields `PASS`; declared-only receipts downgrade cleanly to `UNVERIFIED` (`unexecuted_declared_oracle`).
  - Added typed `--class code|design|ops` (default `code`): rejects doc-only (`*.md`/`*.txt`/`*.rst`) `--inputs` for `code` `PASS` (`md_only_code_inputs`), and marks inline code-eval (`python -c`/`node -e`/`bash -c`) over doc-only inputs as `self_attested` (`self_attested_inline_doc_oracle`).
  - Made `--coverage` mandatory for Tier 3 `PASS` (`missing_tier3_coverage`), recorded append-only `tombstones` on `askit audit remove [--reason ...]`, added `--council-receipt <q_...>` verification against Bifrost's append-only quorum receipts (`quorum_met=true` + `transport=mcp-stdio`), and added fail-closed `--skip-ledger <path>` validation (owner, reason, future `expires_utc`).
- **Non-nagging human authority protection (`askit pin`):** fixed the `authority=""` → `"human"` fallback bug in `ledger.py`, transparently downgrading non-interactive agent `--authority human` claims to `authority="agent"` with `claimed_authority="human"` (zero workflow stall/nagging), while making existing `authority="human"` pins immutable to unattested agent writes/deletes.
- **Data-driven MCP parity & advisory observability:** replaced hardcoded `node_repl` filtering in `hooks.py` with `ASKIT_MCP_PARITY_IGNORE`, added `gigacode` and `ASKIT_ANTIGRAVITY_MCP_CONFIG` discovery, added `systemd` backup-timer and audit/pin hygiene checks to `askit doctor`, and added `>240K` subagent context advisories to `askit metrics`.
- **Adversarial anti-gaming test suite:** added `tests/test_anti_gaming.py` and repo-root import bootstrap so `unittest discover` runs cleanly from any working directory.

## [1.10.1] - 2026-12-24

- **Git/workspace-root resolution for `.ai/ledger.json` and `.ai/audits.json`:** added `find_workspace_root()`, `resolve_default_ledger_path()`, and `is_ephemeral_session_dir()` so `askit pin`, `askit ledger`, `askit brief`, and `askit prompt-hook` resolve from the nearest git/workspace root even when invoked from subdirectories (and read `ASKIT_LEDGER_PATH` dynamically). Emits a non-blocking `stderr` warning if `pin add` / `ledger add` falls back to an ephemeral brain/temp directory outside any git repo.

## [1.10.0] - 2026-12-24

- **Durable mega-session invariants (`askit pin add|list|remove`):** added backwards-compatible `invariants` (`NEVER` / `MUST`, `human` / `oracle` / `agent`, scoped, secret-redacted, atomic file-locked) inside `.ai/ledger.json` and prioritized them at the top of `askit prompt-hook` (recency anchor, data-driven `ASKIT_HOOK_MAX_CHARS` budget defaulting to 640 chars) and `askit ledger index`.
- **Subagent inheritance brief (`askit brief`):** added `build_subagent_brief()` (`--format md|plain|json`, `--scope`, `--max-chars`) so orchestrators across Antigravity, Codex, and Claude inject pinned `NEVER`/`MUST` invariants, `REFUTED` negative memory, and live audit status into every spawned subagent without leaking 400K-token parent history.
- **Oracle-bound audit receipts (`askit audit record`):** added `--run-oracle` (safe `shell=False` execution binding `exit_code` + SHA-256 output digest), `--oracle-cmd` / `--oracle-exit` / `--oracle-digest`, `--coverage` axes, and fail-closed `UNVERIFIED` downgrade whenever `PASS` is requested without verified oracle proof (unless explicitly opted in via `--allow-unverified`). `audit:UNVERIFIED(...)` surfaces in `prompt-hook` / `brief` and exits `1` under `audit check --strict`.

## [1.9.1] - 2026-12-24

- **Cross-client MCP parity report in `askit doctor`:** added `collect_mcp_parity()` in `agent_session_kit/hooks.py` and surfaced configured enabled MCP servers and per-client parity gaps across detected Codex (`~/.codex/config.toml`), Claude Code (`~/.claude.json`), Qwen Code, and Antigravity configs (server names only, zero secrets read).

## [1.9.0] - 2026-12-24

- **Content-addressed multi-file audit freshness tracker (`askit audit record|check|list|remove`):** added `agent_session_kit/audit.py` storing per-scope receipts in `.ai/audits.json` (`0600`, sidecar `.audits.json.lock`, atomic replace) with reproducible `receipt_id` over `(name, tier, verdict, inputs, excludes, files.sha256)`, pruned `os.walk` glob expansion, symlink & path-traversal rejection, empty-input vacuous-freshness guard, and full re-hash verification on `askit audit check [--strict]`.
- **Priority `audit:STALE` / `audit:FAIL` indicator in `askit prompt-hook`:** bounded lock-free `stat()` + hash-confirm check (silent when all receipts are `FRESH`+`PASS`, ranked above informational notices inside the 420-char budget, timestamp-free for prompt-cache stability, and `UNCHECKED` fail-open on file/byte/deadline budgets).

## [1.8.0] - 2026-12-24

- **Opt-in 1-line prompt hook (`askit prompt-hook` & `askit install-hooks`):** fast, fail-safe `UserPromptSubmit` hook (always exits `0`) that front-loads active `.ai/ledger.json` summary, active non-expired notices (keeping `[UNTRUSTED-PEER]` tags), and optional Bifrost role names (`~/.config/bifrost/roles.json` if present). `askit install-hooks` merges idempotently into `~/.claude/settings.json` and `~/.codex/hooks.json` while preserving existing hooks (e.g. `PreToolUse`), with timestamped `.bak` backups, `--check`, `--dry-run`, and `--uninstall`.
- **Measured L3 conversion fidelity table:** added reproducible 16-pair `(source -> target)` turn-retention and dropped-item breakdown to `docs/compatibility.md` backed by round-trip unit tests.
- **CI-built attested releases:** added `.github/workflows/release.yml` to test under `python3 -W error`, build `git archive` tarballs + `SHA256SUMS`, attest build provenance via `actions/attest-build-provenance@v2`, and publish GitHub Releases on `v*` tags.

## [1.7.3] - 2026-12-24

- **Structural blind plane isolation (zero semantic regexes):** removed regex keyword blacklists from `ledger.py` / `archive.py` and replaced `--strict-blind` with structural invariants (`check_world_grounding_structure`): always forbids `world_grounding` entries from depending on `author_internal` entries, and under `--strict-blind` enforces external `--evidence` provenance and rejects local candidate `--oracle-hash` values.
- **Hardened `redact.py`:** bounded `private_key` scanning to prevent quadratic worst-case backtracking on unterminated `BEGIN` headers and generated `PRE_COMMIT_HOOK_SCRIPT` directly from a single `_RAW_SECRET_RULES` table.

## [1.7.2] - 2026-12-24

- **F4 (Blind A/B world-grounding leakage guard):** added `lint_world_grounding_leakage()` to warn on candidate-specific or cycle/verdict phrasing in `--scope world_grounding` ledger entries and `handoff --view blind` packs (ignoring code spans and never linting `--artifact`), plus `--strict-blind` on `ledger add` and `handoff` for fail-closed enforcement.

## [1.7.1] - 2026-12-23

- Added GitHub Actions CI matrix across Python 3.10–3.13 (`python3 -W error -m unittest`).
- Added `ASKIT_ARCHIVE_DIR` environment variable with backward-compatible fallback to `AI_SESSIONS_BACKUP_DIR`.
- Rewrote `README.md` for clarity, moved detailed compatibility tables and optional workflow docs into `docs/`, added `CHANGELOG.md` and `CONTRIBUTING.md`.
- Updated authorship metadata in `NOTICE` and `pyproject.toml` (Maxim Kolpakov and Fedor Kolpakov) and replaced personal placeholders in examples/tests.

## [1.7.0] - 2026-12-23

- Audited against unpacked `@qwen-code/qwen-code@0.31.0` and `gigacode-cli@26.11.141` and verified end-to-end (`qwen --resume`, `gigacode sessions list`, native `SessionService.loadSession()`).
- Added position-stable multi-line UUID fragment aggregation with `parts_truncated` tracking and upstream-matching `selectTranscriptLeaf` / `/rewind` handling.
- Expanded L1 packing to all 13 official Qwen/GigaCode sidecars with `O_NOFOLLOW`, single-link, and 16 MiB guards plus `skipped_sidecars` manifest reporting and boundary-aware path remapping.
- Added `--target-cwd`, `--install`, `--target-home`, and `--force` to `convert` with atomic `0600` writes.

## [1.6.0] - 2026-12-23

- Added Qwen Code CLI (`qwen`) and GigaCode CLI (`gigacode`) support across L1, L2, and L3.
- Hardened all JSONL parsers against `RecursionError` on deeply nested lines and sanitized escaped lone surrogates before writing output files.

## [1.5.2] - 2026-12-23

- Guarded all JSONL parsers against valid non-object JSON lines (`null`, arrays, primitives).
- Fixed `install_pre_commit_hook` for git worktrees where `.git` is a file and added `env_secret_assignment` detection.
- Bounded human notice TTLs against overflow and non-finite floats.

## [1.5.0] - 2026-12-23

- Added scoped anti-contagion rules and SSH signing seam (`ASKIT_ALLOWED_SIGNERS`) for `notice`, sticky `cycle ack`, contract hash pinning, and `metrics`.
- `1.5.1` added safe legacy demotion for pre-1.5.0 notices without an `authority` field.

## [1.4.0] - 2026-12-23

- Added `cycle` loop convergence tracking and `notice` cross-session feed.

## [1.3.0] - 2026-12-23

- Added scoped fact ledger (`author_internal` / `world_grounding`) and `handoff --view blind`.

## [1.2.0] - 2026-12-23

- Added fact `ledger` with tiered verification, `REFUTED` negative memory, and transitive `depends_on` invalidation (`1.2.1` added `synthetic_audience` provenance cap).

## [1.1.0] - 2026-12-22

- Added live-verified `convert` targets for Codex `0.178+` (`1.1.0`/`1.1.1`) and Claude Code `2.1+` (`1.1.2`), plus stdin handoff piping to DeepSeek Harness (`dsh`).

## [1.0.0] - 2026-12-22

- Initial stable release: L1 verified `.tar.gz` bundles with `manifest.json` and `format_version` guard, L2 private redacted Git archive and Markdown handoff, and L3 experimental convert.
