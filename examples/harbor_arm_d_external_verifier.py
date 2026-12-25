"""Reproducible Harbor 0.31+ external post-exit verifier agent (Arm D pattern).

Empirically validated on Terminal-Bench 2.1 (`NovitaAI/tb21-code-debug`):
1. Pass 1 (Solver): runs the exact clean baseline prompt (zero prose checklist tax).
2. Pass 2 (External Verifier): runs AFTER the solver process exits, inside a brand-new
   fresh context at `effort="low"` without access to hidden `/tests`. Verifies post-exit
   service/port survival and real runtime execution, emitting:
     - `EXTERNAL_VERDICT: PASS` -> done (0 repair turns)
     - `EXTERNAL_VERDICT: ENV_MISSING: ...` -> skip repair (missing base-image dependency)
     - `EXTERNAL_VERDICT: FAIL: ...` -> triggers at most 1 bounded repair turn
3. Pass 3 (Optional, hard cap = 1): bounded repair turn receiving only the concrete
   post-exit failure evidence (plus detached daemon guidance if a listener died on exit).

Usage with Harbor (Podman or Docker):
    PYTHONPATH=/path/to/examples uvx --from harbor harbor run \\
      -e podman -d NovitaAI/tb21-code-debug -n 3 \\
      -a harbor_arm_d_external_verifier:CodexExternalVerifier \\
      -m openai/<model> --base-url <gateway_url> --api-format openai_responses
"""

from __future__ import annotations

import json
import shlex

from harbor.agents.installed.codex import Codex
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext


class CodexExternalVerifier(Codex):
    """Clean Codex solver + independent post-exit fresh-context verifier + max 1 repair turn."""

    @staticmethod
    def name() -> str:
        return "codex-ext-verifier"

    async def _read_codex_log(self, environment: BaseEnvironment) -> str:
        out_p = (self.environment_logs_dir / self._OUTPUT_FILENAME).as_posix()
        res = await self.exec_as_agent(
            environment, command=f"cat {shlex.quote(out_p)} 2>/dev/null || true"
        )
        return res.stdout or ""

    @staticmethod
    def _extract_last_agent_message(jsonl_text: str) -> str:
        last = ""
        for ln in jsonl_text.splitlines():
            if "agent_message" not in ln:
                continue
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            item = obj.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                last = str(item["text"])
        return last

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        # 1) Pass 1: clean baseline solver prompt (zero prose checklist overhead)
        await super().run(instruction, environment, context)
        pass1_log = await self._read_codex_log(environment)

        # 2) Pass 2: fresh-context post-exit verifier at low effort (read-only, never touches /tests)
        verifier_prompt = (
            "You are an INDEPENDENT EXTERNAL VERIFIER running in a FRESH CONTEXT AFTER the solver process exited.\n"
            "Rules:\n"
            "- NEVER modify or delete project files or restart services. Read-only verification only.\n"
            "- NEVER inspect /tests or test harness directories.\n"
            "- Inspect the workspace and verify EVERY deliverable required by the instruction using REAL runtime execution.\n"
            "- Locate the actual project venv/uv/conda interpreter before assuming a dependency is missing; "
            "NEVER accept static syntax checks as a substitute for runtime verification.\n"
            "- If the task requires a background server/daemon on a port, verify right now (e.g. `ss -ltn`, `curl`, RPC) "
            "that it is STILL LISTENING and responding AFTER the solver exited.\n"
            "- If a required runtime library/binary is genuinely absent from the base container (e.g. ModuleNotFoundError "
            "with no venv providing it), report ENV_MISSING rather than FAIL so repair tokens are not wasted.\n"
            "- End your response with EXACTLY one final line:\n"
            "  EXTERNAL_VERDICT: PASS\n"
            "  or\n"
            "  EXTERNAL_VERDICT: ENV_MISSING: <missing dependency/runtime in <=300 chars>\n"
            "  or\n"
            "  EXTERNAL_VERDICT: FAIL: <concrete reproducible defect + failing command/error in <=400 chars>\n\n"
            "=== TASK INSTRUCTION ===\n"
            f"{instruction}\n"
        )
        saved_effort = getattr(self.options, "reasoning_effort", None)
        try:
            self.options.reasoning_effort = "low"
            await super().run(verifier_prompt, environment, context)
        finally:
            self.options.reasoning_effort = saved_effort
        verifier_log = await self._read_codex_log(environment)
        verdict_msg = self._extract_last_agent_message(verifier_log)

        verdict = "PASS"
        detail = ""
        for ln in reversed(verdict_msg.splitlines()):
            s = ln.strip()
            if s.startswith("EXTERNAL_VERDICT:"):
                rest = s[len("EXTERNAL_VERDICT:"):].strip()
                upper = rest.upper()
                if upper.startswith("ENV_MISSING"):
                    verdict = "ENV_MISSING"
                    detail = rest
                elif upper.startswith("FAIL"):
                    verdict = "FAIL"
                    detail = rest
                else:
                    verdict = "PASS"
                break

        # 3) Pass 3: at most 1 bounded repair turn — skipped on PASS and ENV_MISSING
        repair_log = ""
        repair_triggered = False
        if verdict == "FAIL":
            repair_triggered = True
            repair_prompt = (
                "An independent external verifier ran AFTER your previous session exited and found a concrete failure:\n\n"
                f"{detail or verdict_msg[-1200:]}\n\n"
                "Fix ONLY this verified defect and re-verify cleanly:\n"
                "- If a required background server/daemon died on exit (Connection refused), launch it properly "
                "detached (`setsid nohup <cmd> </dev/null >/tmp/service.log 2>&1 &`) and verify it responds.\n"
                "- Keep changes minimal and verify the exact failing requirement before exiting.\n\n"
                "Original task instruction:\n"
                f"{instruction}\n"
            )
            await super().run(repair_prompt, environment, context)
            repair_log = await self._read_codex_log(environment)

        # Preserve full multi-thread JSONL for honest total token accounting
        combined = (
            "\n".join(part.rstrip("\n") for part in (pass1_log, verifier_log, repair_log) if part.strip())
            + "\n"
        )
        out_p = (self.environment_logs_dir / self._OUTPUT_FILENAME).as_posix()
        await self._upload_config_text(
            environment, content=combined, remote_path=out_p, filename=self._OUTPUT_FILENAME
        )

        receipt = {
            "schema": "external_verifier/v1",
            "verdict": verdict,
            "repair_triggered": repair_triggered,
            "detail": detail[:500],
        }
        rec_p = (self.environment_logs_dir / "external_verifier_audit.json").as_posix()
        await self._upload_config_text(
            environment,
            content=json.dumps(receipt, indent=2),
            remote_path=rec_p,
            filename="external_verifier_audit.json",
        )
