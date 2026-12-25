# Contributing & Anti-Harness-Creep Guardrail

`agent-session-kit` (`askit`) is the **Context & Session Portability Plane** in a 3-repo unidirectional DAG:

- **`agent-session-kit`** (this repo): portable session pack/restore, incremental redacted Markdown archive, cross-agent L3 conversion, and author/blind handoffs (`pack`, `restore`, `backup`, `list`, `search`, `handoff`, `convert`, `doctor`). Evidence/audit/ledger/pin/notice/signing commands were removed in `v2.0.0` and belong exclusively in `agent-evidence-kit` (`aek`).
- **`agent-evidence-kit`** (leaf): standalone offline evidence, claim ledger, stateless native hooks, and SARIF/in-toto CI verification (`schemas/v1/`).
- **`bifrost-agent-kit`**: model access and multi-family quorum deliberation (`compare_models`) emitting `receipt/v1` JSONL files.

## Non-Negotiable Boundaries

Pull requests introducing any of the following are **rejected by default**:

1. **No sibling repo imports:** never import `bifrost*` or call LLM providers directly. Cross-repo interoperability uses versioned `.agent/receipts/*.jsonl` data files only.
2. **No agent execution loop or scheduler:** convergence tracking (`cycle` is deprecated), retries, and task orchestration belong to the host harness.
3. **Zero routine human delegation:** operational verification and pinning must stay autonomous behind machine oracles.
