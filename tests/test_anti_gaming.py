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

    def test_read_path_legacy_and_tampered_receipts_fail_closed(self) -> None:
        from agent_session_kit.audit import check_audits, format_audit_report, format_hook_audit_hint
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            h = hashlib.sha256(b"x = 1\n").hexdigest()
            af = root / ".ai" / "audits.json"
            af.parent.mkdir()

            # 1) Legacy pre-v1.11 receipt with matching legacy receipt_id but executed=False & coverage=[]
            from agent_session_kit.audit import _compute_receipt_id
            legacy_rid = _compute_receipt_id(
                name="old-night-audit",
                tier=3,
                verdict="PASS",
                inputs=["app.py"],
                excludes=[],
                file_hashes={"app.py": h},
                coverage=[],
                oracle_digest="",
                oracle_exit=0,
                audit_class="code",
            )
            af.write_text(
                json.dumps({
                    "schema_version": 1,
                    "audits": {
                        "old-night-audit": {
                            "receipt_id": legacy_rid,
                            "name": "old-night-audit",
                            "tier": 3,
                            "verdict": "PASS",
                            "inputs": ["app.py"],
                            "files": {"app.py": h},
                            "recorded_utc": "2026-12-24T22:00:00Z",
                            "oracle": {"cmd": "pytest", "exit_code": 0, "executed": False},
                        }
                    },
                }),
                encoding="utf-8",
            )
            res = check_audits(root=root, audits_path=af)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["status"], "LEGACY")
            self.assertEqual(res[0]["verdict"], "UNVERIFIED")
            self.assertFalse(res[0]["oracle_verified"])
            self.assertIn("unexecuted_declared_oracle", res[0]["issues"])
            self.assertIn("missing_tier3_coverage", res[0]["issues"])
            self.assertIn("audit:LEGACY(old-night-audit)", format_hook_audit_hint(root, audits_path=af))
            self.assertEqual(cli_main(["audit", "--root", str(root), "--file", str(af), "check", "--strict"]), 1)

            # 2) Valid v1.12 receipt then manually flipped verdict/tampered JSON -> INVALID + UNVERIFIED
            rec = record_audit(
                "real-gate",
                ["app.py"],
                root=root,
                audits_path=af,
                tier=2,
                verdict="FAIL",
                oracle_cmd=f"{sys.executable} -c \"import sys; sys.exit(1)\"",
                run_oracle=True,
            )
            self.assertEqual(rec["verdict"], "FAIL")
            raw = json.loads(af.read_text(encoding="utf-8"))
            raw["audits"]["real-gate"]["verdict"] = "PASS"
            raw["audits"]["real-gate"]["oracle_verified"] = True
            af.write_text(json.dumps(raw), encoding="utf-8")
            res2 = check_audits(root=root, audits_path=af, name="real-gate")
            self.assertEqual(res2[0]["status"], "INVALID")
            self.assertEqual(res2[0]["verdict"], "UNVERIFIED")
            self.assertIn("receipt_id_mismatch", res2[0]["issues"])
            self.assertIn("audit:INVALID(real-gate)", format_hook_audit_hint(root, audits_path=af))
            self.assertIn("INVALID", format_audit_report(res2))

    def test_stale_cache_snapshot_age_and_ledger_source_cap(self) -> None:
        from agent_session_kit.audit import check_audits, format_audit_report, format_hook_audit_hint
        from agent_session_kit.ledger import add_entry, format_rollover_index

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mirror = root / "cnp_mirror.json"
            mirror.write_text('{"pr": 42}\n', encoding="utf-8")
            # Fresh file mtime (just written!), but explicit snapshot_ts is 13 days old -> must fail closed!
            old_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=13)).strftime("%Y-%m-%dT%H:%M:%SZ")
            rec_old = record_audit(
                "live-pr-check",
                ["cnp_mirror.json"],
                root=root,
                audit_class="ops",
                tier=2,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
                snapshot_ts=old_ts,
                max_input_age_hours=24,
            )
            self.assertEqual(rec_old["verdict"], "UNVERIFIED")
            self.assertEqual(rec_old["unverified_reason"], "stale_cache_age_exceeded")
            chk = check_audits(root=root, name="live-pr-check")
            self.assertEqual(chk[0]["status"], "STALE-CACHE")
            self.assertEqual(chk[0]["age_source"], "explicit")
            self.assertIn("STALE-CACHE", format_audit_report(chk))
            self.assertIn("audit:STALE-CACHE(live-pr-check)", format_hook_audit_hint(root))
            self.assertEqual(cli_main(["audit", "--root", str(root), "check", "--name", "live-pr-check", "--strict"]), 1)

            # Unknown snapshot_ts with max_input_age_hours also fails closed!
            rec_unk = record_audit(
                "unk-age",
                ["cnp_mirror.json"],
                root=root,
                audit_class="ops",
                tier=2,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
                snapshot_ts="unknown",
                max_input_age_hours=24,
            )
            self.assertEqual(rec_unk["verdict"], "UNVERIFIED")
            self.assertEqual(rec_unk["unverified_reason"], "stale_cache_unknown_age")

            # Future snapshot_ts (e.g. 2099) rejected on record AND fails closed to INVALID on read!
            with self.assertRaises(ValueError):
                record_audit(
                    "future-snap",
                    ["cnp_mirror.json"],
                    root=root,
                    audit_class="ops",
                    tier=2,
                    verdict="PASS",
                    oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                    run_oracle=True,
                    snapshot_ts="2099-01-01T00:00:00Z",
                    max_input_age_hours=24,
                )
            # Hand-crafted receipt with future snapshot_ts -> INVALID + UNVERIFIED on read
            import hashlib
            from agent_session_kit.audit import _compute_receipt_id
            mh = hashlib.sha256(mirror.read_bytes()).hexdigest()
            fut_rid = _compute_receipt_id(
                name="forged-future",
                tier=2,
                verdict="PASS",
                inputs=["cnp_mirror.json"],
                excludes=[],
                file_hashes={"cnp_mirror.json": mh},
                coverage=[],
                oracle_digest="a" * 64,
                oracle_exit=0,
                audit_class="ops",
                snapshot_ts="2099-01-01T00:00:00Z",
            )
            fut_af = root / ".ai" / "future_audits.json"
            fut_af.write_text(
                json.dumps({
                    "schema_version": 1,
                    "audits": {
                        "forged-future": {
                            "receipt_id": fut_rid,
                            "name": "forged-future",
                            "tier": 2,
                            "audit_class": "ops",
                            "verdict": "PASS",
                            "oracle_verified": True,
                            "inputs": ["cnp_mirror.json"],
                            "files": {"cnp_mirror.json": mh},
                            "oracle": {"cmd": "pytest", "exit_code": 0, "digest": "a" * 64, "executed": True},
                            "snapshot_ts": "2099-01-01T00:00:00Z",
                            "max_input_age_hours": 24,
                            "recorded_utc": "2026-12-25T08:00:00Z",
                        }
                    },
                }),
                encoding="utf-8",
            )
            fut_res = check_audits(root=root, audits_path=fut_af, name="forged-future")
            self.assertEqual(fut_res[0]["status"], "INVALID")
            self.assertEqual(fut_res[0]["verdict"], "UNVERIFIED")
            self.assertIn("future_snapshot_ts", fut_res[0]["issues"])

            # Fresh snapshot_ts passes initially, then fails check --max-input-age-hours when stricter threshold passed
            fresh_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            rec_ok = record_audit(
                "fresh-snap",
                ["cnp_mirror.json"],
                root=root,
                audit_class="ops",
                tier=2,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
                snapshot_ts=fresh_ts,
                max_input_age_hours=24,
            )
            self.assertEqual(rec_ok["verdict"], "PASS")
            self.assertEqual(check_audits(root=root, name="fresh-snap")[0]["status"], "FRESH")
            self.assertEqual(check_audits(root=root, name="fresh-snap", max_input_age_hours=1.0)[0]["status"], "STALE-CACHE")

            # Ledger source='stale_cache': capped at OBSERVED, banned from world_grounding & REFUTED, tagged [STALE-CACHE]
            lp = root / ".ai" / "ledger.json"
            with self.assertRaises(ValueError):
                add_entry(lp, claim="Mirror shows PR 42 merged", tier="VERIFIED", source="stale_cache", evidence="mirror")
            with self.assertRaises(ValueError):
                add_entry(lp, claim="Mirror shows PR 42 merged", tier="OBSERVED", source="stale_cache", scope="world_grounding")
            with self.assertRaises(ValueError):
                add_entry(lp, claim="Mirror shows PR 42 closed", tier="OBSERVED", source="stale_cache", refuted=True, reason="old")
            entry, _ = add_entry(lp, claim="Mirror snapshot from Dec 12 shows PR 42 open", tier="OBSERVED", source="stale_cache", evidence="cnp-mirror")
            self.assertEqual(entry["source"], "stale_cache")
            self.assertEqual(entry["tier"], "OBSERVED")
            idx = format_rollover_index(lp)
            self.assertIn("stale_cache=1", idx)
            self.assertIn("[STALE-CACHE]", idx)

    def test_receipt_v1_discovery_prune_legacy_and_dag_boundary(self) -> None:
        import ast, hashlib
        from agent_session_kit.audit import _compute_receipt_id, check_audits, prune_legacy_audits

        # 1) DAG boundary: zero imports OR hardcoded references to 'bifrost' in agent_session_kit/*.py
        import re
        pkg_dir = Path(__file__).resolve().parent.parent / "agent_session_kit"
        for py in sorted(pkg_dir.glob("*.py")):
            txt = py.read_text(encoding="utf-8")
            self.assertEqual(
                re.findall(r"bifrost", txt, flags=re.IGNORECASE),
                [],
                f"Hardcoded 'bifrost' coupling found in {py.name}",
            )
            tree = ast.parse(txt, filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("bifrost"))
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(node.module.startswith("bifrost"))

        # 2) Self-describing receipt/v1 under .agent/receipts/*.jsonl (including mcp-http) + prune-legacy
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("x = 2\n", encoding="utf-8")
            rdir = root / ".agent" / "receipts"
            rdir.mkdir(parents=True)
            (rdir / "bifrost-quorum.jsonl").write_text(
                json.dumps({
                    "schema_version": 1,
                    "receipt_id": "q_9999eeee8888",
                    "kind": "quorum",
                    "recorded_utc": "2026-12-25T11:00:00Z",
                    "producer": {"id": "bifrost-agent-kit", "version": "1.12.0", "transport": "mcp-http"},
                    "quorum": {"status": "COMPLETE", "quorum_met": True, "succeeded": 2, "total": 2, "min_quorum": 2},
                }) + "\n",
                encoding="utf-8",
            )
            rec = record_audit(
                "v1-http-ok",
                ["app.py"],
                root=root,
                tier=3,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
                coverage=["unit"],
                council_receipt="q_9999eeee8888",
            )
            self.assertEqual(rec["verdict"], "PASS")
            self.assertTrue(rec["council_receipt"]["verified"])

            # Add one LEGACY receipt and archive it via prune-legacy
            h = hashlib.sha256((root / "app.py").read_bytes()).hexdigest()
            af = root / ".ai" / "audits.json"
            data = json.loads(af.read_text(encoding="utf-8"))
            leg_rid = _compute_receipt_id(
                name="old-leg", tier=3, verdict="PASS", inputs=["app.py"], excludes=[],
                file_hashes={"app.py": h}, coverage=[], oracle_digest="", oracle_exit=0, audit_class="code",
            )
            data["audits"]["old-leg"] = {
                "receipt_id": leg_rid, "name": "old-leg", "tier": 3, "verdict": "PASS",
                "inputs": ["app.py"], "files": {"app.py": h}, "recorded_utc": "2026-12-24T20:00:00Z",
                "oracle": {"cmd": "pytest", "exit_code": 0, "executed": False},
            }
            af.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(prune_legacy_audits(root=root, dry_run=True), ["old-leg"])
            self.assertEqual(cli_main(["audit", "--root", str(root), "prune-legacy"]), 0)
            res = check_audits(root=root)
            self.assertEqual([r["name"] for r in res], ["v1-http-ok"])


if __name__ == "__main__":
    unittest.main()
