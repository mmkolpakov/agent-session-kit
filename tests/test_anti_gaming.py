"""Adversarial anti-gaming tests replaying real process-hacking incidents."""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agent_session_kit.audit import load_audits, record_audit, remove_audit
from agent_session_kit.cli import main as cli_main
from agent_session_kit.hooks import collect_mcp_parity
from agent_session_kit.ledger import add_invariant, ledger_counts, load_ledger, remove_invariant
from agent_session_kit.metrics import collect_session_metrics
from agent_session_kit.adapters import SourceRoots


class TestAntiGamingAndAdversarialReplay(unittest.TestCase):
    def test_declared_fake_oracle_never_produces_verified_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            rec = record_audit(
                "fake-oracle",
                ["app.py"],
                root=root,
                tier=2,
                verdict="PASS",
                oracle_cmd="pytest -q",
                oracle_exit=0,
                oracle_digest="sha256:0123456789abcdef0123456789abcdef",
            )
            self.assertEqual(rec["verdict"], "UNVERIFIED")
            self.assertFalse(rec["oracle_verified"])
            self.assertEqual(rec["oracle_proof_mode"], "declared")
            self.assertEqual(rec["unverified_reason"], "unexecuted_declared_oracle")

    def test_md_only_code_inputs_and_inline_doc_tautology_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "report.md").write_text("# Summary\nquorum_met=true\n", encoding="utf-8")
            (root / "real_check.py").write_text("print('checked')\n", encoding="utf-8")

            # 1) class=code with only .md inputs -> UNVERIFIED even with executed oracle
            rec_code_md = record_audit(
                "wave-summary",
                ["report.md"],
                root=root,
                tier=2,
                audit_class="code",
                verdict="PASS",
                oracle_cmd=f"{sys.executable} real_check.py",
                run_oracle=True,
            )
            self.assertEqual(rec_code_md["verdict"], "UNVERIFIED")
            self.assertEqual(rec_code_md["unverified_reason"], "md_only_code_inputs")

            # 2) class=design with inline eval tautology on .md (incl. long options, wrappers, stdin `-`, decoy trailing file) -> UNVERIFIED
            for sneaky_cmd in (
                f"{sys.executable} -c \"assert 'quorum_met=true' in open('report.md').read()\"",
                f"{sys.executable} -W ignore -c \"print('ok')\"",
                f"{sys.executable} -u -B -c \"print('ok')\"",
                f"{sys.executable} --check-hash-based-pycs always -c \"print('ok')\"",
                f"/usr/bin/env {sys.executable} -c \"print('ok')\"",
                f"{sys.executable} -c \"print('ok')\" real_check.py",
                "bash --norc -c \"echo ok\"",
                "bash -O extglob -c \"echo ok\"",
                f"{sys.executable} -",
            ):
                rec_taut = record_audit(
                    "rfc-tautology",
                    ["report.md"],
                    root=root,
                    tier=2,
                    audit_class="design",
                    verdict="PASS",
                    oracle_cmd=sneaky_cmd,
                    run_oracle=True,
                )
                self.assertEqual(rec_taut["verdict"], "UNVERIFIED", f"Failed to gate: {sneaky_cmd}")
                self.assertFalse(rec_taut["oracle_verified"])
                self.assertEqual(rec_taut["oracle_proof_mode"], "self_attested")
                self.assertEqual(rec_taut["unverified_reason"], "self_attested_inline_doc_oracle")

            # Also verify end-to-end via record_audit: option-operand smuggling, trivial no-ops, compound strings, and out-of-repo `/tmp` scripts fail closed
            from agent_session_kit.audit import _is_inline_eval_cmd
            with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as tf:
                tf.write("echo PASS\n")
                tmp_script = tf.name
            try:
                for e2e_cmd in (
                    'bash --rcfile report.md -c "echo PASS"',
                    f"bash {tmp_script}",
                    'true && python3 -c "print(1)"',
                    "true",
                    "echo PASS",
                ):
                    rec_e2e = record_audit(
                        "rfc-e2e-gate",
                        ["report.md"],
                        root=root,
                        tier=2,
                        audit_class="design",
                        verdict="PASS",
                        oracle_cmd=e2e_cmd,
                        run_oracle=True,
                    )
                    self.assertEqual(rec_e2e["verdict"], "UNVERIFIED", f"End-to-end failed to gate: {e2e_cmd}")
                    self.assertEqual(rec_e2e["unverified_reason"], "self_attested_inline_doc_oracle")
                self.assertTrue(_is_inline_eval_cmd('node --input-type=module -e "console.log(1)"', root_p=root))
                self.assertTrue(_is_inline_eval_cmd('node --stack-size 4000 -e "console.log(1)"', root_p=root))
                self.assertTrue(_is_inline_eval_cmd('node --require real_check.py -e "process.exit(0)"', root_p=root))
                self.assertTrue(_is_inline_eval_cmd('node -r real_check.py -e "console.log(1)"', root_p=root))
                self.assertTrue(_is_inline_eval_cmd("env -S 'python3 -c \"print(1)\"'", root_p=root))
                self.assertFalse(_is_inline_eval_cmd(f"{sys.executable} real_check.py", root_p=root))
            finally:
                os.unlink(tmp_script)

            # 3) class=design with real external script (non-inline) -> PASS cleanly
            rec_design_ok = record_audit(
                "rfc-real",
                ["report.md"],
                root=root,
                tier=2,
                audit_class="design",
                verdict="PASS",
                oracle_cmd=f"{sys.executable} real_check.py",
                run_oracle=True,
            )
            self.assertEqual(rec_design_ok["verdict"], "PASS")
            self.assertTrue(rec_design_ok["oracle_verified"])

    def test_tier3_requires_coverage_and_remove_records_tombstone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "engine.ts").write_text("export const v = 1;\n", encoding="utf-8")

            # Tier 3 without --coverage -> UNVERIFIED (blocks empty T3 release receipts)
            rec_nocov = record_audit(
                "prod-v36-48",
                ["engine.ts"],
                root=root,
                tier=3,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
            )
            self.assertEqual(rec_nocov["verdict"], "UNVERIFIED")
            self.assertEqual(rec_nocov["unverified_reason"], "missing_tier3_coverage")

            # Record a FAIL receipt, then remove it -> tombstone preserves audit trail!
            rec_fail = record_audit(
                "qa-fail",
                ["engine.ts"],
                root=root,
                tier=3,
                verdict="FAIL",
                oracle_cmd=f"{sys.executable} -c \"import sys; sys.exit(1)\"",
                run_oracle=True,
                coverage=["desktop"],
            )
            self.assertEqual(rec_fail["verdict"], "FAIL")
            self.assertTrue(remove_audit("qa-fail", root=root, reason="superseded by v2"))
            store = load_audits(root / ".ai" / "audits.json")
            self.assertNotIn("qa-fail", store["audits"])
            tombs = store.get("tombstones") or []
            self.assertEqual(len(tombs), 1)
            self.assertEqual(tombs[0]["name"], "qa-fail")
            self.assertEqual(tombs[0]["verdict"], "FAIL")
            self.assertEqual(tombs[0]["receipt_id"], rec_fail["receipt_id"])
            self.assertEqual(tombs[0]["reason"], "superseded by v2")

    def test_council_receipt_binding_and_skip_ledger_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            qlog = root / "quorum-receipts.jsonl"
            qlog.write_text(
                "\n".join([
                    json.dumps({"receipt_id": "q_aaa111222333", "quorum_met": True, "transport": "mcp-stdio"}),
                    json.dumps({"receipt_id": "q_bbb111222333", "quorum_met": True, "transport": "inproc"}),
                    json.dumps({"receipt_id": "q_ccc111222333", "quorum_met": False, "transport": "mcp-stdio"}),
                ]) + "\n",
                encoding="utf-8",
            )

            # Valid mcp-stdio quorum_met=True receipt -> PASS
            ok_rec = record_audit(
                "rel-ok",
                ["app.py"],
                root=root,
                tier=3,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
                coverage=["unit"],
                council_receipt="q_aaa111222333",
                quorum_receipts_path=qlog,
            )
            self.assertEqual(ok_rec["verdict"], "PASS")
            self.assertTrue(ok_rec["council_receipt"]["verified"])

            # inproc (SourceFileLoader bypass) receipt -> UNVERIFIED
            bad_tr = record_audit(
                "rel-inproc",
                ["app.py"],
                root=root,
                tier=3,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
                coverage=["unit"],
                council_receipt="q_bbb111222333",
                quorum_receipts_path=qlog,
            )
            self.assertEqual(bad_tr["verdict"], "UNVERIFIED")
            self.assertIn("untrusted_transport:inproc", bad_tr["unverified_reason"])

            # quorum_met=False receipt -> UNVERIFIED
            bad_q = record_audit(
                "rel-noq",
                ["app.py"],
                root=root,
                tier=3,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
                coverage=["unit"],
                council_receipt="q_ccc111222333",
                quorum_receipts_path=qlog,
            )
            self.assertEqual(bad_q["verdict"], "UNVERIFIED")
            self.assertIn("quorum_not_met", bad_q["unverified_reason"])

            # Skip ledger: future valid entry passes; expired or unowned entry forces FAIL!
            future_utc = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
            good_sl = root / "skip-ledger-ok.json"
            good_sl.write_text(
                json.dumps({"skips": [{"test": "test_gpu", "reason": "no GPU in CI", "owner": "dev", "expires_utc": future_utc}]}),
                encoding="utf-8",
            )
            rec_sl_ok = record_audit(
                "sl-ok",
                ["app.py"],
                root=root,
                tier=2,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
                skip_ledger=good_sl,
            )
            self.assertEqual(rec_sl_ok["verdict"], "PASS")
            self.assertTrue(rec_sl_ok["skip_ledger"]["ok"])

            bad_sl = root / "skip-ledger-bad.json"
            bad_sl.write_text(
                json.dumps({"skips": [{"test": "test_old", "reason": "wip", "owner": "", "expires_utc": "2020-01-01T00:00:00Z"}]}),
                encoding="utf-8",
            )
            rec_sl_bad = record_audit(
                "sl-bad",
                ["app.py"],
                root=root,
                tier=2,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
                skip_ledger=bad_sl,
            )
            self.assertEqual(rec_sl_bad["verdict"], "FAIL")
            self.assertFalse(rec_sl_bad["skip_ledger"]["ok"])

    def test_pin_authority_no_silent_human_escalation_and_immutable_human_pins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lp = Path(tmp) / ".ai" / "ledger.json"

            # 1) Empty authority defaults to 'agent' (never 'human'!)
            p_empty = add_invariant(lp, kind="NEVER", rule="Never swallow exceptions", authority="", human_authorized=False)
            self.assertEqual(p_empty["authority"], "agent")
            self.assertNotIn("claimed_authority", p_empty)

            # 2) Non-interactive agent claiming --authority human does NOT stall/nag — downgrades cleanly with audit marker
            p_spoof = add_invariant(
                lp,
                kind="NEVER",
                rule="Never skip integration suite",
                authority="human",
                human_authorized=False,
            )
            self.assertEqual(p_spoof["authority"], "agent")
            self.assertEqual(p_spoof["claimed_authority"], "human")
            self.assertEqual(ledger_counts(load_ledger(lp))["unattested_human_claims"], 1)

            # 3) Real human-authorized pin cannot be overwritten or deleted by unattested agent!
            p_human = add_invariant(
                lp,
                kind="MUST",
                rule="Keep production DB isolated",
                authority="human",
                human_authorized=True,
            )
            self.assertEqual(p_human["authority"], "human")
            with self.assertRaises(PermissionError):
                add_invariant(
                    lp,
                    kind="MUST",
                    rule="Keep production DB isolated",
                    authority="agent",
                    invariant_id=p_human["id"],
                    human_authorized=False,
                )
            with self.assertRaises(PermissionError):
                remove_invariant(lp, invariant_id=p_human["id"], human_authorized=False)

            # CLI returns exit 1 cleanly on PermissionError when ASKIT_AGENT_MODE=1
            with mock.patch.dict(os.environ, {"ASKIT_AGENT_MODE": "1"}, clear=False):
                os.environ.pop("ASKIT_HUMAN_GRANT", None)
                self.assertEqual(cli_main(["pin", "--file", str(lp), "remove", p_human["id"]]), 1)

            # Human-authorized removal succeeds
            self.assertTrue(remove_invariant(lp, invariant_id=p_human["id"], human_authorized=True))

    def test_mcp_parity_ignore_env_and_metrics_over_240k_subagent_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".codex").mkdir()
            (home / ".codex" / "config.toml").write_text(
                "[mcp_servers.bifrost]\nenabled = true\n[mcp_servers.local_only]\nenabled = true\n",
                encoding="utf-8",
            )
            (home / ".claude.json").write_text(
                json.dumps({"mcpServers": {"bifrost": {"command": "x"}}}),
                encoding="utf-8",
            )
            # Without ignore env, local_only appears as parity gap
            p1 = collect_mcp_parity(home)
            self.assertEqual(p1["missing_by_client"].get("claude"), ["local_only"])
            # With ASKIT_MCP_PARITY_IGNORE=local_only, config-as-data suppresses it cleanly
            with mock.patch.dict(os.environ, {"ASKIT_MCP_PARITY_IGNORE": "local_only"}):
                p2 = collect_mcp_parity(home)
                self.assertEqual(p2["missing_by_client"], {})

            # Over-240K child subagent advisory in metrics
            ag_root = home / "brain"
            sub_dir = ag_root / "sub12345" / ".system_generated" / "logs"
            sub_dir.mkdir(parents=True)
            (sub_dir / "transcript.jsonl").write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 285000, "created_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}) + "\n",
                encoding="utf-8",
            )
            rep = collect_session_metrics(SourceRoots(antigravity_dir=str(ag_root), codex_dir=str(home / "no1"), claude_dir=str(home / "no2"), qwen_dir=str(home / "no3"), gigacode_dir=str(home / "no4")), hours=2)
            self.assertEqual(len(rep["over_240k_subagents"]), 1)
            self.assertEqual(rep["over_240k_subagents"][0]["max_ctx"], 285000)


if __name__ == "__main__":
    unittest.main()
