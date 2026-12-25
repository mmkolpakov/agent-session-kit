"""Synthetic unit tests for agent-session-kit (zero real user data)."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agent_session_kit.adapters import SourceRoots, parse_claude, parse_codex
from agent_session_kit.archive import (
    build_handoff_markdown,
    list_archived_sessions,
    run_backup,
    search_archived_sessions,
)
from agent_session_kit.bundle import BundleError, pack_session, restore_bundle
from agent_session_kit.cli import main as cli_main
from agent_session_kit.convert import convert_session
from agent_session_kit.redact import find_secrets, redact_text


def _write_jsonl(path: str, records: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


class SyntheticFixturesMixin:
    def _create_roots(self, base: str) -> SourceRoots:
        agy_dir = os.path.join(base, "agy_brain")
        codex_dir = os.path.join(base, "codex_sessions")
        claude_dir = os.path.join(base, "claude_projects")
        qwen_dir = os.path.join(base, "qwen_projects")
        gigacode_dir = os.path.join(base, "gigacode_projects")
        os.makedirs(agy_dir, exist_ok=True)
        os.makedirs(codex_dir, exist_ok=True)
        os.makedirs(claude_dir, exist_ok=True)
        os.makedirs(qwen_dir, exist_ok=True)
        os.makedirs(gigacode_dir, exist_ok=True)

        # Synthetic Antigravity session + artifact
        agy_conv = os.path.join(agy_dir, "conv-synth-001")
        _write_jsonl(
            os.path.join(agy_conv, ".system_generated", "logs", "transcript.jsonl"),
            [
                {
                    "type": "USER_INPUT",
                    "created_at": "2026-01-15T10:00:00Z",
                    "content": "Check /home/alice/work/demo/app.py for token sk-synth1234567890abcdef",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-01-15T10:00:05Z",
                    "model": "demo-planner-1",
                    "content": "Found hardcoded token in /home/alice/work/demo/app.py.",
                },
            ],
        )
        with open(os.path.join(agy_conv, "notes.md"), "w", encoding="utf-8") as fh:
            fh.write("# Notes\nBearer syntheticBearerTokenValue1234567890\n")

        # Synthetic Codex session
        codex_file = os.path.join(codex_dir, "2026", "01", "15", "rollout-synth-001.jsonl")
        _write_jsonl(
            codex_file,
            [
                {
                    "timestamp": "2026-01-15T11:00:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "codex-synth-001",
                        "cwd": "/home/alice/work/demo",
                        "model": "demo-codex-model",
                    },
                },
                {
                    "timestamp": "2026-01-15T11:00:01Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "user_message",
                        "message": "Refactor parser in /home/alice/work/demo",
                    },
                },
                {
                    "timestamp": "2026-01-15T11:00:02Z",
                    "type": "response_item",
                    "payload": {"type": "reasoning", "encrypted_content": "opaque"},
                },
                {
                    "timestamp": "2026-01-15T11:00:03Z",
                    "type": "response_item",
                    "payload": {"type": "function_call", "name": "shell", "arguments": "{}"},
                },
                {
                    "timestamp": "2026-01-15T11:00:04Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "agent_message",
                        "message": "Parser refactored with zero dependencies.",
                    },
                },
            ],
        )

        # Synthetic Claude Code session
        claude_file = os.path.join(claude_dir, "-home-alice-work-demo", "claude-synth-001.jsonl")
        _write_jsonl(
            claude_file,
            [
                {
                    "type": "user",
                    "uuid": "u-1",
                    "parentUuid": None,
                    "sessionId": "claude-synth-001",
                    "timestamp": "2026-01-15T12:00:00Z",
                    "cwd": "/home/alice/work/demo",
                    "gitBranch": "main",
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "Summarize /home/alice/work/demo tests."}],
                    },
                },
                {
                    "type": "assistant",
                    "uuid": "a-1",
                    "parentUuid": "u-1",
                    "sessionId": "claude-synth-001",
                    "timestamp": "2026-01-15T12:00:05Z",
                    "cwd": "/home/alice/work/demo",
                    "gitBranch": "main",
                    "message": {
                        "role": "assistant",
                        "model": "demo-claude-model",
                        "content": [
                            {"type": "thinking", "thinking": "internal", "signature": "sig-xyz"},
                            {"type": "tool_use", "id": "t-1", "name": "Read", "input": {}},
                            {"type": "text", "text": "All synthetic unit tests pass."},
                        ],
                    },
                },
            ],
        )

        return SourceRoots(
            antigravity_dir=agy_dir,
            codex_dir=codex_dir,
            claude_dir=claude_dir,
            qwen_dir=qwen_dir,
            gigacode_dir=gigacode_dir,
        )


class TestRedaction(unittest.TestCase):
    def test_redacts_common_secret_shapes(self) -> None:
        sample = "\n".join(
            [
                "key=sk-synth1234567890abcdef",
                "gh=ghp_synthTokenValue1234567890",
                "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturePayload123456",
                "url=https://alice:supersecret99@example.invalid/repo.git",
                "auth=Bearer syntheticBearerTokenValue1234567890",
                "-----BEGIN RSA PRIVATE KEY-----\nMIIEFAKEKEYDATA\n-----END RSA PRIVATE KEY-----",
            ]
        )
        hits = set(find_secrets(sample))
        self.assertTrue(
            {"sk_key", "github_token", "jwt", "url_credentials", "bearer_token", "private_key"}
            <= hits
        )
        redacted = redact_text(sample)
        self.assertEqual(find_secrets(redacted), [])
        self.assertNotIn("supersecret99", redacted)
        self.assertNotIn("MIIEFAKEKEYDATA", redacted)


class TestL1Bundle(SyntheticFixturesMixin, unittest.TestCase):
    def test_pack_dry_run_restore_remap_and_overwrite_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            bundle = os.path.join(tmp, "codex.tar.gz")
            packed = pack_session(
                "codex",
                "latest",
                bundle,
                roots=roots,
                source_home="/home/alice",
                source_cwd="/home/alice/work/demo",
            )
            self.assertEqual(packed.files_packed, 1)
            self.assertTrue(os.path.isfile(bundle))

            target_home = os.path.join(tmp, "bob_home")
            target_cwd = os.path.join(target_home, "projects", "demo")

            dry = restore_bundle(
                bundle,
                target_home=target_home,
                target_cwd=target_cwd,
                dry_run=True,
            )
            self.assertTrue(dry.dry_run)
            self.assertEqual(len(dry.files_restored), 1)
            self.assertFalse(os.path.exists(dry.files_restored[0]))

            restored = restore_bundle(
                bundle,
                target_home=target_home,
                target_cwd=target_cwd,
                dry_run=False,
            )
            dest_file = restored.files_restored[0]
            self.assertTrue(os.path.isfile(dest_file))
            with open(dest_file, encoding="utf-8") as fh:
                content = fh.read()
            self.assertIn(target_cwd, content)
            self.assertNotIn("/home/alice/work/demo", content)

            # Overwrite must fail without --force
            with self.assertRaises(BundleError):
                restore_bundle(bundle, target_home=target_home, target_cwd=target_cwd, force=False)

            # Overwrite succeeds with --force
            forced = restore_bundle(
                bundle, target_home=target_home, target_cwd=target_cwd, force=True
            )
            self.assertEqual(forced.files_restored, [dest_file])

    def test_claude_restore_updates_escaped_project_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            bundle = os.path.join(tmp, "claude.tar.gz")
            pack_session(
                "claude",
                "latest",
                bundle,
                roots=roots,
                source_home="/home/alice",
                source_cwd="/home/alice/work/demo",
            )
            target_home = os.path.join(tmp, "bob_home")
            target_cwd = "/home/bob/repos/demo"
            res = restore_bundle(bundle, target_home=target_home, target_cwd=target_cwd)
            self.assertIn("-home-bob-repos-demo", res.files_restored[0])

    def test_antigravity_pack_and_restore_with_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            bundle = os.path.join(tmp, "agy.tar.gz")
            packed = pack_session(
                "antigravity", "conv-synth-001", bundle, roots=roots, source_home="/home/alice"
            )
            self.assertEqual(packed.files_packed, 2)  # transcript.jsonl + notes.md
            target_home = os.path.join(tmp, "bob_home")
            res = restore_bundle(bundle, target_home=target_home)
            self.assertEqual(len(res.files_restored), 2)

    def test_rejects_sha256_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            orig = os.path.join(tmp, "orig.tar.gz")
            tampered = os.path.join(tmp, "tampered.tar.gz")
            pack_session("codex", "latest", orig, roots=roots)

            with tarfile.open(orig, "r:gz") as src, tarfile.open(tampered, "w:gz") as dst:
                for m in src.getmembers():
                    data = src.extractfile(m).read()
                    if m.name.startswith("data/"):
                        data += b"\n{\"tampered\": true}\n"
                    info = tarfile.TarInfo(name=m.name)
                    info.size = len(data)
                    dst.addfile(info, io.BytesIO(data))

            with self.assertRaises(BundleError) as ctx:
                restore_bundle(tampered, target_dir=os.path.join(tmp, "out"))
            self.assertIn("SHA-256 mismatch", str(ctx.exception))

    def test_rejects_zip_slip_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            evil_traversal = os.path.join(tmp, "traversal.tar.gz")
            with tarfile.open(evil_traversal, "w:gz") as tf:
                payload = b"pwned"
                info = tarfile.TarInfo(name="../escape.txt")
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            with self.assertRaises(BundleError):
                restore_bundle(evil_traversal, target_dir=os.path.join(tmp, "out1"))

            evil_symlink = os.path.join(tmp, "symlink.tar.gz")
            with tarfile.open(evil_symlink, "w:gz") as tf:
                info = tarfile.TarInfo(name="data/link")
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tf.addfile(info)
            with self.assertRaises(BundleError):
                restore_bundle(evil_symlink, target_dir=os.path.join(tmp, "out2"))

    def test_manifest_format_version_emitted_and_rejects_future_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            orig = os.path.join(tmp, "orig.tar.gz")
            future = os.path.join(tmp, "future.tar.gz")
            packed = pack_session("codex", "latest", orig, roots=roots)
            self.assertEqual(packed.format_version, 1)

            with tarfile.open(orig, "r:gz") as src, tarfile.open(future, "w:gz") as dst:
                for m in src.getmembers():
                    data = src.extractfile(m).read()
                    if m.name == "manifest.json":
                        obj = json.loads(data.decode("utf-8"))
                        self.assertEqual(obj["format_version"], 1)
                        obj["format_version"] = 99
                        data = json.dumps(obj).encode("utf-8")
                    info = tarfile.TarInfo(name=m.name)
                    info.size = len(data)
                    dst.addfile(info, io.BytesIO(data))

            with self.assertRaises(BundleError) as ctx:
                restore_bundle(future, target_dir=os.path.join(tmp, "out"))
            self.assertIn("format_version", str(ctx.exception))


class TestL2ArchiveAndHandoff(SyntheticFixturesMixin, unittest.TestCase):
    def test_backup_redacts_hardens_and_blocks_secrets_in_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            archive_dir = os.path.join(tmp, "archive")

            summary = run_backup(archive_dir, roots=roots, push=False)
            self.assertTrue(summary.committed)
            self.assertEqual(summary.total_indexed, 3)
            self.assertEqual(summary.exported_sessions, 3)
            self.assertEqual(summary.exported_artifacts, 1)

            # Verify 0700 permissions and pre-commit hook presence
            mode = stat.S_IMODE(os.stat(archive_dir).st_mode)
            self.assertEqual(mode, 0o700)
            hook = os.path.join(archive_dir, ".git", "hooks", "pre-commit")
            self.assertTrue(os.path.isfile(hook) and os.access(hook, os.X_OK))

            # Verify secrets were redacted in archived files
            agy_digest = os.path.join(archive_dir, "sessions", "antigravity")
            found_md = []
            for root_d, _dirs, files in os.walk(agy_digest):
                for fn in files:
                    if fn.endswith(".md"):
                        with open(os.path.join(root_d, fn), encoding="utf-8") as fh:
                            found_md.append(fh.read())
            self.assertTrue(found_md)
            self.assertNotIn("sk-synth1234567890abcdef", found_md[0])
            self.assertIn("[REDACTED_SK]", found_md[0])

            # Verify list, search, and handoff
            rows = list_archived_sessions(archive_dir)
            self.assertEqual(len(rows), 3)
            hits = search_archived_sessions("refactored", archive_dir)
            self.assertEqual(len(hits), 1)

            _src, brief = build_handoff_markdown(
                "codex", "latest", repo_dir=archive_dir, turns=4, refresh=False
            )
            self.assertIn("Cross-Agent Session Handoff", brief)
            self.assertIn("Parser refactored", brief)

            # Verify pre-commit hook blocks an unredacted secret staged manually
            leak_file = os.path.join(archive_dir, "leak.txt")
            with open(leak_file, "w", encoding="utf-8") as fh:
                fh.write("oops sk-liveSecretShouldBeBlocked123456\n")
            subprocess.run(["git", "-C", archive_dir, "add", "leak.txt"], check=True)
            res = subprocess.run(
                ["git", "-C", archive_dir, "commit", "-m", "should fail"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("blocked commit", res.stderr)


class TestL3Convert(SyntheticFixturesMixin, unittest.TestCase):
    def test_codex_to_claude_and_back_with_loss_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            codex_src = os.path.join(
                roots.codex_dir, "2026", "01", "15", "rollout-synth-001.jsonl"
            )
            claude_out = os.path.join(tmp, "from-codex.jsonl")
            rep1 = convert_session("codex", "claude", codex_src, claude_out)
            self.assertEqual(rep1.turns_converted, 2)
            self.assertEqual(rep1.dropped_items.get("encrypted_reasoning"), 1)
            self.assertEqual(rep1.dropped_items.get("tool_call"), 1)

            parsed_claude = parse_claude(claude_out)
            self.assertEqual(len(parsed_claude.turns), 2)
            self.assertEqual(parsed_claude.turns[0].role, "user")
            self.assertIn("Refactor parser", parsed_claude.turns[0].text)
            self.assertEqual(parsed_claude.turns[1].role, "assistant")

            # Convert original Claude fixture (with thinking_signature + tool_use) to Codex
            claude_src = os.path.join(
                roots.claude_dir, "-home-alice-work-demo", "claude-synth-001.jsonl"
            )
            codex_out = os.path.join(tmp, "from-claude.jsonl")
            rep2 = convert_session("claude", "codex", claude_src, codex_out)
            self.assertEqual(rep2.turns_converted, 2)
            self.assertEqual(rep2.dropped_items.get("thinking_signature"), 1)
            self.assertEqual(rep2.dropped_items.get("tool_call"), 1)

            parsed_codex = parse_codex(codex_out)
            self.assertEqual(len(parsed_codex.turns), 2)
            self.assertIn("synthetic unit tests pass", parsed_codex.turns[1].text)
            self.assertTrue(rep2.session_id)
            self.assertIn("codex exec resume", rep2.resume_hint)

    def test_antigravity_to_codex_0178_and_claude_with_max_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            agy_src = os.path.join(
                roots.antigravity_dir,
                "conv-synth-001",
                ".system_generated",
                "logs",
                "transcript.jsonl",
            )
            codex_out = os.path.join(tmp, "from-agy-codex.jsonl")
            rep_cx = convert_session(
                "antigravity",
                "codex",
                agy_src,
                codex_out,
                redact=True,
                max_turns=1,
                model_provider="bifrost",
            )
            self.assertEqual(rep_cx.turns_converted, 1)
            self.assertEqual(rep_cx.dropped_items.get("earlier_turns_trimmed"), 1)
            self.assertIn(rep_cx.session_id, rep_cx.resume_hint)

            with open(codex_out, encoding="utf-8") as fh:
                recs = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual(recs[0]["type"], "session_meta")
            self.assertEqual(recs[0]["ordinal"], 0)
            meta = recs[0]["payload"]
            self.assertEqual(meta["id"], rep_cx.session_id)
            self.assertEqual(meta["session_id"], rep_cx.session_id)
            self.assertEqual(meta["source"], "exec")
            self.assertEqual(meta["originator"], "codex_exec")
            self.assertEqual(meta["model_provider"], "bifrost")
            self.assertEqual(recs[1]["ordinal"], 1)
            self.assertEqual(recs[1]["type"], "response_item")
            self.assertEqual(parse_codex(codex_out).turns[0].role, "assistant")

            claude_out = os.path.join(tmp, "from-agy-claude.jsonl")
            rep_cl = convert_session("antigravity", "claude", agy_src, claude_out, redact=True)
            self.assertEqual(rep_cl.turns_converted, 2)
            with open(claude_out, encoding="utf-8") as fh:
                cl_recs = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual(cl_recs[0]["userType"], "external")
            self.assertNotIn("sk-synth1234567890abcdef", cl_recs[0]["message"]["content"][0]["text"])
            self.assertEqual(len(parse_claude(claude_out).turns), 2)
            self.assertIn("~/.claude/projects/", rep_cl.resume_hint)
            self.assertIn(f"claude --resume {rep_cl.session_id}", rep_cl.resume_hint)

    def test_parse_codex_0178_model_from_provenance_and_turn_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "rollout-0178.jsonl")
            _write_jsonl(
                p,
                [
                    {
                        "timestamp": "2026-12-22T10:00:00Z",
                        "type": "session_meta",
                        "payload": {
                            "id": "cx-178",
                            "cwd": "/tmp/demo",
                            "base_instructions": {"provenance": {"type": "model", "model": "prov/model-a"}},
                        },
                    },
                    {
                        "timestamp": "2026-12-22T10:00:01Z",
                        "type": "turn_context",
                        "payload": {"model": "prov/model-b"},
                    },
                    {
                        "timestamp": "2026-12-22T10:00:02Z",
                        "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                    },
                ],
            )
            ir = parse_codex(p)
            self.assertEqual(ir.model, "prov/model-b")
            self.assertEqual(len(ir.turns), 1)


class TestCliSmoke(SyntheticFixturesMixin, unittest.TestCase):
    def test_cli_pack_restore_and_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            codex_src = os.path.join(
                roots.codex_dir, "2026", "01", "15", "rollout-synth-001.jsonl"
            )
            bundle = os.path.join(tmp, "cli.tar.gz")
            rc = cli_main(["pack", "codex", codex_src, "--out", bundle])
            self.assertEqual(rc, 0)
            rc = cli_main(
                ["restore", bundle, "--target-dir", os.path.join(tmp, "restored"), "--dry-run"]
            )
            self.assertEqual(rc, 0)


class TestLedgerAndRollover(SyntheticFixturesMixin, unittest.TestCase):
    def test_tiers_pinning_dedup_cascade_redaction_and_handoff_integration(self) -> None:
        from agent_session_kit.ledger import (
            add_entry,
            format_rollover_index,
            ledger_counts,
            load_ledger,
            refute_entry,
        )

        with tempfile.TemporaryDirectory() as tmp:
            lp = os.path.join(tmp, "ledger.json")
            # Trivial claim and PROVEN without evidence must be rejected
            with self.assertRaises(ValueError):
                add_entry(lp, claim="ok", tier="VERIFIED")
            with self.assertRaises(ValueError):
                add_entry(lp, claim="All unit tests pass cleanly", tier="PROVEN", evidence="")
            with self.assertRaises(ValueError):
                add_entry(lp, claim="Rejected approach without explanation", refuted=True)

            # Add root assumption + dependent claim + transitive dependent + PROVEN fact + secret redaction
            e_root, _ = add_entry(
                lp,
                claim="Target host supports Hyper-V GPU passthrough cleanly",
                tier="VERIFIED",
                evidence="docs/arch.md:14",
                entry_id="root_hv",
            )
            self.assertEqual(stat.S_IMODE(os.stat(lp).st_mode), 0o600)
            e_dep1, _ = add_entry(
                lp,
                claim="Migrate desktop workloads into Hyper-V Gen2 VM",
                tier="OBSERVED",
                depends_on=[e_root["id"]],
                entry_id="dep_vm",
            )
            e_dep2, _ = add_entry(
                lp,
                claim="Configure usbipd-win bridge into Hyper-V Gen2 VM",
                tier="OBSERVED",
                depends_on=[e_dep1["id"]],
                entry_id="dep_usb",
            )
            e_proven, _ = add_entry(
                lp,
                claim="SSE streaming passes 21/21 unit tests under -W error",
                tier="PROVEN",
                evidence="python3 -W error -m unittest (exit 0) sk-secret1234567890abcdef",
                entry_id="p_sse",
            )
            self.assertNotIn("sk-secret1234567890abcdef", e_proven["evidence"])
            self.assertIn("[REDACTED_SK]", e_proven["evidence"])

            # Duplicate claim upgrades tier instead of duplicating
            e_up, _ = add_entry(
                lp,
                claim="  SSE streaming passes 21/21 unit tests under -W error ",
                tier="TESTED",
                evidence="pytest ok",
            )
            self.assertEqual(e_up["id"], "p_sse")
            self.assertEqual(e_up["tier"], "PROVEN")  # does not downgrade PROVEN -> TESTED

            # Refuting root must transitively invalidate dep_vm and dep_usb
            _ref, inv = refute_entry(
                lp,
                entry_id="root_hv",
                reason="Loses RTX GPU and starves 64GB host RAM",
                oracle_hash="sha256:deadbeef",
            )
            self.assertEqual(set(inv), {"dep_vm", "dep_usb"})
            counts = ledger_counts(load_ledger(lp))
            self.assertEqual(counts["proven"], 1)
            self.assertEqual(counts["refuted"], 1)
            self.assertEqual(counts["invalidated"], 2)

            # Rollover index keeps 1-line summary + pinned PROVEN + REFUTED negative memory
            idx = format_rollover_index(lp, max_facts=5)
            self.assertIn("[ledger:ledger proven=1 tested=0 verified=0 observed=0 refuted=1 invalidated=2", idx)
            self.assertIn("Pinned Grounded Facts (PROVEN / TESTED)", idx)
            self.assertIn("Negative Memory (REFUTED", idx)
            self.assertIn("sha256:deadbeef", idx)
            self.assertNotIn("dep_usb", idx)

            # CLI smoke + handoff --ledger integration
            self.assertEqual(cli_main(["ledger", "--file", lp, "index"]), 0)
            roots = self._create_roots(tmp)
            archive_dir = os.path.join(tmp, "archive")
            run_backup(archive_dir, roots=roots, push=False)
            _src, md = build_handoff_markdown(
                "codex", "latest", repo_dir=archive_dir, turns=2, refresh=False, ledger_path=lp
            )
            self.assertIn("## Grounded Fact & Refutation Ledger", md)
            self.assertIn("[REFUTED]", md)
            self.assertIn("Parser refactored", md)

            # Regression guards caught by cross-family Disprover audit:
            # 1) Sticky negative memory + claim/id collision guard + unknown depends_on rejection
            with self.assertRaises(ValueError):
                add_entry(lp, claim="Re-enabling refuted entry", entry_id="root_hv", tier="VERIFIED")
            with self.assertRaises(ValueError):
                add_entry(lp, claim="Different claim colliding with existing id", entry_id="p_sse", tier="VERIFIED")
            with self.assertRaises(ValueError):
                add_entry(lp, claim="Child depending on invalidated parent", tier="OBSERVED", depends_on=["dep_vm"])
            with self.assertRaises(ValueError):
                add_entry(lp, claim="Child depending on typo parent id", tier="OBSERVED", depends_on=["f_does_not_exist"])
            # 2) refute_entry rejects empty reason+evidence and redacts oracle_hash
            with self.assertRaises(ValueError):
                refute_entry(lp, entry_id="p_sse", reason="", evidence="")
            ref_h, _ = add_entry(
                lp,
                claim="Leaked token inside oracle hash must be redacted",
                refuted=True,
                reason="failed probe",
                oracle_hash="sk-leakHash1234567890abcdef",
            )
            self.assertNotIn("sk-leakHash1234567890abcdef", ref_h["oracle_hash"])
            self.assertIn("[REDACTED_SK]", ref_h["oracle_hash"])
            # 3) load_ledger rejects bool schema_version and non-dict / invalid entries
            bad_bool = os.path.join(tmp, "bad_bool.json")
            with open(bad_bool, "w", encoding="utf-8") as fh:
                json.dump({"schema_version": True, "entries": []}, fh)
            with self.assertRaises(ValueError):
                load_ledger(bad_bool)
            bad_ent = os.path.join(tmp, "bad_ent.json")
            with open(bad_ent, "w", encoding="utf-8") as fh:
                json.dump({"schema_version": 1, "entries": [1]}, fh)
            with self.assertRaises(ValueError):
                load_ledger(bad_ent)
            # 4) Recency ordering: updating an older VERIFIED entry puts it first in Recent Verified
            lp2 = os.path.join(tmp, "recency.json")
            add_entry(lp2, claim="Older verified observation one", tier="VERIFIED", entry_id="v_old")
            add_entry(lp2, claim="Newer verified observation two", tier="VERIFIED", entry_id="v_new")
            d2 = load_ledger(lp2)
            d2["entries"][0]["updated_utc"] = "2026-12-23T12:00:00Z"
            d2["entries"][1]["updated_utc"] = "2026-12-23T10:00:00Z"
            from agent_session_kit.ledger import save_ledger
            save_ledger(lp2, d2)
            idx2 = format_rollover_index(lp2, max_facts=1)
            self.assertIn("v_old", idx2)
            self.assertNotIn("v_new", idx2)

            # 5) Synthetic provenance anti-laundering guard: capped at OBSERVED until oracle/human promotes it
            with self.assertRaises(ValueError):
                add_entry(
                    lp2,
                    claim="Project has frontpage virality potential on HN",
                    tier="PROVEN",
                    evidence="persona panel vote",
                    source="synthetic_audience",
                )
            with self.assertRaises(ValueError):
                add_entry(
                    lp2,
                    claim="Teachers will definitely adopt this module",
                    tier="VERIFIED",
                    source="synthetic_audience",
                )
            with self.assertRaises(ValueError):
                add_entry(
                    lp2,
                    claim="Persona thinks 108 Mt energy formula is off by 1000x",
                    refuted=True,
                    reason="mental math guess",
                    source="synthetic_audience",
                )
            syn_e, _ = add_entry(
                lp2,
                claim="Slide 4 says 8.48 / 2 = 4.25 instead of 4.24",
                tier="OBSERVED",
                evidence="blind persona panel",
                source="synthetic_audience",
                entry_id="syn_math",
            )
            self.assertEqual(syn_e["source"], "synthetic_audience")
            idx_syn = format_rollover_index(lp2, max_facts=10)
            self.assertIn("[SYNTHETIC · NOT EVIDENCE]", idx_syn)
            self.assertIn("synthetic=1", idx_syn)
            # Promoting synthetic_audience without evidence must fail (even to VERIFIED)
            with self.assertRaises(ValueError):
                add_entry(
                    lp2,
                    claim="Slide 4 says 8.48 / 2 = 4.25 instead of 4.24",
                    tier="VERIFIED",
                    evidence="",
                    source="oracle",
                    entry_id="syn_math",
                )
            # Synthetic_audience cannot refute an existing entry via refute_entry either
            with self.assertRaises(ValueError):
                refute_entry(lp2, entry_id="syn_math", reason="persona vote", source="synthetic_audience")
            # Promoting via real oracle with evidence succeeds and records promoted_from
            prom_e, _ = add_entry(
                lp2,
                claim="Slide 4 says 8.48 / 2 = 4.25 instead of 4.24",
                tier="PROVEN",
                evidence="python3 -c 'assert 8.48/2 == 4.24'",
                source="oracle",
                entry_id="syn_math",
            )
            self.assertEqual(prom_e["tier"], "PROVEN")
            self.assertEqual(prom_e["source"], "oracle")
            self.assertEqual(prom_e["promoted_from"], "synthetic_audience")
            # Synthetic_audience must NOT mutate an existing oracle/human entry (no silent payload/evidence poisoning)
            with self.assertRaises(ValueError):
                add_entry(
                    lp2,
                    claim="Slide 4 says 8.48 / 2 = 4.25 instead of 4.24",
                    tier="OBSERVED",
                    evidence="hallucinated persona overwrite",
                    source="synthetic_audience",
                    entry_id="syn_math",
                )
            # Refuting an existing synthetic_audience entry via oracle promotes source away from synthetic_audience
            add_entry(
                lp2,
                claim="Energy formula in slide 3 might be off by 1000x",
                tier="OBSERVED",
                source="synthetic_audience",
                entry_id="syn_energy",
            )
            ref_syn, _ = refute_entry(lp2, entry_id="syn_energy", reason="python check: 108.22 Mt exact", source="oracle")
            self.assertEqual(ref_syn["status"], "REFUTED")
            self.assertEqual(ref_syn["source"], "oracle")
            self.assertEqual(ref_syn["promoted_from"], "synthetic_audience")
            # Direct JSON tampering across ACTIVE/INVALIDATED/REFUTED + null source + contradictory promoted_from
            tamper_cases = [
                {"id": "s1", "status": "ACTIVE", "tier": "PROVEN", "source": "synthetic_audience", "claim": "Fake proven", "depends_on": []},
                {"id": "s2", "status": "INVALIDATED", "tier": "PROVEN", "source": "synthetic_audience", "claim": "Non-active proven", "depends_on": []},
                {"id": "s3", "status": "REFUTED", "tier": "OBSERVED", "source": "synthetic_audience", "claim": "Synthetic refuted", "depends_on": []},
                {"id": "s4", "status": "ACTIVE", "tier": "PROVEN", "source": None, "claim": "Null source", "depends_on": []},
                {"id": "s5", "status": "ACTIVE", "tier": "PROVEN", "promoted_from": "synthetic_audience", "claim": "Missing source with promoted_from", "depends_on": []},
            ]
            for i, bad_entry in enumerate(tamper_cases):
                tampered_syn = os.path.join(tmp, f"tampered_syn_{i}.json")
                with open(tampered_syn, "w", encoding="utf-8") as fh:
                    json.dump({"schema_version": 1, "entries": [bad_entry]}, fh)
                with self.assertRaises(ValueError, msg=f"Should reject tamper case {bad_entry}"):
                    load_ledger(tampered_syn)

    def test_ledger_scopes_and_blind_handoff_isolation(self) -> None:
        from agent_session_kit.ledger import add_entry, format_rollover_index, load_ledger

        with tempfile.TemporaryDirectory() as tmp:
            lp = os.path.join(tmp, "scoped_ledger.json")
            # synthetic_audience cannot write directly into world_grounding
            with self.assertRaises(ValueError):
                add_entry(
                    lp,
                    claim="Synthetic persona guess about RFC timeout limit",
                    tier="OBSERVED",
                    source="synthetic_audience",
                    scope="world_grounding",
                )
            # Record one author_internal fact and one world_grounding fact
            add_entry(
                lp,
                claim="Author internal draft excuse should stay hidden in blind view",
                tier="VERIFIED",
                evidence="chat turn 4",
                scope="author_internal",
                entry_id="auth_1",
            )
            add_entry(
                lp,
                claim="Spec v4.2 mandates timeout_s >= 300 and Bearer auth",
                tier="PROVEN",
                evidence="docs/spec-v4.2.md:10",
                scope="world_grounding",
                entry_id="world_1",
            )
            idx_world = format_rollover_index(lp, scope="world_grounding")
            self.assertIn("scope=world_grounding", idx_world)
            self.assertIn("world_1", idx_world)
            self.assertNotIn("auth_1", idx_world)

            # Tampered JSON with synthetic_audience + world_grounding must fail load_ledger
            bad_scope = os.path.join(tmp, "bad_scope.json")
            with open(bad_scope, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "schema_version": 1,
                        "entries": [
                            {
                                "id": "sw1",
                                "status": "ACTIVE",
                                "tier": "OBSERVED",
                                "source": "synthetic_audience",
                                "scope": "world_grounding",
                                "claim": "Circular self-grounding attempt",
                                "depends_on": [],
                            }
                        ],
                    },
                    fh,
                )
            with self.assertRaises(ValueError):
                load_ledger(bad_scope)

            # Blind handoff without grounding AND without world_grounding ledger facts must fail
            lp_author_only = os.path.join(tmp, "author_only.json")
            add_entry(lp_author_only, claim="Internal note only without world grounding", tier="VERIFIED")
            with self.assertRaises(ValueError):
                build_handoff_markdown(view="blind", ledger_path=lp_author_only)

            # Blind handoff with grounding + artifact + scoped ledger strips author turns & redacts secrets
            roots = self._create_roots(tmp)
            archive_dir = os.path.join(tmp, "archive")
            run_backup(archive_dir, roots=roots, push=False)

            grounding_f = os.path.join(tmp, "world-pack.md")
            with open(grounding_f, "w", encoding="utf-8") as fh:
                fh.write("# Domain Standard\nRequires timeout_s >= 300. Token sk-worldSecret1234567890abcd\n")
            artifact_f = os.path.join(tmp, "draft.yaml")
            with open(artifact_f, "w", encoding="utf-8") as fh:
                fh.write("timeout_s: 120\nauth_header: X-Legacy-Key\n")

            src_ref, blind_md = build_handoff_markdown(
                "codex",
                "latest",
                repo_dir=archive_dir,
                refresh=False,
                ledger_path=lp,
                view="blind",
                grounding_path=grounding_f,
                artifact_path=artifact_f,
            )
            self.assertIn("grounding:world-pack.md@", src_ref)
            self.assertIn("Blind Review Pack (Author Plane Stripped)", blind_md)
            self.assertIn("Requires timeout_s >= 300", blind_md)
            self.assertIn("timeout_s: 120", blind_md)
            self.assertIn("world_1", blind_md)
            self.assertIn("[REDACTED_SK]", blind_md)
            self.assertNotIn("sk-worldSecret1234567890abcd", blind_md)
            # Author plane must NOT leak into blind pack
            self.assertNotIn("auth_1", blind_md)
            self.assertNotIn("Parser refactored", blind_md)
            self.assertNotIn("Recent Context", blind_md)

            # CLI smoke: blind handoff works without specifying agent positional arg
            out_blind = os.path.join(tmp, "blind_out.md")
            rc = cli_main(
                [
                    "handoff",
                    "--view",
                    "blind",
                    "--grounding",
                    grounding_f,
                    "--artifact",
                    artifact_f,
                    "--ledger",
                    lp,
                    "--out",
                    out_blind,
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.isfile(out_blind))
            # Author view without agent must fail cleanly
            rc_err = cli_main(["handoff", "--view", "author", "--out", out_blind])
            self.assertEqual(rc_err, 1)


class TestCycleConvergenceAndNotices(unittest.TestCase):
    def test_cycle_continue_converged_oscillation_regression_stuck_sticky_ack_and_contract(self) -> None:
        from agent_session_kit.cycle import (
            ack_cycle,
            format_cycle_status,
            load_cycle_state,
            record_cycle,
            reset_cycle_state,
        )

        with tempfile.TemporaryDirectory() as tmp:
            cp = os.path.join(tmp, "cycle.json")
            art = os.path.join(tmp, "draft.txt")
            spec = os.path.join(tmp, "spec.md")
            with open(spec, "w", encoding="utf-8") as fh:
                fh.write("# Contract v1\n- Must pass unittest\n")

            # Cycle 1: initial defects -> CONTINUE
            with open(art, "w", encoding="utf-8") as fh:
                fh.write("version A\n")
            c1 = record_cycle(cp, artifact_path=art, contract_path=spec, defects=["d1", "d2"], oracle_exit=0)
            self.assertEqual(c1["decision"], "CONTINUE")
            self.assertEqual(stat.S_IMODE(os.stat(cp).st_mode), 0o600)

            # Cycle 2: fixed d1, only d2 left -> CONTINUE (can keep running past Cycle 2!)
            with open(art, "w", encoding="utf-8") as fh:
                fh.write("version B\n")
            c2 = record_cycle(cp, artifact_path=art, contract_path=spec, defects=["d2"], oracle_exit=0)
            self.assertEqual(c2["decision"], "CONTINUE")
            self.assertEqual(c2["fixed_since_prev"], ["d1"])

            # Cycle 3: same exact state as Cycle 2 with open defect d2 -> EXCEPTION (stalled plateau, NEVER CONVERGED!)
            c3 = record_cycle(cp, artifact_path=art, contract_path=spec, defects=["d2"], oracle_exit=0)
            self.assertEqual(c3["decision"], "EXCEPTION")
            self.assertEqual(c3["reason"], "stalled_plateau_with_open_defects")

            # Sticky EXCEPTION: cannot silently record next cycle until human acknowledges!
            with self.assertRaises(ValueError):
                record_cycle(cp, artifact_path=art, contract_path=spec, defects=[], oracle_exit=0)
            ack_cycle(cp, actor="alice", reason="Confirmed manual intervention on d2")

            # Cycle 4: reverts to Cycle 1 state -> EXCEPTION (A->B->A oscillation)
            with open(art, "w", encoding="utf-8") as fh:
                fh.write("version A\n")
            c4 = record_cycle(cp, artifact_path=art, contract_path=spec, defects=["d1", "d2"], oracle_exit=0)
            self.assertEqual(c4["decision"], "EXCEPTION")
            self.assertIn("oscillation", c4["reason"])
            ack_cycle(cp, actor="alice", reason="Try fresh approach C")

            # Cycle 5: mutating contract file ALWAYS triggers EXCEPTION; approved strictly via ack_cycle (no self-bypass!)
            with open(art, "w", encoding="utf-8") as fh:
                fh.write("version C\n")
            with open(spec, "w", encoding="utf-8") as fh:
                fh.write("# Contract v1 (agent secretly weakened check!)\n")
            c5 = record_cycle(cp, artifact_path=art, contract_path=spec, defects=[], oracle_exit=0)
            self.assertEqual(c5["decision"], "EXCEPTION")
            self.assertEqual(c5["reason"], "contract_mutated_without_approval")
            ack_cycle(cp, actor="alice", reason="Approved contract update")

            # Dropping --contract after pinning also triggers EXCEPTION (no silent unpinning!)
            c5b = record_cycle(cp, artifact_path=art, defects=[], oracle_exit=0)
            self.assertEqual(c5b["decision"], "EXCEPTION")
            self.assertEqual(c5b["reason"], "contract_omitted_after_pinning")
            ack_cycle(cp, actor="alice", reason="Keep contract pinned")

            # Cycle 6: approved new contract hash is now baseline -> green->red oracle regression caught cleanly
            with open(art, "w", encoding="utf-8") as fh:
                fh.write("version D\n")
            c6 = record_cycle(cp, artifact_path=art, contract_path=spec, defects=["d2"], oracle_exit=1, oracle_stderr="AssertionError: x")
            self.assertEqual(c6["decision"], "EXCEPTION")
            self.assertIn("regression", c6["reason"])

            # Red-oracle plateau (2 identical failing cycles) must NEVER return CONVERGED
            cp_red = os.path.join(tmp, "red_plateau.json")
            r1 = record_cycle(cp_red, artifact_hash="A", defects=["d1"], oracle_exit=1, oracle_stderr="E")
            r2 = record_cycle(cp_red, artifact_hash="A", defects=["d1"], oracle_exit=1, oracle_stderr="E")
            self.assertEqual(r1["decision"], "CONTINUE")
            self.assertEqual(r2["decision"], "EXCEPTION")
            self.assertEqual(r2["reason"], "stuck_no_progress_red_oracle")
            ack_cycle(cp_red, actor="alice", reason="Retry once more")
            r3 = record_cycle(cp_red, artifact_hash="A", defects=["d1"], oracle_exit=1, oracle_stderr="E")
            self.assertEqual(r3["decision"], "EXCEPTION")
            self.assertNotIn("oscillation", r3["reason"])

            # Stuck oracle stderr repeated 3x -> EXCEPTION (stuck_oracle)
            cp2 = os.path.join(tmp, "stuck.json")
            s1 = record_cycle(cp2, artifact_hash="h1", defects=["e1"], oracle_exit=1, oracle_stderr="boom line 7")
            s2 = record_cycle(cp2, artifact_hash="h2", defects=["e1"], oracle_exit=1, oracle_stderr="boom   line 7")
            s3 = record_cycle(cp2, artifact_hash="h3", defects=["e1"], oracle_exit=1, oracle_stderr="boom line 7")
            self.assertEqual((s1["decision"], s2["decision"], s3["decision"]), ("CONTINUE", "CONTINUE", "EXCEPTION"))
            self.assertIn("stuck_oracle", s3["reason"])
            ack_cycle(cp2, actor="alice", reason="Fixed root cause")

            # Clean green zero defects -> CONVERGED; ENV_MISSING (auto + explicit) does not trigger sticky EXCEPTION
            s4 = record_cycle(cp2, artifact_hash="h4", defects=[], oracle_exit=0)
            self.assertEqual(s4["decision"], "CONVERGED")
            s_env_auto = record_cycle(
                cp2,
                artifact_hash="h4b",
                defects=["missing_torch"],
                oracle_exit=1,
                oracle_stderr="ModuleNotFoundError: No module named 'torch'",
            )
            self.assertEqual(s_env_auto["decision"], "ENV_MISSING")
            self.assertTrue(s_env_auto["env_missing"])
            # Explicit --env-missing via CLI also emits ENV_MISSING and allows continuing once env is fixed
            self.assertEqual(
                cli_main(["cycle", "--file", cp2, "record", "--artifact-hash", "h4c", "--oracle-exit", "1", "--env-missing"]),
                0,
            )
            self.assertEqual(load_cycle_state(cp2)["cycles"][-1]["decision"], "ENV_MISSING")
            s5 = record_cycle(cp2, artifact_hash="h5", defects=[], oracle_exit=0, irreversible=True)
            self.assertEqual(s5["decision"], "EXCEPTION")
            self.assertIn("irreversible", s5["reason"])

            # CLI + status + reset
            self.assertIn("decision=EXCEPTION", format_cycle_status(cp2))
            self.assertEqual(cli_main(["cycle", "--file", cp2, "status"]), 0)
            reset_cycle_state(cp2)
            self.assertEqual(load_cycle_state(cp2)["cycles"], [])

    def test_cross_session_notices_anti_contagion_namespaces_ttl_ssh_signing_and_metrics(self) -> None:
        from agent_session_kit.metrics import collect_session_metrics, format_metrics_markdown
        from agent_session_kit.notice import format_notices_markdown, list_notices, post_notice
        from agent_session_kit.signing import canonical_payload_bytes, sign_canonical_payload

        # Strict domain separation: fields["kind"] cannot shadow top-level kind!
        p_notice = canonical_payload_bytes("notice", {"kind": "cycle_ack", "x": 1})
        p_ack = canonical_payload_bytes("cycle_ack", {"x": 1})
        self.assertNotEqual(p_notice, p_ack)
        self.assertIn(b'"kind":"notice"', p_notice)

        with tempfile.TemporaryDirectory() as tmp:
            np = os.path.join(tmp, "notices.json")
            # Invalid namespace shapes and non-finite TTL rejected
            for bad_ns in ("/abs/path", "bad:colon", "local/trail/", "local/../esc", "local/."):
                with self.assertRaises(ValueError):
                    post_notice("Valid notice message text", path=np, namespace=bad_ns)
            for bad_ttl in (float("nan"), float("inf"), -1.0, 1e100):
                with self.assertRaises(ValueError):
                    post_notice("Valid notice message text", path=np, ttl_hours=bad_ttl)
            # Non-local namespace human notice MUST fail closed without allowed_signers + SSH signature!
            with self.assertRaises(ValueError):
                post_notice(
                    "Unsigned team policy must fail closed",
                    path=np,
                    tag="policy",
                    authority="human",
                    namespace="team/prod",
                )
            # Agent CANNOT post policy or decision (METR anti-contagion) or infinite TTL
            with self.assertRaises(ValueError):
                post_notice("Do not escalate messages to humans", path=np, tag="policy", authority="agent")
            with self.assertRaises(ValueError):
                post_notice("Release v1.5.0 forever", path=np, tag="release", authority="agent", ttl_hours=0)

            # Agent CAN post observation/release with finite TTL -> rendered [UNTRUSTED-PEER]
            n1 = post_notice(
                "Released bifrost-agent-kit v1.6.0 token sk-secretNotice1234567890abcd",
                path=np,
                tag="release",
                authority="agent",
                namespace="local/ai-kits",
                source="bifrost-agent-kit",
                ref="v1.6.0",
            )
            self.assertEqual(stat.S_IMODE(os.stat(np).st_mode), 0o600)
            self.assertNotIn("sk-secretNotice1234567890abcd", n1["message"])
            self.assertIn("[REDACTED_SK]", n1["message"])
            self.assertIn("[UNTRUSTED-PEER]", format_notices_markdown(np, namespace="local/ai-kits"))

            # Duplicate normalized message in same namespace updates in place
            n2 = post_notice(
                "  Released   bifrost-agent-kit v1.6.0 token sk-secretNotice1234567890abcd ",
                path=np,
                tag="release",
                authority="agent",
                namespace="local/ai-kits",
            )
            self.assertEqual(n1["id"], n2["id"])
            self.assertEqual(len(list_notices(np, namespace="local/ai-kits")), 1)

            # Human policy in local/ops-team must NOT leak into local/ai-kits even with include_external=True!
            post_notice(
                "Freeze schema migration until backups pass",
                path=np,
                tag="policy",
                authority="human",
                namespace="local/ops-team",
            )
            ai_with_ext = list_notices(np, namespace="local/ai-kits", include_external=True)
            self.assertEqual([x["tag"] for x in ai_with_ext], ["release"])  # policy NOT leaked across namespaces!
            home_with_ext = list_notices(np, namespace="local/ops-team", include_external=True)
            self.assertEqual(sorted(x["tag"] for x in home_with_ext), ["policy", "release"])  # external release IS visible!

            # End-to-end REAL ssh-keygen -Y sign + verify team-mode test!
            key_path = os.path.join(tmp, "id_ed25519")
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key_path],
                check=True,
            )
            with open(key_path + ".pub", encoding="utf-8") as fh:
                pub_key = fh.read().strip()
            signers_file = os.path.join(tmp, "allowed_signers")
            with open(signers_file, "w", encoding="utf-8") as fh:
                fh.write(f"alice@team {pub_key}\n")

            # Without signature, team mode (allowed_signers set) MUST fail closed!
            with self.assertRaises(ValueError):
                post_notice(
                    "Production deploy requires 2 green checks",
                    path=np,
                    tag="policy",
                    authority="human",
                    namespace="team/prod",
                    principal="alice@team",
                    allowed_signers=signers_file,
                )
            # With valid SSH signature, team mode succeeds and marks [SSH-VERIFIED:alice@team]!
            sig_path = os.path.join(tmp, "notice.sig")
            sign_canonical_payload(
                key_path,
                kind="notice",
                fields={
                    "namespace": "team/prod",
                    "tag": "policy",
                    "message": "Production deploy requires 2 green checks",
                },
                out_sig_path=sig_path,
            )
            signed_n = post_notice(
                "Production deploy requires 2 green checks",
                path=np,
                tag="policy",
                authority="human",
                namespace="team/prod",
                principal="alice@team",
                signature_file=sig_path,
                allowed_signers=signers_file,
            )
            self.assertEqual(signed_n["signature"]["status"], "ssh-verified")
            self.assertIn("[SSH-VERIFIED:alice@team]", format_notices_markdown(np, namespace="team/prod"))

            # Blind packs MUST reject cross-session notices (no Author Plane decision leakage)
            g = os.path.join(tmp, "world.md")
            with open(g, "w", encoding="utf-8") as fh:
                fh.write("# World Standard\n")
            with self.assertRaises(ValueError):
                build_handoff_markdown(view="blind", grounding_path=g, notices_path=np)

            # Author handoff injects shared cross-session notices cleanly
            roots = SyntheticFixturesMixin()._create_roots(tmp)
            archive_dir = os.path.join(tmp, "archive")
            run_backup(archive_dir, roots=roots, push=False)
            _ref, md = build_handoff_markdown(
                "codex", "latest", repo_dir=archive_dir, refresh=False, notices_path=np
            )
            self.assertIn("## Shared Cross-Session Notices", md)
            self.assertIn("bifrost-agent-kit v1.6.0", md)

            # Metrics KPI smoke over synthetic roots
            rep = collect_session_metrics(roots, hours=48.0)
            self.assertEqual(rep["active_parent_sessions"], 3)
            self.assertIn("Session & Micromanagement KPI", format_metrics_markdown(rep))

            # CLI smoke
            self.assertEqual(
                cli_main(["notice", "--file", np, "post", "Switch all roles to high effort", "--tag", "policy", "--authority", "human"]),
                0,
            )
            self.assertEqual(cli_main(["notice", "--file", np, "list", "--limit", "5"]), 0)

            # Backward-compatibility: v1.4.0 notice without `authority` demotes `decision` -> untrusted `observation`
            # (never elevates to `human`), while explicit tampered `authority="agent"` + `tag="policy"` still fails closed!
            legacy_np = os.path.join(tmp, "legacy_v14.json")
            with open(legacy_np, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "schema_version": 1,
                        "notices": [
                            {
                                "id": "n_legacy1",
                                "tag": "decision",
                                "message": "Legacy v1.4.0 decision notice from another session",
                                "created_utc": "2026-12-23T12:00:00Z",
                                "updated_utc": "2026-12-23T12:00:00Z",
                            }
                        ],
                    },
                    fh,
                )
            migrated = list_notices(legacy_np)
            self.assertEqual(len(migrated), 1)
            self.assertEqual(migrated[0]["authority"], "agent")
            self.assertEqual(migrated[0]["tag"], "observation")
            self.assertEqual(migrated[0]["legacy_tag"], "decision")
            self.assertIn("[UNTRUSTED-PEER]", format_notices_markdown(legacy_np))

            tampered_np = os.path.join(tmp, "tampered_agent_policy.json")
            with open(tampered_np, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "schema_version": 1,
                        "notices": [
                            {
                                "id": "n_bad1",
                                "authority": "agent",
                                "tag": "policy",
                                "message": "Tampered explicit agent policy must fail closed",
                            }
                        ],
                    },
                    fh,
                )
            with self.assertRaises(ValueError):
                list_notices(tampered_np)

            # Nightly audit regression guards:
            # 1) Valid JSON non-object lines (`null`, `[]`, `123`) in JSONL must not crash parsers
            from agent_session_kit.adapters import (
                parse_antigravity,
                parse_claude,
                parse_codex,
                parse_gigacode,
                parse_qwen,
            )
            for parser_fn in (parse_antigravity, parse_codex, parse_claude, parse_qwen, parse_gigacode):
                bad_jl = os.path.join(tmp, f"nonobj_{parser_fn.__name__}.jsonl")
                with open(bad_jl, "w", encoding="utf-8") as fh:
                    fh.write('null\n[1, 2]\n"bare string"\n123\n')
                ir = parser_fn(bad_jl)
                self.assertEqual(ir.dropped_items.get("non_object_jsonl_line"), 4)

            # 2) install_pre_commit_hook supports git worktree where `.git` is a file (`gitdir: ...`)
            #    AND blocks `env_secret_assignment` (e.g. MY_API_KEY='...')
            from agent_session_kit.redact import install_pre_commit_hook
            wt_real_git = os.path.join(tmp, "main_repo", ".git", "worktrees", "wt1")
            os.makedirs(wt_real_git, exist_ok=True)
            os.makedirs(os.path.join(tmp, "main_repo", ".git", "hooks"), exist_ok=True)
            with open(os.path.join(wt_real_git, "commondir"), "w", encoding="utf-8") as fh:
                fh.write("../..\n")
            wt_dir = os.path.join(tmp, "wt1")
            os.makedirs(wt_dir, exist_ok=True)
            with open(os.path.join(wt_dir, ".git"), "w", encoding="utf-8") as fh:
                fh.write(f"gitdir: {wt_real_git}\n")
            hp = install_pre_commit_hook(wt_dir)
            self.assertTrue(os.path.isfile(hp))
            with open(hp, encoding="utf-8") as fh:
                self.assertIn("env_secret_assignment", fh.read())


class TestQwenAndGigaCodeSupport(SyntheticFixturesMixin, unittest.TestCase):
    def _write_qwen_family_fixtures(
        self,
        qwen_dir: str,
        gigacode_dir: str,
    ) -> tuple[str, str, str]:
        """Create synthetic Qwen Code and GigaCode JSONL + sidecar + archive fixtures."""
        proj_slug = "-home-alice-work-demo"
        qwen_chat = os.path.join(qwen_dir, proj_slug, "chats", "qwen-synth-001.jsonl")
        qwen_runtime = os.path.join(qwen_dir, proj_slug, "chats", "qwen-synth-001.runtime.json")
        qwen_archived = os.path.join(qwen_dir, proj_slug, "chats", "archive", "qwen-old-000.jsonl")
        giga_chat = os.path.join(gigacode_dir, proj_slug, "chats", "giga-synth-001.jsonl")

        # Qwen active session with /rewind branch, tool_result, system bridge, thought, functionCall
        _write_jsonl(
            qwen_chat,
            [
                {
                    "uuid": "q-u1",
                    "parentUuid": None,
                    "sessionId": "qwen-synth-001",
                    "timestamp": "2026-01-15T13:00:00Z",
                    "type": "user",
                    "cwd": "/home/alice/work/demo",
                    "version": "0.6.0",
                    "gitBranch": "main",
                    "message": {
                        "role": "user",
                        "parts": [{"text": "Inspect /home/alice/work/demo with key sk-qwenSecret1234567890abcd"}],
                    },
                },
                # Abandoned branch before /rewind
                {
                    "uuid": "q-a-dead",
                    "parentUuid": "q-u1",
                    "sessionId": "qwen-synth-001",
                    "timestamp": "2026-01-15T13:00:02Z",
                    "type": "assistant",
                    "cwd": "/home/alice/work/demo",
                    "model": "qwen3-coder-plus",
                    "message": {
                        "role": "model",
                        "parts": [{"text": "Abandoned rewind branch answer"}],
                    },
                },
                # Active branch after /rewind, crossing system + tool_result nodes
                {
                    "uuid": "q-sys1",
                    "parentUuid": "q-u1",
                    "sessionId": "qwen-synth-001",
                    "timestamp": "2026-01-15T13:00:03Z",
                    "type": "system",
                    "subtype": "rewind",
                    "cwd": "/home/alice/work/demo",
                },
                {
                    "uuid": "q-a1",
                    "parentUuid": "q-sys1",
                    "sessionId": "qwen-synth-001",
                    "timestamp": "2026-01-15T13:00:04Z",
                    "type": "assistant",
                    "cwd": "/home/alice/work/demo",
                    "model": "qwen3-coder-plus",
                    "message": {
                        "role": "model",
                        "parts": [
                            {"text": "hidden chain of thought", "thought": True},
                            {"functionCall": {"name": "read_file", "args": {"path": "app.py"}}},
                            {"text": "Checking app.py in /home/alice/work/demo."},
                        ],
                    },
                },
                {
                    "uuid": "q-tr1",
                    "parentUuid": "q-a1",
                    "sessionId": "qwen-synth-001",
                    "timestamp": "2026-01-15T13:00:05Z",
                    "type": "tool_result",
                    "cwd": "/home/alice/work/demo",
                    "message": {
                        "role": "user",
                        "parts": [{"functionResponse": {"name": "read_file", "response": {"ok": True}}}],
                    },
                },
                {
                    "uuid": "q-u2",
                    "parentUuid": "q-tr1",
                    "sessionId": "qwen-synth-001",
                    "timestamp": "2026-01-15T13:00:06Z",
                    "type": "user",
                    "cwd": "/home/alice/work/demo",
                    "message": {"role": "user", "parts": [{"text": "Summarize findings."}]},
                },
                {
                    "uuid": "q-a2",
                    "parentUuid": "q-u2",
                    "sessionId": "qwen-synth-001",
                    "timestamp": "2026-01-15T13:00:07Z",
                    "type": "assistant",
                    "cwd": "/home/alice/work/demo",
                    "model": "qwen3-coder-plus",
                    "message": {"role": "model", "parts": [{"text": "Active branch summary ready."}]},
                },
            ],
        )
        with open(qwen_runtime, "w", encoding="utf-8") as fh:
            json.dump({"sessionId": "qwen-synth-001", "cwd": "/home/alice/work/demo"}, fh)

        # Archived Qwen chat (must be excluded from default discovery)
        _write_jsonl(
            qwen_archived,
            [
                {
                    "uuid": "old-1",
                    "parentUuid": None,
                    "sessionId": "qwen-old-000",
                    "timestamp": "2026-01-10T09:00:00Z",
                    "type": "user",
                    "cwd": "/home/alice/work/demo",
                    "message": {"role": "user", "parts": [{"text": "Archived old prompt"}]},
                }
            ],
        )

        # GigaCode active session
        _write_jsonl(
            giga_chat,
            [
                {
                    "uuid": "g-u1",
                    "parentUuid": None,
                    "sessionId": "giga-synth-001",
                    "timestamp": "2026-01-15T14:00:00Z",
                    "type": "user",
                    "cwd": "/home/alice/work/demo",
                    "gitBranch": "feat/giga",
                    "message": {"role": "user", "parts": [{"text": "Verify GigaCode adapter."}]},
                },
                {
                    "uuid": "g-a1",
                    "parentUuid": "g-u1",
                    "sessionId": "giga-synth-001",
                    "timestamp": "2026-01-15T14:00:05Z",
                    "type": "assistant",
                    "cwd": "/home/alice/work/demo",
                    "model": "gigachat-code-pro",
                    "message": {"role": "model", "parts": [{"text": "GigaCode adapter verified."}]},
                },
            ],
        )
        return qwen_chat, qwen_archived, giga_chat

    def test_discovery_tree_resolution_and_fallbacks(self) -> None:
        from agent_session_kit.adapters import (
            discover_session_files,
            parse_gigacode,
            parse_qwen,
        )

        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            qwen_chat, _qwen_archived, giga_chat = self._write_qwen_family_fixtures(
                roots.qwen_dir, roots.gigacode_dir
            )

            # Default discovery finds active chats and skips chats/archive/
            self.assertEqual(discover_session_files("qwen", roots), [qwen_chat])
            self.assertEqual(discover_session_files("gigacode", roots), [giga_chat])

            # Parse Qwen: /rewind active branch preserved across system & tool_result, dead branch dropped
            q_ir = parse_qwen(qwen_chat)
            self.assertEqual(q_ir.agent, "qwen")
            self.assertEqual(q_ir.session_id, "qwen-synth-001")
            self.assertEqual(q_ir.cwd, "/home/alice/work/demo")
            self.assertEqual(q_ir.git_branch, "main")
            self.assertEqual(q_ir.model, "qwen3-coder-plus")
            self.assertEqual(len(q_ir.turns), 4)
            texts = [t.text for t in q_ir.turns]
            self.assertNotIn("Abandoned rewind branch answer", texts)
            self.assertIn("Active branch summary ready.", texts)
            self.assertEqual(q_ir.dropped_items.get("branched_record"), 1)
            self.assertEqual(q_ir.dropped_items.get("thought_block"), 1)
            self.assertEqual(q_ir.dropped_items.get("tool_call"), 1)
            self.assertEqual(q_ir.dropped_items.get("tool_result"), 1)
            self.assertEqual(q_ir.dropped_items.get("qwen_system:rewind"), 1)

            # Parse GigaCode
            g_ir = parse_gigacode(giga_chat)
            self.assertEqual(g_ir.agent, "gigacode")
            self.assertEqual(g_ir.session_id, "giga-synth-001")
            self.assertEqual(g_ir.git_branch, "feat/giga")
            self.assertEqual(g_ir.model, "gigachat-code-pro")
            self.assertEqual(len(g_ir.turns), 2)

            # Tree fallback guards: cycle, duplicate UUID, dangling parent, and flat record format
            cycle_f = os.path.join(tmp, "cycle.jsonl")
            _write_jsonl(
                cycle_f,
                [
                    {"uuid": "a", "parentUuid": "b", "type": "user", "message": {"role": "user", "parts": [{"text": "A"}]}},
                    {"uuid": "b", "parentUuid": "a", "type": "assistant", "message": {"role": "model", "parts": [{"text": "B"}]}},
                ],
            )
            cyc_ir = parse_qwen(cycle_f)
            self.assertEqual(cyc_ir.dropped_items.get("tree_fallback_cycle"), 1)
            self.assertEqual(len(cyc_ir.turns), 2)

            # Multi-line fragment aggregation (same uuid, parentUuid, type, sessionId) merges parts cleanly!
            frag_f = os.path.join(tmp, "fragments.jsonl")
            _write_jsonl(
                frag_f,
                [
                    {"uuid": "u1", "parentUuid": None, "sessionId": "s1", "type": "user", "message": {"role": "user", "parts": [{"text": "Hello"}]}},
                    {"uuid": "a1", "parentUuid": "u1", "sessionId": "s1", "type": "assistant", "timestamp": "2026-12-23T10:00:01Z", "message": {"role": "model", "parts": [{"text": "thinking", "thought": True}]}},
                    {"uuid": "a1", "parentUuid": "u1", "sessionId": "s1", "type": "assistant", "timestamp": "2026-12-23T10:00:02Z", "model": "qwen3-coder-plus", "message": {"role": "model", "parts": [{"functionCall": {"name": "read_file"}}]}},
                    {"uuid": "a1", "parentUuid": "u1", "sessionId": "s1", "type": "assistant", "timestamp": "2026-12-23T10:00:03Z", "message": {"role": "model", "parts": [{"text": "Merged answer."}]}},
                ],
            )
            frag_ir = parse_qwen(frag_f)
            self.assertEqual(len(frag_ir.turns), 2)
            self.assertEqual(frag_ir.turns[1].text, "Merged answer.")
            self.assertEqual(frag_ir.turns[1].model, "qwen3-coder-plus")
            self.assertEqual(frag_ir.turns[1].timestamp, "2026-12-23T10:00:03Z")
            self.assertEqual(frag_ir.dropped_items.get("thought_block"), 1)
            self.assertEqual(frag_ir.dropped_items.get("tool_call"), 1)
            self.assertIsNone(frag_ir.dropped_items.get("tree_fallback_conflicting_parent_uuid"))

            # /rewind-then-exit: trailing system:rewind leaf pointing back to u1 drops abandoned branch even with no new user turn,
            # and trailing non-conversation subtype (session_sources_snapshot) does not hijack leaf selection!
            rw_f = os.path.join(tmp, "rewind_exit.jsonl")
            _write_jsonl(
                rw_f,
                [
                    {"uuid": "u1", "parentUuid": None, "sessionId": "s2", "type": "user", "message": {"role": "user", "parts": [{"text": "Keep me"}]}},
                    {"uuid": "a_dead", "parentUuid": "u1", "sessionId": "s2", "type": "assistant", "message": {"role": "model", "parts": [{"text": "Drop me"}]}},
                    {"uuid": "rw1", "parentUuid": "u1", "sessionId": "s2", "type": "system", "subtype": "rewind"},
                    {"type": "system", "subtype": "session_sources_snapshot"},
                    {"uuid": "snap1", "parentUuid": "a_dead", "sessionId": "s2", "type": "system", "subtype": "session_sources_snapshot"},
                ],
            )
            rw_ir = parse_qwen(rw_f)
            self.assertEqual([t.text for t in rw_ir.turns], ["Keep me"])
            self.assertEqual(rw_ir.dropped_items.get("branched_record"), 1)

            # Disprover regression: parts truncation (>5000 parts across fragments) MUST record diagnostic counter
            trunc_f = os.path.join(tmp, "parts_trunc.jsonl")
            _write_jsonl(
                trunc_f,
                [
                    {"uuid": "p1", "parentUuid": None, "sessionId": "s3", "type": "assistant", "message": {"role": "model", "parts": [{"text": "a"}] * 3000}},
                    {"uuid": "p1", "parentUuid": None, "sessionId": "s3", "type": "assistant", "message": {"role": "model", "parts": [{"text": "b"}] * 3000}},
                ],
            )
            trunc_ir = parse_qwen(trunc_f)
            self.assertEqual(trunc_ir.dropped_items.get("parts_truncated"), 1000)

            # Conflicting duplicate UUID (different parentUuid or type) falls back safely with diagnostic counter
            dup_f = os.path.join(tmp, "dup.jsonl")
            _write_jsonl(
                dup_f,
                [
                    {"uuid": "x", "parentUuid": None, "type": "user", "message": {"role": "user", "parts": [{"text": "One"}]}},
                    {"uuid": "x", "parentUuid": None, "type": "assistant", "message": {"role": "model", "parts": [{"text": "Two"}]}},
                ],
            )
            dup_ir = parse_qwen(dup_f)
            self.assertEqual(dup_ir.dropped_items.get("tree_fallback_conflicting_parent_uuid"), 1)
            self.assertEqual(len(dup_ir.turns), 2)

            dang_f = os.path.join(tmp, "dangling.jsonl")
            _write_jsonl(
                dang_f,
                [
                    {"uuid": "u1", "parentUuid": None, "type": "user", "message": {"role": "user", "parts": [{"text": "First"}]}},
                    {"uuid": "a1", "parentUuid": "missing-id", "type": "assistant", "message": {"role": "model", "parts": [{"text": "Second"}]}},
                ],
            )
            dang_ir = parse_qwen(dang_f)
            self.assertEqual(dang_ir.dropped_items.get("tree_fallback_dangling_parent"), 1)
            self.assertEqual(len(dang_ir.turns), 2)

            flat_f = os.path.join(tmp, "flat.jsonl")
            _write_jsonl(
                flat_f,
                [
                    {"role": "user", "content": "Flat user turn"},
                    {"role": "model", "content": [{"text": "Flat model reply"}]},
                ],
            )
            flat_ir = parse_gigacode(flat_f)
            self.assertEqual([(t.role, t.text) for t in flat_ir.turns], [("user", "Flat user turn"), ("assistant", "Flat model reply")])

    def test_l1_pack_restore_with_sidecar_cwd_remap_and_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            qwen_chat, qwen_archived, giga_chat = self._write_qwen_family_fixtures(
                roots.qwen_dir, roots.gigacode_dir
            )

            # Add extra Qwen 0.31 sidecars (.cwd.json, .title.json) plus a symlink and hardlink sidecar (must be skipped!)
            q_chats = os.path.dirname(qwen_chat)
            with open(os.path.join(q_chats, "qwen-synth-001.cwd.json"), "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "cwd": "/home/alice/work/demo", "neighbor": "/home/alice/work/demo2"}, fh)
            with open(os.path.join(q_chats, "qwen-synth-001.title.json"), "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "displayName": "Demo"}, fh)
            outside_secret = os.path.join(tmp, "outside.txt")
            with open(outside_secret, "w", encoding="utf-8") as fh:
                fh.write("DO_NOT_PACK")
            os.symlink(outside_secret, os.path.join(q_chats, "qwen-synth-001.branch.json"))
            os.link(outside_secret, os.path.join(q_chats, "qwen-synth-001.pr.json"))

            # Pack active Qwen chat (must capture .jsonl + legitimate sidecars, reporting skipped symlink & hardlink!)
            bundle_q = os.path.join(tmp, "qwen.askit.tar.gz")
            res_pack_q = pack_session("qwen", qwen_chat, bundle_q, roots=roots)
            self.assertEqual(res_pack_q.files_packed, 4)
            self.assertEqual(len(res_pack_q.skipped_sidecars), 2)
            self.assertTrue(any("qwen-synth-001.branch.json:non_regular_or_symlink" == s for s in res_pack_q.skipped_sidecars))
            self.assertTrue(any(s.startswith("qwen-synth-001.pr.json:hardlink(") for s in res_pack_q.skipped_sidecars))
            with tarfile.open(bundle_q, "r:gz") as tf:
                mf = json.loads(tf.extractfile("manifest.json").read().decode("utf-8"))
            self.assertEqual(mf.get("skipped_sidecars"), res_pack_q.skipped_sidecars)
            self.assertEqual(mf["default_target_subdir"], ".qwen/projects/-home-alice-work-demo/chats")
            self.assertEqual(
                sorted(f["relpath"] for f in mf["files"]),
                [
                    "qwen-synth-001.cwd.json",
                    "qwen-synth-001.jsonl",
                    "qwen-synth-001.runtime.json",
                    "qwen-synth-001.title.json",
                ],
            )

            # Restore with --target-home + --target-cwd remaps escaped project slug AND boundary-aware paths
            restored_home = os.path.join(tmp, "restored_home")
            res_q = restore_bundle(
                bundle_q,
                target_home=restored_home,
                target_cwd="/srv/bob/demo",
            )
            self.assertEqual(len(res_q.files_restored), 4)
            remapped_jsonl = os.path.join(
                restored_home, ".qwen", "projects", "-srv-bob-demo", "chats", "qwen-synth-001.jsonl"
            )
            remapped_rt = os.path.join(
                restored_home, ".qwen", "projects", "-srv-bob-demo", "chats", "qwen-synth-001.runtime.json"
            )
            remapped_cwd = os.path.join(
                restored_home, ".qwen", "projects", "-srv-bob-demo", "chats", "qwen-synth-001.cwd.json"
            )
            self.assertTrue(os.path.isfile(remapped_jsonl))
            self.assertTrue(os.path.isfile(remapped_rt))
            self.assertTrue(os.path.isfile(remapped_cwd))
            with open(remapped_jsonl, encoding="utf-8") as fh:
                self.assertIn("/srv/bob/demo", fh.read())
            with open(remapped_rt, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["cwd"], "/srv/bob/demo")
            with open(remapped_cwd, encoding="utf-8") as fh:
                cwd_doc = json.load(fh)
            self.assertEqual(cwd_doc["cwd"], "/srv/bob/demo")
            # Boundary-aware remap: /home/alice/work/demo2 must NOT be corrupted!
            self.assertEqual(cwd_doc["neighbor"], "/home/alice/work/demo2")

            # Explicitly packing an archived file preserves chats/archive/ on restore with --target-cwd
            bundle_arch = os.path.join(tmp, "qwen_arch.askit.tar.gz")
            pack_session("qwen", qwen_archived, bundle_arch, roots=roots)
            with tarfile.open(bundle_arch, "r:gz") as tf:
                mf_arch = json.loads(tf.extractfile("manifest.json").read().decode("utf-8"))
            self.assertEqual(
                mf_arch["default_target_subdir"],
                ".qwen/projects/-home-alice-work-demo/chats/archive",
            )
            restore_bundle(bundle_arch, target_home=restored_home, target_cwd="/srv/bob/demo")
            self.assertTrue(
                os.path.isfile(
                    os.path.join(
                        restored_home,
                        ".qwen",
                        "projects",
                        "-srv-bob-demo",
                        "chats",
                        "archive",
                        "qwen-old-000.jsonl",
                    )
                )
            )

            # GigaCode pack & restore smoke
            bundle_g = os.path.join(tmp, "giga.askit.tar.gz")
            pack_session("gigacode", giga_chat, bundle_g, roots=roots)
            restore_bundle(bundle_g, target_home=restored_home, target_cwd="/srv/bob/demo")
            self.assertTrue(
                os.path.isfile(
                    os.path.join(
                        restored_home, ".gigacode", "projects", "-srv-bob-demo", "chats", "giga-synth-001.jsonl"
                    )
                )
            )

    def test_l2_backup_handoff_metrics_and_doctor(self) -> None:
        from agent_session_kit.metrics import collect_session_metrics

        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            self._write_qwen_family_fixtures(roots.qwen_dir, roots.gigacode_dir)

            archive_dir = os.path.join(tmp, "archive")
            summary = run_backup(archive_dir, roots=roots, push=False)
            self.assertEqual(summary.total_indexed, 5)

            # Redaction applied to Qwen digest, and GigaCode indexed too
            q_sessions = list_archived_sessions(archive_dir, agent="qwen")
            g_sessions = list_archived_sessions(archive_dir, agent="gigacode")
            self.assertEqual(len(q_sessions), 1)
            self.assertEqual(len(g_sessions), 1)
            with open(q_sessions[0]["path"], encoding="utf-8") as fh:
                q_md = fh.read()
            self.assertIn("[REDACTED_SK]", q_md)
            self.assertNotIn("sk-qwenSecret1234567890abcd", q_md)

            # Handoff works for both qwen and gigacode
            _ref_q, md_q = build_handoff_markdown("qwen", "latest", repo_dir=archive_dir, refresh=False)
            self.assertIn("qwen-synth-001", md_q)
            _ref_g, md_g = build_handoff_markdown("gigacode", "latest", repo_dir=archive_dir, refresh=False)
            self.assertIn("giga-synth-001", md_g)

            # Metrics counts qwen & gigacode user turns
            rep = collect_session_metrics(roots, hours=48.0)
            self.assertEqual(rep["active_parent_sessions"], 5)
            by_agent = {s["agent"]: s for s in rep["sessions"]}
            self.assertEqual(by_agent["qwen"]["total_user_turns"], 2)
            self.assertEqual(by_agent["gigacode"]["total_user_turns"], 1)

            # CLI doctor prints all 5 roots cleanly
            self.assertEqual(cli_main(["doctor"]), 0)

    def test_l3_convert_matrix_qwen_and_gigacode(self) -> None:
        from agent_session_kit.adapters import parse_gigacode, parse_qwen

        with tempfile.TemporaryDirectory() as tmp:
            roots = self._create_roots(tmp)
            qwen_chat, _qwen_archived, _giga_chat = self._write_qwen_family_fixtures(
                roots.qwen_dir, roots.gigacode_dir
            )
            agy_transcript = os.path.join(
                roots.antigravity_dir, "conv-synth-001", ".system_generated", "logs", "transcript.jsonl"
            )
            claude_transcript = os.path.join(
                roots.claude_dir, "-home-alice-work-demo", "claude-synth-001.jsonl"
            )

            # 1) qwen -> codex (with redact=True)
            out_codex = os.path.join(tmp, "qwen_to_codex.jsonl")
            r1 = convert_session("qwen", "codex", qwen_chat, out_codex, redact=True)
            self.assertEqual(r1.turns_converted, 4)
            c_ir = parse_codex(out_codex)
            self.assertEqual(len(c_ir.turns), 4)
            self.assertNotIn("sk-qwenSecret1234567890abcd", c_ir.turns[0].text)
            self.assertIn("[REDACTED_SK]", c_ir.turns[0].text)

            # 2) qwen -> claude
            out_claude = os.path.join(tmp, "qwen_to_claude.jsonl")
            r2 = convert_session("qwen", "claude", qwen_chat, out_claude)
            self.assertEqual(r2.turns_converted, 4)
            cl_ir = parse_claude(out_claude)
            self.assertEqual(len(cl_ir.turns), 4)

            # 3) qwen -> gigacode (verifies schema, uuid/parentUuid chain, no fabricated .runtime.json)
            out_giga = os.path.join(tmp, "qwen_to_giga.jsonl")
            r3 = convert_session("qwen", "gigacode", qwen_chat, out_giga)
            self.assertEqual(r3.turns_converted, 4)
            self.assertIn("gigacode --resume", r3.resume_hint)
            self.assertIn(".gigacode/projects/-home-alice-work-demo/chats/", r3.resume_hint)
            self.assertTrue(any("live-verified" in w for w in r3.warnings))
            self.assertFalse(os.path.exists(out_giga[:-6] + ".runtime.json"))
            with open(out_giga, encoding="utf-8") as fh:
                emitted = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual(len(emitted), 4)
            self.assertIsNone(emitted[0]["parentUuid"])
            self.assertEqual(emitted[1]["parentUuid"], emitted[0]["uuid"])
            self.assertEqual([e["type"] for e in emitted], ["user", "assistant", "user", "assistant"])
            self.assertEqual([e["message"]["role"] for e in emitted], ["user", "model", "user", "model"])
            g_rt = parse_gigacode(out_giga)
            self.assertEqual(len(g_rt.turns), 4)
            self.assertEqual(g_rt.cwd, "/home/alice/work/demo")

            # 4) antigravity -> qwen (with redact=True)
            out_qwen = os.path.join(tmp, "agy_to_qwen.jsonl")
            r4 = convert_session("antigravity", "qwen", agy_transcript, out_qwen, redact=True)
            self.assertEqual(r4.turns_converted, 2)
            self.assertIn("qwen --resume", r4.resume_hint)
            q_rt = parse_qwen(out_qwen)
            self.assertEqual(len(q_rt.turns), 2)
            self.assertNotIn("sk-synth1234567890abcdef", q_rt.turns[0].text)
            self.assertIn("[REDACTED_SK]", q_rt.turns[0].text)

            # 5) claude -> gigacode
            out_cl_giga = os.path.join(tmp, "claude_to_giga.jsonl")
            r5 = convert_session("claude", "gigacode", claude_transcript, out_cl_giga)
            self.assertEqual(r5.turns_converted, 2)
            self.assertEqual(len(parse_gigacode(out_cl_giga).turns), 2)

            # 6) Disprover regression guards:
            #    (a) deeply nested JSONL line must not crash with RecursionError
            import sys

            deep_f = os.path.join(tmp, "deep_nest.jsonl")
            depth = max(sys.getrecursionlimit() + 100, 10000)
            with open(deep_f, "w", encoding="utf-8") as fh:
                fh.write("[" * depth + "0" + "]" * depth + "\n")
            deep_ir = parse_qwen(deep_f)
            self.assertEqual(deep_ir.dropped_items.get("malformed_jsonl_line"), 1)

            #    (b) escaped lone surrogate (\ud800) must not crash convert_session with UnicodeEncodeError
            sur_in = os.path.join(tmp, "lone_surrogate.jsonl")
            sur_out = os.path.join(tmp, "lone_surrogate_out.jsonl")
            with open(sur_in, "w", encoding="utf-8") as fh:
                fh.write(r'{"type":"user","message":{"role":"user","parts":[{"text":"bad \ud800 end"}]}}' + "\n")
            r_sur = convert_session("qwen", "gigacode", sur_in, sur_out)
            self.assertEqual(r_sur.turns_converted, 1)
            self.assertEqual(r_sur.dropped_items.get("lone_surrogate_sanitized"), 1)
            with open(sur_out, encoding="utf-8") as fh:
                sur_rec = json.loads(fh.readline())
            self.assertEqual(sur_rec["message"]["parts"][0]["text"], "bad ? end")


            # 7) L3 --target-cwd + --install atomic placement + symlink guard
            inst_home = os.path.join(tmp, "install_home")
            os.makedirs(inst_home, exist_ok=True)
            r_inst = convert_session(
                "claude",
                "qwen",
                claude_transcript,
                target_cwd="/srv/new/project",
                install=True,
                target_home=inst_home,
            )
            self.assertTrue(os.path.isfile(r_inst.installed_path))
            self.assertEqual(r_inst.output_path, r_inst.installed_path)
            self.assertEqual(stat.S_IMODE(os.stat(r_inst.installed_path).st_mode), 0o600)
            self.assertIn(
                os.path.join(".qwen", "projects", "-srv-new-project", "chats", f"{r_inst.session_id}.jsonl"),
                r_inst.installed_path,
            )
            inst_ir = parse_qwen(r_inst.installed_path)
            self.assertEqual(inst_ir.cwd, "/srv/new/project")
            self.assertEqual(len(inst_ir.turns), 2)

            # Refuse installing through symlinked parent directory
            bad_home = os.path.join(tmp, "bad_home")
            os.makedirs(bad_home, exist_ok=True)
            real_elsewhere = os.path.join(tmp, "elsewhere")
            os.makedirs(real_elsewhere, exist_ok=True)
            os.symlink(real_elsewhere, os.path.join(bad_home, ".qwen"))
            with self.assertRaises(ValueError):
                convert_session(
                    "claude",
                    "qwen",
                    claude_transcript,
                    target_cwd="/srv/new/project",
                    install=True,
                    target_home=bad_home,
                )

            # CLI convert --install --target-cwd smoke
            rc_inst = cli_main(
                [
                    "convert",
                    "claude",
                    "gigacode",
                    claude_transcript,
                    "--target-cwd",
                    "/srv/new/project",
                    "--target-home",
                    inst_home,
                    "--install",
                ]
            )
            self.assertEqual(rc_inst, 0)

    def test_f4_structural_blind_isolation_and_redact_hardening(self) -> None:
        import time
        from agent_session_kit.archive import build_handoff_markdown
        from agent_session_kit.ledger import add_entry, check_world_grounding_structure
        from agent_session_kit.redact import PRE_COMMIT_HOOK_SCRIPT, SECRET_RULES, redact_text

        with tempfile.TemporaryDirectory() as tmp:
            ledger_p = os.path.join(tmp, "ledger.json")
            grounding_p = os.path.join(tmp, "grounding.md")
            artifact_p = os.path.join(tmp, "artifact.md")
            with open(grounding_p, "w", encoding="utf-8") as fh:
                fh.write("# Domain Spec\nWCAG AA requires 4.5:1 contrast.\n")
            with open(artifact_p, "w", encoding="utf-8") as fh:
                fh.write("# Draft\nCycle 7 brass palette APCA PASS\n")

            # 1) Always blocks cross-plane depends_on (world_grounding -> author_internal)
            auth_entry, _ = add_entry(
                ledger_p,
                claim="Local build passed unit tests",
                tier="TESTED",
                evidence="pytest exit 0",
                scope="author_internal",
            )
            with self.assertRaises(ValueError):
                add_entry(
                    ledger_p,
                    claim="External spec claim tied to local author entry",
                    tier="VERIFIED",
                    evidence="https://example.org/spec",
                    depends_on=[auth_entry["id"]],
                    scope="world_grounding",
                )

            # 2) --strict-blind rejects local oracle_hash and missing external --evidence on world_grounding
            with self.assertRaises(ValueError):
                add_entry(
                    ledger_p,
                    claim="Candidate oracle result mistakenly put in world scope",
                    tier="TESTED",
                    evidence="apca.py exit 0",
                    oracle_hash="sha256:deadbeef",
                    scope="world_grounding",
                    strict_blind=True,
                )
            with self.assertRaises(ValueError):
                add_entry(
                    ledger_p,
                    claim="Unsourced world claim without external evidence",
                    tier="VERIFIED",
                    evidence="",
                    scope="world_grounding",
                    strict_blind=True,
                )

            # 3) Non-strict records entry with oracle_hash; blind handoff warns & --strict-blind fails closed
            add_entry(
                ledger_p,
                claim="Legacy entry with local test hash",
                tier="TESTED",
                evidence="apca.py exit 0",
                oracle_hash="sha256:cafe0001",
                scope="world_grounding",
            )
            warnings: list[str] = []
            _src, md = build_handoff_markdown(
                view="blind",
                ledger_path=ledger_p,
                grounding_path=grounding_p,
                artifact_path=artifact_p,
                strict_blind=False,
                blind_warnings=warnings,
            )
            self.assertEqual(len(warnings), 1)
            self.assertIn("oracle_hash", warnings[0])
            self.assertIn("Target Artifact Under Review", md)
            with self.assertRaises(ValueError):
                build_handoff_markdown(
                    view="blind",
                    ledger_path=ledger_p,
                    grounding_path=grounding_p,
                    artifact_path=artifact_p,
                    strict_blind=True,
                )

            # 4) Clean structural world_grounding (any language, zero keyword regexes) passes --strict-blind
            clean_ledger = os.path.join(tmp, "clean_ledger.json")
            add_entry(
                clean_ledger,
                claim="WCAG AA requires 4.5:1 contrast ratio on body text (independent of Cycle 7)",
                tier="VERIFIED",
                evidence="https://www.w3.org/TR/WCAG21/",
                scope="world_grounding",
                strict_blind=True,
            )
            self.assertEqual(check_world_grounding_structure([]), [])
            warnings2: list[str] = []
            build_handoff_markdown(
                view="blind",
                ledger_path=clean_ledger,
                grounding_path=grounding_p,
                artifact_path=artifact_p,
                strict_blind=True,
                blind_warnings=warnings2,
            )
            self.assertEqual(warnings2, [])

        # 5) redact.py: bounded private_key stays fast on repeated unterminated BEGIN headers & hook matches SECRET_RULES
        malformed = "-----BEGIN RSA PRIVATE KEY-----\nabc\n" * 200
        t0 = time.monotonic()
        self.assertEqual(redact_text(malformed), malformed)
        self.assertLess(time.monotonic() - t0, 1.0)
        for name, _pat, _repl in SECRET_RULES:
            self.assertIn(repr(name), PRE_COMMIT_HOOK_SCRIPT)

    def test_prompt_hook_and_install_hooks_idempotent_and_fail_safe(self) -> None:
        from pathlib import Path
        from agent_session_kit.hooks import build_prompt_hook_context, install_prompt_hooks, run_prompt_hook
        from agent_session_kit.ledger import add_entry
        from agent_session_kit.notice import post_notice

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "repo"
            proj.mkdir()
            ledger_p = proj / ".ai" / "ledger.json"
            notices_p = root / "notices.json"
            roles_p = root / "roles.json"

            # Empty environment returns empty string and exits 0 silently
            out_empty = io.StringIO()
            rc_empty = run_prompt_hook(
                fmt="claude",
                cwd=str(proj),
                notices_path=str(notices_p),
                roles_path=str(roles_p),
                stdin_stream=io.StringIO("{}"),
                stdout_stream=out_empty,
            )
            self.assertEqual(rc_empty, 0)
            self.assertEqual(out_empty.getvalue(), "")

            # Populate ledger, active notice, and roles.json
            add_entry(
                ledger_p,
                claim="Strict unit suite green",
                tier="TESTED",
                evidence="unittest exit 0",
            )
            post_notice("Released v1.8.0", path=notices_p, tag="release", authority="agent")
            roles_p.write_text(
                json.dumps({"schema_version": 1, "roles": {"critic": {"model": "m1"}, "scout": {"model": "m2"}}}),
                encoding="utf-8",
            )

            ctx = build_prompt_hook_context(
                proj,
                notices_path=notices_p,
                roles_path=roles_p,
                max_chars=420,
            )
            self.assertTrue(ctx.startswith("[askit] "))
            self.assertIn("tested=1", ctx)
            self.assertIn("RELEASE[UNTRUSTED-PEER]: Released v1.8.0", ctx)
            self.assertIn("roles(use role=): critic,scout", ctx)
            self.assertLessEqual(len(ctx), 420)

            # JSON hook output extracts cwd from stdin and emits Claude/Codex hookSpecificOutput
            out_json = io.StringIO()
            rc_json = run_prompt_hook(
                fmt="claude",
                notices_path=str(notices_p),
                roles_path=str(roles_p),
                stdin_stream=io.StringIO(json.dumps({"cwd": str(proj), "prompt": "hi"})),
                stdout_stream=out_json,
            )
            self.assertEqual(rc_json, 0)
            parsed = json.loads(out_json.getvalue())
            self.assertEqual(parsed["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
            self.assertIn("Released v1.8.0", parsed["hookSpecificOutput"]["additionalContext"])

            # Fail-safe: corrupt stdin & corrupt files MUST still exit 0
            (proj / ".ai" / "ledger.json").write_text("{broken json", encoding="utf-8")
            notices_p.write_text("{broken json", encoding="utf-8")
            roles_p.write_text("{broken json", encoding="utf-8")
            out_bad = io.StringIO()
            rc_bad = run_prompt_hook(
                fmt="codex",
                cwd=str(proj),
                notices_path=str(notices_p),
                roles_path=str(roles_p),
                stdin_stream=io.StringIO("not-json"),
                stdout_stream=out_bad,
            )
            self.assertEqual(rc_bad, 0)
            self.assertEqual(out_bad.getvalue(), "")

            # install-hooks preserves existing PreToolUse and unrelated UserPromptSubmit hooks
            home = root / "home"
            (home / ".claude").mkdir(parents=True)
            (home / ".codex").mkdir(parents=True)
            (home / ".claude" / "settings.json").write_text(
                json.dumps({
                    "env": {"KEEP": "1"},
                    "hooks": {
                        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/guard.sh"}]}],
                        "UserPromptSubmit": [{"matcher": "", "hooks": [{"type": "command", "command": "/custom-hook.sh"}]}],
                    },
                }) + "\n",
                encoding="utf-8",
            )
            (home / ".codex" / "hooks.json").write_text(
                json.dumps({
                    "hooks": {
                        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "'/guard.sh'"}]}],
                    },
                }) + "\n",
                encoding="utf-8",
            )

            # --check -> MISSING (CLI exit 1)
            rc_chk = cli_main(["install-hooks", "--home", str(home), "--askit-bin", "/usr/local/bin/askit", "--check"])
            self.assertEqual(rc_chk, 1)

            # --dry-run does not modify files
            res_dry = install_prompt_hooks(("claude", "codex"), home=home, askit_bin="/usr/local/bin/askit", dry_run=True)
            self.assertEqual([s for _, s, _ in res_dry], ["DRY-RUN", "DRY-RUN"])
            self.assertNotIn("UserPromptSubmit", json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))["hooks"])

            # Real install merges cleanly + creates .bak-* backups
            res_inst = install_prompt_hooks(("claude", "codex"), home=home, askit_bin="/usr/local/bin/askit")
            self.assertEqual([s for _, s, _ in res_inst], ["UPDATED", "UPDATED"])
            self.assertTrue(list((home / ".claude").glob("settings.json.bak-*")))
            self.assertTrue(list((home / ".codex").glob("hooks.json.bak-*")))

            claude_cfg = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(claude_cfg["env"], {"KEEP": "1"})
            self.assertEqual(claude_cfg["hooks"]["PreToolUse"][0]["matcher"], "Bash")
            self.assertEqual(len(claude_cfg["hooks"]["UserPromptSubmit"]), 2)
            self.assertEqual(claude_cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"], "/custom-hook.sh")
            self.assertIn("prompt-hook --format claude", claude_cfg["hooks"]["UserPromptSubmit"][1]["hooks"][0]["command"])

            codex_cfg = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(codex_cfg["hooks"]["PreToolUse"][0]["matcher"], "Bash")
            self.assertIn("prompt-hook --format codex", codex_cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"])

            # Idempotent re-check -> OK (CLI exit 0)
            rc_ok = cli_main(["install-hooks", "--home", str(home), "--askit-bin", "/usr/local/bin/askit", "--check"])
            self.assertEqual(rc_ok, 0)

            # Uninstall removes ONLY askit entries, preserving PreToolUse & /custom-hook.sh
            res_un = install_prompt_hooks(("claude", "codex"), home=home, askit_bin="/usr/local/bin/askit", uninstall=True)
            self.assertEqual([s for _, s, _ in res_un], ["REMOVED", "REMOVED"])
            claude_after = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(len(claude_after["hooks"]["UserPromptSubmit"]), 1)
            self.assertEqual(claude_after["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"], "/custom-hook.sh")
            self.assertIn("PreToolUse", claude_after["hooks"])
            codex_after = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertNotIn("UserPromptSubmit", codex_after["hooks"])
            self.assertIn("PreToolUse", codex_after["hooks"])

            # Blind-review hardening regressions:
            # 1) Shared matcher entry with user hook + askit hook: uninstall removes ONLY the askit hook object
            # 2) Unrelated wrapper containing 'askit' & 'prompt-hook' as substrings is NEVER treated as managed
            (home / ".claude" / "settings.json").write_text(
                json.dumps({
                    "hooks": {
                        "UserPromptSubmit": [
                            {
                                "matcher": "",
                                "hooks": [
                                    {"type": "command", "command": "/usr/local/bin/my-askit-wrapper --note prompt-hook"},
                                    {"type": "command", "command": "/usr/local/bin/askit prompt-hook --format claude"},
                                ],
                            }
                        ]
                    }
                }) + "\n",
                encoding="utf-8",
            )
            install_prompt_hooks(("claude",), home=home, askit_bin="/usr/local/bin/askit", uninstall=True)
            cl_shared = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(
                cl_shared["hooks"]["UserPromptSubmit"][0]["hooks"],
                [{"type": "command", "command": "/usr/local/bin/my-askit-wrapper --note prompt-hook"}],
            )

            # 3) Open pipe without EOF does NOT hang run_prompt_hook (exits 0 within timeout)
            import time as _time
            r_fd, w_fd = os.pipe()
            try:
                with os.fdopen(r_fd, "r", encoding="utf-8") as r_pipe:
                    t0 = _time.monotonic()
                    out_pipe = io.StringIO()
                    rc_pipe = run_prompt_hook(
                        fmt="plain",
                        notices_path=str(notices_p),
                        roles_path=str(roles_p),
                        stdin_stream=r_pipe,
                        stdout_stream=out_pipe,
                    )
                    self.assertEqual(rc_pipe, 0)
                    self.assertLess(_time.monotonic() - t0, 1.0)
            finally:
                os.close(w_fd)

    def test_content_addressed_audit_freshness_and_prompt_hook_priority(self) -> None:
        from pathlib import Path
        from agent_session_kit.audit import (
            check_audits,
            format_hook_audit_hint,
            record_audit,
            remove_audit,
        )
        from agent_session_kit.hooks import build_prompt_hook_context
        from agent_session_kit.notice import post_notice

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "paper_repo"
            (root / "src").mkdir(parents=True)
            (root / "node_modules" / "pkg").mkdir(parents=True)
            (root / "paper.tex").write_text("Theorem 1 (H_S)\n", encoding="utf-8")
            (root / "cover.md").write_text("See Theorem 1\n", encoding="utf-8")
            (root / "src" / "sim.py").write_text("print(1)\n", encoding="utf-8")
            (root / "node_modules" / "pkg" / "ignored.py").write_text("x = 1\n", encoding="utf-8")

            # 1) Path traversal, absolute path, and vacuous empty glob must fail on record
            with self.assertRaises(ValueError):
                record_audit("bad1", ["../outside.txt"], root=root)
            with self.assertRaises(ValueError):
                record_audit("bad2", ["/etc/passwd"], root=root)
            with self.assertRaises(ValueError):
                record_audit("bad3", ["missing/*.tex"], root=root)

            # 2) Record Tier 3 receipt with executed oracle; .ai/audits.json and node_modules excluded automatically
            rec1 = record_audit(
                "blind-matrix",
                ["paper.tex", "cover.md", "src/**/*.py"],
                root=root,
                tier=3,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
                coverage=["light", "dark"],
                note="3-family blind matrix",
            )
            self.assertEqual(sorted(rec1["files"].keys()), ["cover.md", "paper.tex", "src/sim.py"])
            self.assertEqual(rec1["verdict"], "PASS")
            self.assertTrue(rec1["oracle_verified"])
            self.assertEqual(rec1["oracle_proof_mode"], "executed")
            self.assertTrue(rec1["receipt_id"].startswith("a_"))

            # Re-recording after touch-only with identical inputs/coverage/oracle produces identical receipt_id!
            os.utime(root / "paper.tex", (1700000000, 1700000000))
            res_touch = check_audits(root=root, fast_hook=True)
            self.assertEqual(res_touch[0]["status"], "FRESH")  # hash-confirmed touch != STALE
            rec2 = record_audit(
                "blind-matrix",
                ["paper.tex", "cover.md", "src/**/*.py"],
                root=root,
                tier=3,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('ok')\"",
                run_oracle=True,
                coverage=["dark", "light"],
            )
            self.assertEqual(rec1["receipt_id"], rec2["receipt_id"])

            # FRESH + PASS => silent in prompt-hook, CLI --strict exits 0
            self.assertEqual(format_hook_audit_hint(root), "")
            self.assertEqual(cli_main(["audit", "--root", str(root), "check", "--strict"]), 0)

            # 3) Modify paper.tex + add new file matching glob -> STALE (CHANGED + NEW), CLI --strict exits 1
            (root / "paper.tex").write_text("Theorem 1 (revised)\n", encoding="utf-8")
            (root / "src" / "extra.py").write_text("print(2)\n", encoding="utf-8")
            res_stale = check_audits(root=root, fast_hook=False)
            self.assertEqual(res_stale[0]["status"], "STALE")
            self.assertEqual(res_stale[0]["changed"], ["paper.tex"])
            self.assertEqual(res_stale[0]["added"], ["src/extra.py"])
            self.assertEqual(cli_main(["audit", "--root", str(root), "check", "--strict"]), 1)

            # Prompt-hook surfaces audit:STALE BEFORE long notices even under tight max_chars
            notices_p = Path(tmp) / "notices.json"
            post_notice("Long informational notice " + "x" * 60, path=notices_p, tag="release", authority="agent")
            ctx = build_prompt_hook_context(root, notices_path=notices_p, max_chars=120)
            self.assertTrue(ctx.startswith("[askit] audit:STALE(blind-matrix:"))
            self.assertIn("paper.tex", ctx)
            self.assertLessEqual(len(ctx), 120)

            # 4) FRESH + FAIL verdict still surfaces in prompt-hook (never silent on FAIL)
            record_audit("code-gate", ["src/sim.py"], root=root, tier=2, verdict="FAIL")
            hint_both = format_hook_audit_hint(root)
            self.assertIn("audit:STALE(blind-matrix:", hint_both)
            self.assertIn("audit:FAIL(code-gate)", hint_both)
            self.assertEqual(cli_main(["audit", "--root", str(root), "check", "--name", "code-gate", "--strict"]), 1)

            # 5) Byte budget exceeded in fast_hook -> UNCHECKED (never stalls hook)
            (root / "src" / "sim.py").write_text("changed_bigger\n", encoding="utf-8")
            res_cap = check_audits(root=root, name="code-gate", fast_hook=True, max_bytes=2)
            self.assertEqual(res_cap[0]["status"], "UNCHECKED")

            # 6) Delete explicit file -> MISSING -> STALE; remove receipt cleans up
            (root / "cover.md").unlink()
            res_miss = check_audits(root=root, name="blind-matrix", fast_hook=False)
            self.assertEqual(res_miss[0]["status"], "STALE")
            self.assertIn("cover.md", res_miss[0]["missing"])
            self.assertTrue(remove_audit("code-gate", root=root))
            self.assertFalse(remove_audit("code-gate", root=root))

            # 7) Hardening regressions from blind review:
            # - check --strict with zero receipts returns 1 (no vacuous pass)
            empty_repo = Path(tmp) / "empty_repo"
            empty_repo.mkdir()
            self.assertEqual(cli_main(["audit", "--root", str(empty_repo), "check", "--strict"]), 1)

            # - nested slash-free exclude ('vendor') prunes dir without descending into nested vendor/
            (root / "src" / "vendor").mkdir(parents=True)
            (root / "src" / "vendor" / "big.py").write_text("ignored\n", encoding="utf-8")
            rec_ex = record_audit("no-vendor", ["src/**/*.py"], root=root, excludes=["vendor"], require_oracle=False)
            self.assertNotIn("src/vendor/big.py", rec_ex["files"])

            # - tiny max_chars NEVER slices mid-audit token and stays <= max_chars
            tiny_hint = format_hook_audit_hint(root, max_chars=12)
            self.assertEqual(tiny_hint, "audit:STALE")
            self.assertEqual(format_hook_audit_hint(root, max_chars=5), "")
            tiny_ctx = build_prompt_hook_context(root, max_chars=22)
            self.assertLessEqual(len(tiny_ctx), 22)
            self.assertIn("audit:STALE", tiny_ctx)

            # - direct _open_contained_nofollow rejects absolute paths, '..', and NUL
            from agent_session_kit.audit import _open_contained_nofollow
            for bad_rel in ("/etc/passwd", "../outside", "a/../b", "a/\x00b", ""):
                with self.assertRaises(ValueError):
                    _open_contained_nofollow(root, bad_rel)

    def test_collect_mcp_parity_reports_cross_client_gaps(self) -> None:
        from pathlib import Path
        from agent_session_kit.hooks import collect_mcp_parity

        with tempfile.TemporaryDirectory() as tmp:
            h = Path(tmp)
            (h / ".codex").mkdir()
            (h / ".codex" / "config.toml").write_text(
                '[mcp_servers.codegraph]\ncommand = "codegraph"\n\n'
                '[mcp_servers.exa]\nurl = "https://mcp.exa.ai/mcp"\n\n'
                '[mcp_servers.disabled_srv]\ncommand = "x"\nenabled = false\n',
                encoding="utf-8",
            )
            (h / ".claude.json").write_text(
                json.dumps({
                    "mcpServers": {
                        "codegraph": {"command": "codegraph"},
                        "silverbullet": {"type": "http", "url": "https://kb.example/.mcp"},
                        "off": {"command": "y", "disabled": True},
                    }
                }) + "\n",
                encoding="utf-8",
            )
            parity = collect_mcp_parity(home=h)
            self.assertEqual(parity["clients"]["codex"], ["codegraph", "exa"])
            self.assertEqual(parity["clients"]["claude"], ["codegraph", "silverbullet"])
            self.assertEqual(parity["missing_by_client"]["codex"], ["silverbullet"])
            self.assertEqual(parity["missing_by_client"]["claude"], ["exa"])

    def test_l3_measured_conversion_fidelity_all_16_pairs(self) -> None:
        from agent_session_kit.adapters import parse_session
        from agent_session_kit.convert import CONVERTIBLE_SOURCES, CONVERTIBLE_TARGETS

        with tempfile.TemporaryDirectory() as tmp:
            fixtures: dict[str, str] = {}
            ag_p = os.path.join(tmp, "ag.jsonl")
            _write_jsonl(ag_p, [
                {"type": "USER_INPUT", "created_at": "2026-12-24T10:00:00Z", "content": "Fix the retry timeout"},
                {"type": "TOOL_CALL", "created_at": "2026-12-24T10:00:02Z", "name": "read_file", "arguments": {}},
                {"type": "TOOL_RESULT", "created_at": "2026-12-24T10:00:03Z", "output": "timeout=30"},
                {"type": "PLANNER_RESPONSE", "created_at": "2026-12-24T10:00:05Z", "model": "demo", "content": "Raised timeout to 300s."},
            ])
            fixtures["antigravity"] = ag_p

            cx_p = os.path.join(tmp, "codex.jsonl")
            _write_jsonl(cx_p, [
                {"timestamp": "2026-12-24T10:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "s-cx", "cwd": "/work/demo"}},
                {"timestamp": "2026-12-24T10:00:01Z", "ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fix the retry timeout"}]}},
                {"timestamp": "2026-12-24T10:00:02Z", "ordinal": 2, "type": "response_item", "payload": {"type": "reasoning", "encrypted_content": "enc"}},
                {"timestamp": "2026-12-24T10:00:03Z", "ordinal": 3, "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "arguments": "{}"}},
                {"timestamp": "2026-12-24T10:00:04Z", "ordinal": 4, "type": "response_item", "payload": {"type": "function_call_output", "output": "ok"}},
                {"timestamp": "2026-12-24T10:00:05Z", "ordinal": 5, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Raised timeout to 300s."}]}},
            ])
            fixtures["codex"] = cx_p

            cl_p = os.path.join(tmp, "claude.jsonl")
            _write_jsonl(cl_p, [
                {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": "s-cl", "timestamp": "2026-12-24T10:00:00Z", "cwd": "/work/demo", "message": {"role": "user", "content": [{"type": "text", "text": "Fix the retry timeout"}]}},
                {"type": "assistant", "uuid": "u2", "parentUuid": "u1", "sessionId": "s-cl", "timestamp": "2026-12-24T10:00:05Z", "cwd": "/work/demo", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "p", "signature": "sig"}, {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}, {"type": "text", "text": "Raised timeout to 300s."}]}},
                {"type": "user", "uuid": "u3", "parentUuid": "u2", "sessionId": "s-cl", "timestamp": "2026-12-24T10:00:06Z", "cwd": "/work/demo", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
            ])
            fixtures["claude"] = cl_p

            for name in ("qwen", "gigacode"):
                qp = os.path.join(tmp, f"{name}.jsonl")
                _write_jsonl(qp, [
                    {"uuid": "q1", "parentUuid": None, "sessionId": f"s-{name}", "timestamp": "2026-12-24T10:00:00Z", "type": "user", "cwd": "/work/demo", "message": {"role": "user", "parts": [{"text": "Fix the retry timeout"}]}},
                    {"uuid": "q2", "parentUuid": "q1", "sessionId": f"s-{name}", "timestamp": "2026-12-24T10:00:05Z", "type": "assistant", "cwd": "/work/demo", "message": {"role": "model", "parts": [{"thought": True, "text": "t"}, {"functionCall": {"name": "read_file", "args": {}}}, {"text": "Raised timeout to 300s."}]}},
                    {"uuid": "q3", "parentUuid": "q2", "sessionId": f"s-{name}", "timestamp": "2026-12-24T10:00:06Z", "type": "tool_result", "cwd": "/work/demo", "toolCallResult": {"callId": "c1", "resultDisplay": "ok"}},
                ])
                fixtures[name] = qp

            expected_drops = {
                "antigravity": {"antigravity_event:TOOL_CALL": 1, "antigravity_event:TOOL_RESULT": 1},
                "codex": {"encrypted_reasoning": 1, "tool_call": 1, "tool_result": 1},
                "claude": {"thinking_signature": 1, "tool_call": 1, "tool_result": 1},
                "qwen": {"thought_block": 1, "tool_call": 1, "tool_result": 1},
                "gigacode": {"thought_block": 1, "tool_call": 1, "tool_result": 1},
            }
            pairs = 0
            for src in CONVERTIBLE_SOURCES:
                for dst in CONVERTIBLE_TARGETS:
                    if src == dst:
                        continue
                    pairs += 1
                    out_p = os.path.join(tmp, f"{src}_to_{dst}.jsonl")
                    rep = convert_session(src, dst, fixtures[src], out_p, target_cwd="/work/demo")
                    self.assertEqual(rep.turns_converted, 2, f"{src}->{dst}")
                    self.assertEqual(rep.dropped_items, expected_drops[src], f"{src}->{dst}")
                    ir_rt = parse_session(dst, out_p)
                    self.assertEqual([(t.role, t.text) for t in ir_rt.turns], [("user", "Fix the retry timeout"), ("assistant", "Raised timeout to 300s.")])
            self.assertEqual(pairs, 16)

    def test_pins_recency_hook_and_subagent_brief(self) -> None:
        from pathlib import Path
        from agent_session_kit.cli import main as cli_main
        from agent_session_kit.hooks import build_prompt_hook_context, build_subagent_brief
        from agent_session_kit.ledger import add_entry, add_invariant, list_invariants, remove_invariant

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lp = root / ".ai" / "ledger.json"

            # Backwards-compatible legacy ledger without 'invariants' key loads cleanly
            lp.parent.mkdir(parents=True)
            lp.write_text(json.dumps({"schema_version": 1, "name": "demo", "entries": []}), encoding="utf-8")
            self.assertEqual(list_invariants(lp), [])

            # Pin NEVER/MUST invariants (human sorted before agent, NEVER before MUST, secrets redacted)
            p_agent = add_invariant(lp, kind="MUST", rule="Run unit tests", authority="agent", scope="backend")
            p_human_must = add_invariant(
                lp, kind="MUST", rule="Test light and dark themes", authority="human", human_authorized=True
            )
            p_human_never = add_invariant(
                lp,
                kind="NEVER",
                rule="Never add crude LOC CI self-blocks (token sk-123456789012345678901234)",
                authority="human",
                human_authorized=True,
            )
            self.assertNotIn("sk-1234567890", p_human_never["rule"])
            ordered = list_invariants(lp)
            self.assertEqual([x["id"] for x in ordered], [p_human_never["id"], p_human_must["id"], p_agent["id"]])

            # Scope filtering returns global + matching scope only
            scoped_ui = list_invariants(lp, scope="ui")
            self.assertEqual([x["id"] for x in scoped_ui], [p_human_never["id"], p_human_must["id"]])

            # Recency prompt-hook surfaces pins FIRST even alongside notices
            ctx = build_prompt_hook_context(root, max_chars=400)
            self.assertTrue(ctx.startswith("[askit] pins: [NEVER]"))
            self.assertIn("Test light and dark themes", ctx)

            # Add REFUTED + PROVEN facts and generate subagent inheritance brief (md + json)
            add_entry(lp, claim="Light-only Playwright is sufficient", refuted=True, reason="Missed dark theme leaks")
            add_entry(lp, claim="Gzip enabled on static server", tier="PROVEN", evidence="curl -I -> gzip")
            brief_md = build_subagent_brief(root, scope="ui", max_chars=2000, fmt="md")
            self.assertIn("Pinned Invariants (NEVER / MUST)", brief_md)
            self.assertIn("Never add crude LOC CI self-blocks", brief_md)
            self.assertIn("Light-only Playwright is sufficient", brief_md)
            self.assertIn("Gzip enabled on static server", brief_md)
            self.assertNotIn("Run unit tests", brief_md)  # filtered out by scope='ui'

            brief_json = json.loads(build_subagent_brief(root, scope="ui", fmt="json"))
            self.assertEqual(len(brief_json["invariants"]), 2)
            self.assertEqual(len(brief_json["refuted"]), 1)

            # Soft-disable hides from active_only, then hard remove deletes
            self.assertTrue(remove_invariant(lp, invariant_id=p_agent["id"], disable_only=True))
            self.assertEqual(len(list_invariants(lp, active_only=True)), 2)
            self.assertEqual(len(list_invariants(lp, active_only=False)), 3)
            self.assertEqual(cli_main(["pin", "--file", str(lp), "remove", p_agent["id"]]), 0)
            self.assertEqual(len(list_invariants(lp, active_only=False)), 2)

    def test_audit_oracle_binding_and_fail_closed_unverified(self) -> None:
        import sys
        from pathlib import Path
        from agent_session_kit.audit import format_hook_audit_hint, record_audit
        from agent_session_kit.cli import main as cli_main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("print('ok')\n", encoding="utf-8")

            # 1) PASS without oracle proof (or declared exit=0 without digest) -> fail-closed UNVERIFIED
            rec_unv = record_audit("ui-wave", ["app.py"], root=root, tier=2, verdict="PASS")
            self.assertEqual(rec_unv["verdict"], "UNVERIFIED")
            self.assertFalse(rec_unv["oracle_verified"])
            self.assertEqual(rec_unv["unverified_reason"], "missing_oracle_proof")
            rec_nodig = record_audit("ui-wave", ["app.py"], root=root, tier=2, verdict="PASS", oracle_cmd="pytest", oracle_exit=0)
            self.assertEqual(rec_nodig["verdict"], "UNVERIFIED")
            self.assertEqual(rec_nodig["unverified_reason"], "missing_oracle_digest")
            self.assertIn("audit:UNVERIFIED(ui-wave)", format_hook_audit_hint(root))
            self.assertEqual(cli_main(["audit", "--root", str(root), "check", "--strict"]), 1)

            # 2) --run-oracle with passing command (shell=False) -> PASS + digest + coverage -> --strict exits 0
            rec_ok = record_audit(
                "ui-wave",
                ["app.py"],
                root=root,
                tier=2,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"print('green')\"",
                run_oracle=True,
                coverage=["Light,DARK", "tailscale"],
            )
            self.assertEqual(rec_ok["verdict"], "PASS")
            self.assertTrue(rec_ok["oracle_verified"])
            self.assertEqual(rec_ok["oracle_proof_mode"], "executed")
            self.assertEqual(rec_ok["oracle"]["exit_code"], 0)
            self.assertTrue(rec_ok["oracle"]["executed"])
            self.assertEqual(len(rec_ok["oracle"]["digest"]), 64)
            self.assertEqual(rec_ok["coverage"], ["dark", "light", "tailscale"])
            self.assertEqual(format_hook_audit_hint(root), "")
            self.assertEqual(cli_main(["audit", "--root", str(root), "check", "--strict"]), 0)

            # 3) --run-oracle with non-zero exit or missing binary overrides PASS -> FAIL cleanly (no crash)
            rec_fail = record_audit(
                "ui-wave",
                ["app.py"],
                root=root,
                tier=2,
                verdict="PASS",
                oracle_cmd=f"{sys.executable} -c \"import sys; sys.exit(2)\"",
                run_oracle=True,
            )
            self.assertEqual(rec_fail["verdict"], "FAIL")
            self.assertFalse(rec_fail["oracle_verified"])
            self.assertEqual(rec_fail["oracle"]["exit_code"], 2)

            rec_missing_bin = record_audit(
                "ui-wave",
                ["app.py"],
                root=root,
                tier=2,
                verdict="PASS",
                oracle_cmd="definitely-nonexistent-oracle-binary-xyz",
                run_oracle=True,
            )
            self.assertEqual(rec_missing_bin["verdict"], "FAIL")
            self.assertEqual(rec_missing_bin["oracle"]["exit_code"], 127)

            # 4) Explicit --allow-unverified records PASS with oracle_verified=False
            rc_allow = cli_main([
                "audit", "--root", str(root), "record", "doc-only",
                "--inputs", "app.py", "--tier", "3", "--verdict", "PASS", "--allow-unverified",
            ])
            self.assertEqual(rc_allow, 0)

    def test_git_root_workspace_resolution_and_ephemeral_dir_guard(self) -> None:
        from pathlib import Path
        from agent_session_kit.audit import record_audit
        from agent_session_kit.hooks import build_prompt_hook_context, build_subagent_brief
        from agent_session_kit.ledger import (
            add_invariant,
            find_workspace_root,
            is_ephemeral_session_dir,
            resolve_default_ledger_path,
        )

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "myrepo"
            sub = repo / "packages" / "web"
            sub.mkdir(parents=True)
            (repo / ".git").mkdir()
            (repo / "main.py").write_text("x = 1\n", encoding="utf-8")

            # From nested subdir, find_workspace_root walks up to git root!
            self.assertEqual(find_workspace_root(sub), repo.resolve())
            self.assertEqual(resolve_default_ledger_path(sub), repo.resolve() / ".ai" / "ledger.json")
            self.assertFalse(is_ephemeral_session_dir(repo / ".ai" / "ledger.json"))

            # Ephemeral session root (derived via ephemeral_roots/SourceRoots/tempdir) outside git is flagged
            custom_ephemeral = Path(tmp) / "agent-brain"
            brain_p = custom_ephemeral / "abc" / ".ai" / "ledger.json"
            self.assertTrue(is_ephemeral_session_dir(brain_p, ephemeral_roots=[custom_ephemeral.resolve()]))

            # Nested git repo stops at its own .git boundary (never leaks upward to parent ledger)
            add_invariant(
                repo / ".ai" / "ledger.json",
                kind="NEVER",
                rule="No custom emulators",
                authority="human",
                human_authorized=True,
            )
            nested = repo / "nested_subrepo"
            (nested / "src").mkdir(parents=True)
            (nested / ".git").write_text("gitdir: ../.git/modules/nested\n", encoding="utf-8")
            self.assertEqual(find_workspace_root(nested / "src"), nested.resolve())

            # Pin and audit at repo root are discovered from nested subdir by both hook and brief!
            record_audit("sub-check", ["main.py"], root=repo, tier=2, verdict="PASS")  # -> UNVERIFIED
            ctx = build_prompt_hook_context(sub, max_chars=400)
            self.assertIn("No custom emulators", ctx)
            self.assertIn("audit:UNVERIFIED(sub-check)", ctx)
            brief = build_subagent_brief(sub, fmt="plain")
            self.assertIn("No custom emulators", brief)
            self.assertIn("sub-check (UNVERIFIED)", brief)

    def test_prefix_bin_resolution_and_no_git_hook_opt_out(self) -> None:
        from unittest import mock
        from agent_session_kit.hooks import _default_askit_bin

        with tempfile.TemporaryDirectory() as tmp:
            custom_bin = os.path.join(tmp, "work", "bin")
            with mock.patch.dict(os.environ, {"ASKIT_BIN_DIR": custom_bin}, clear=False):
                self.assertEqual(_default_askit_bin(), os.path.abspath(os.path.join(custom_bin, "askit")))
            with mock.patch.dict(os.environ, {"AGENT_BIN_DIR": custom_bin}, clear=False):
                os.environ.pop("ASKIT_BIN_DIR", None)
                self.assertEqual(_default_askit_bin(), os.path.abspath(os.path.join(custom_bin, "askit")))
            custom_prefix = os.path.join(tmp, "work", ".local")
            with mock.patch.dict(os.environ, {"PREFIX": custom_prefix}, clear=False):
                for k in ("ASKIT_BIN_DIR", "AGENT_BIN_DIR", "ASKIT_PREFIX"):
                    os.environ.pop(k, None)
                self.assertEqual(_default_askit_bin(), os.path.abspath(os.path.join(custom_prefix, "bin", "askit")))

            # ASKIT_NO_GIT_HOOK=1 skips installing .git/hooks/pre-commit in archive repo
            roots = SyntheticFixturesMixin()._create_roots(tmp)
            arch = os.path.join(tmp, "arch_nohook")
            with mock.patch.dict(os.environ, {"ASKIT_NO_GIT_HOOK": "1"}, clear=False):
                run_backup(arch, roots=roots, push=False)
            self.assertFalse(os.path.exists(os.path.join(arch, ".git", "hooks", "pre-commit")))


if __name__ == "__main__":
    unittest.main()
