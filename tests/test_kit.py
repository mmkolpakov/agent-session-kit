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
            opencode_db=os.path.join(base, "opencode.db"),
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

    def test_l2_backup_handoff_and_doctor(self) -> None:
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


    def test_external_aek_ledger_blind_handoff_and_redact_hardening(self) -> None:
        import ast
        import time
        from unittest import mock
        from agent_session_kit.redact import PRE_COMMIT_HOOK_SCRIPT, SECRET_RULES

        # 1) DAG import boundary: zero bifrost / agent_evidence_kit imports and zero evidence duplication
        pkg_dir = Path(_REPO_ROOT) / "agent_session_kit"
        for py in sorted(pkg_dir.glob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith(("bifrost", "agent_evidence_kit")), f"{py.name}: {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(node.module.startswith(("bifrost", "agent_evidence_kit")), f"{py.name}: {node.module}")

        # 2) External `aek` .ai/ledger.json + notices.json read-only rendering & structural blind isolation
        with tempfile.TemporaryDirectory() as tmp:
            grounding_p = os.path.join(tmp, "grounding.md")
            artifact_p = os.path.join(tmp, "artifact.md")
            with open(grounding_p, "w", encoding="utf-8") as fh:
                fh.write("# Domain Spec\nWCAG AA requires 4.5:1 contrast.\n")
            with open(artifact_p, "w", encoding="utf-8") as fh:
                fh.write("# Draft\nSample candidate artifact.\n")

            bad_ledger = os.path.join(tmp, "bad_ledger.json")
            with open(bad_ledger, "w", encoding="utf-8") as fh:
                json.dump({
                    "entries": [
                        {"id": "e1", "claim": "Local run", "scope": "author_internal", "status": "ACTIVE"},
                        {"id": "e2", "claim": "Leaky world claim", "scope": "world_grounding", "status": "ACTIVE", "evidence": "https://example.org", "oracle_hash": "sha256:cafe", "depends_on": ["e1"]},
                    ]
                }, fh)
            warnings: list[str] = []
            _src, md = build_handoff_markdown(
                view="blind",
                ledger_path=bad_ledger,
                grounding_path=grounding_p,
                artifact_path=artifact_p,
                strict_blind=False,
                blind_warnings=warnings,
            )
            self.assertGreaterEqual(len(warnings), 2)
            self.assertIn("Target Artifact Under Review", md)
            with self.assertRaises(ValueError):
                build_handoff_markdown(
                    view="blind",
                    ledger_path=bad_ledger,
                    grounding_path=grounding_p,
                    artifact_path=artifact_p,
                    strict_blind=True,
                )

            clean_ledger = os.path.join(tmp, "clean_ledger.json")
            with open(clean_ledger, "w", encoding="utf-8") as fh:
                json.dump({
                    "invariants": [{"kind": "NEVER", "authority": "human", "rule": "Never ship secrets", "active": True}],
                    "entries": [
                        {"id": "w1", "claim": "WCAG AA 4.5:1", "tier": "VERIFIED", "scope": "world_grounding", "status": "ACTIVE", "evidence": "https://www.w3.org/TR/WCAG21/"},
                    ],
                }, fh)
            notices_p = os.path.join(tmp, "notices.json")
            with open(notices_p, "w", encoding="utf-8") as fh:
                json.dump({"notices": [{"tag": "release", "authority": "agent", "message": "Shipped v2.0.0"}]}, fh)

            w2: list[str] = []
            _s2, md2 = build_handoff_markdown(
                view="blind",
                ledger_path=clean_ledger,
                grounding_path=grounding_p,
                artifact_path=artifact_p,
                strict_blind=True,
                blind_warnings=w2,
            )
            self.assertEqual(w2, [])
            self.assertIn("WCAG AA 4.5:1", md2)
            self.assertNotIn("Never ship secrets", md2)

            # Notices rejected in blind mode, rendered in author mode
            with self.assertRaises(ValueError):
                build_handoff_markdown(view="blind", grounding_path=grounding_p, notices_path=notices_p)

            roots = self._create_roots(tmp)
            arch = os.path.join(tmp, "arch_nohook")
            with mock.patch.dict(os.environ, {"ASKIT_NO_GIT_HOOK": "1"}, clear=False):
                run_backup(arch, roots=roots, push=False)
            self.assertFalse(os.path.exists(os.path.join(arch, ".git", "hooks", "pre-commit")))
            _s3, md3 = build_handoff_markdown(
                "codex", "latest", repo_dir=arch, refresh=False, ledger_path=clean_ledger, notices_path=notices_p
            )
            self.assertIn("Never ship secrets", md3)
            self.assertIn("Shipped v2.0.0", md3)

        # 3) redact.py stays linear on repeated unterminated BEGIN headers & hook matches SECRET_RULES
        malformed = "-----BEGIN RSA PRIVATE KEY-----\nabc\n" * 200
        t0 = time.monotonic()
        self.assertEqual(redact_text(malformed), malformed)
        self.assertLess(time.monotonic() - t0, 1.0)
        for name, _pat, _repl in SECRET_RULES:
            self.assertIn(repr(name), PRE_COMMIT_HOOK_SCRIPT)

    def test_sleep_safe_tasks_inbox_digest_and_outer_loop(self) -> None:
        from agent_session_kit.overnight import (
            add_task,
            build_morning_digest,
            complete_task,
            get_ready_tasks,
            init_tasks,
            load_inbox,
            load_tasks,
            resolve_inbox_ticket,
            run_sleep_loop,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_p = root / ".ai" / "tasks.json"
            inbox_p = root / ".ai" / "inbox.jsonl"
            digest_p = root / ".ai" / "digest.md"

            init_tasks(tasks_p, budget_usd=5.0)
            # T1 succeeds on wave 1; T2 depends on T1 and fails twice -> auto-blocks into inbox; T3 independent succeeds!
            add_task(
                tasks_p,
                task_id="T1",
                title="Generate artifact",
                goal="Create t1.txt",
                oracle_cmd="test -s t1.txt",
                max_attempts=2,
            )
            add_task(
                tasks_p,
                task_id="T2",
                title="Flaky dependent step",
                goal="Should fail oracle twice and escalate without blocking T3",
                oracle_cmd="false",
                depends_on=["T1"],
                max_attempts=2,
            )
            add_task(
                tasks_p,
                task_id="T3",
                title="Independent step",
                goal="Create t3.txt",
                oracle_cmd="test -s t3.txt",
                max_attempts=2,
            )

            # Before T1 is done, T2 is NOT ready (DAG enforced)
            ready_ids = [t["id"] for t in get_ready_tasks(load_tasks(tasks_p))]
            self.assertEqual(ready_ids, ["T1", "T3"])

            # Default-FAIL: cannot close T1 without passing receipt
            with self.assertRaises(ValueError):
                complete_task(tasks_p, "T1")

            # Run unattended fresh-context sleep-loop
            worker_cmd = (
                "python3 -c \"import os, pathlib; "
                "tid=os.environ['ASKIT_TASK_ID']; "
                "pathlib.Path(tid.lower() + '.txt').write_text('ok\\n')\""
            )
            summary = run_sleep_loop(
                tasks_path=tasks_p,
                inbox_path=inbox_p,
                digest_path=digest_p,
                worker_cmd=worker_cmd,
                cwd=root,
                max_waves=6,
            )
            self.assertEqual(summary["done"], 2)
            self.assertEqual(summary["blocked"], 1)
            self.assertEqual(summary["open_tickets"], 1)
            self.assertEqual(summary["stop_reason"], "queue_empty")
            self.assertTrue(digest_p.is_file())

            # Inbox has 1 open escalation ticket for T2; resolving with retry unblocks T2 in tasks.json
            tickets = load_inbox(inbox_p)
            self.assertEqual(len(tickets), 1)
            self.assertEqual(tickets[0]["task_id"], "T2")
            self.assertGreaterEqual(len(tickets[0]["options"]), 2)
            resolve_inbox_ticket(inbox_p, tickets[0]["ticket_id"], tickets[0]["options"][0], tasks_path=tasks_p)
            md, s2 = build_morning_digest(tasks_p, inbox_p)
            self.assertEqual(s2["open_tickets"], 0)
            self.assertIn("## DONE", md)
            self.assertIn("T1", md)
            self.assertIn("T3", md)
            t2_after = [t for t in load_tasks(tasks_p)["tasks"] if t["id"] == "T2"][0]
            self.assertEqual(t2_after["status"], "pending")
            self.assertEqual(t2_after["attempts"], 0)

            # Disprover regressions: unknown dependency rejected; cross-task receipt rejected; stale in_progress reclaimed; wave spend triggers budget pause
            with self.assertRaises(ValueError):
                add_task(tasks_p, task_id="TBAD", title="Bad dep", goal="x", depends_on=["NO_SUCH_TASK"])

            fake_other_rec = root / ".ai" / "wave_receipts" / "T1_wave1.json"
            with self.assertRaises(ValueError):
                complete_task(tasks_p, "T2", receipt_path=str(fake_other_rec))

            # Mark T2 stale in_progress and test crash recovery + wave spend accounting
            t_data = load_tasks(tasks_p)
            for t in t_data["tasks"]:
                if t["id"] == "T2":
                    t["status"] = "in_progress"
                    t["oracle_cmd"] = "test -s t2.txt"
            t_data["budget_usd"] = 1.0
            t_data["spent_usd"] = 0.0
            tasks_p.write_text(json.dumps(t_data), encoding="utf-8")
            add_task(tasks_p, task_id="T4", title="Blocked by wave spend", goal="noop", oracle_cmd="true")

            spend_worker = (
                "python3 -c \"import os, pathlib; "
                "tid=os.environ['ASKIT_TASK_ID']; "
                "pathlib.Path(tid.lower() + '.txt').write_text('ok\\n'); "
                "pathlib.Path(os.environ['ASKIT_TASK_SPEND_FILE']).write_text('1.25\\n')\""
            )
            s_bud = run_sleep_loop(
                tasks_path=".ai/tasks.json",
                inbox_path=".ai/inbox.jsonl",
                digest_path=".ai/digest.md",
                worker_cmd=spend_worker,
                cwd=root,
                max_waves=4,
            )
            self.assertEqual(s_bud["reclaimed_in_progress"], 1)
            self.assertEqual(s_bud["waves_run"], 1)
            self.assertEqual(s_bud["stop_reason"], "budget_hard_pause")
            self.assertAlmostEqual(s_bud["spent_usd"], 1.25, places=4)

            # Locale-independent explicit --action on inbox resolve (retry / skip / none / invalid)
            from agent_session_kit.overnight import add_inbox_ticket, fail_task

            add_task(tasks_p, task_id="T5", title="Locale action test", goal="g", oracle_cmd="false", max_attempts=1)
            _, tk5 = fail_task(tasks_p, "T5", reason="boom", inbox_path=inbox_p)
            assert tk5 is not None
            with self.assertRaises(ValueError):
                resolve_inbox_ticket(inbox_p, tk5["ticket_id"], "invalid", tasks_path=tasks_p, action="bogus")
            # Explicit action="none" leaves blocked task blocked
            r_none = resolve_inbox_ticket(inbox_p, tk5["ticket_id"], "оставить на подумать", tasks_path=tasks_p, action="none")
            self.assertEqual(r_none["action"], "none")
            self.assertEqual([t for t in load_tasks(tasks_p)["tasks"] if t["id"] == "T5"][0]["status"], "blocked")
            # Explicit action="retry" unblocks even with non-English choice
            tk5b = add_inbox_ticket(inbox_p, task_id="T5", question="Retry?", options=["повторить", "отложить"])
            r_retry = resolve_inbox_ticket(inbox_p, tk5b["ticket_id"], "повторить", tasks_path=tasks_p, action="retry")
            self.assertEqual(r_retry["action"], "retry")
            self.assertEqual([t for t in load_tasks(tasks_p)["tasks"] if t["id"] == "T5"][0]["status"], "pending")
            # Re-block and skip with explicit action="skip" and non-English choice
            _, tk5c = fail_task(tasks_p, "T5", reason="boom2", inbox_path=inbox_p)
            assert tk5c is not None
            r_skip = resolve_inbox_ticket(inbox_p, tk5c["ticket_id"], "отложить до понедельника", tasks_path=tasks_p, action="skip")
            self.assertEqual(r_skip["action"], "skip")
            self.assertEqual([t for t in load_tasks(tasks_p)["tasks"] if t["id"] == "T5"][0]["status"], "skipped")

            # v2.2.0: transient network auto-resume (2 transient failures auto-recover without burning attempts) + live status board
            from agent_session_kit.overnight import build_live_status

            hb_p = root / ".ai" / "heartbeat.json"
            tasks2_p = root / ".ai" / "tasks2.json"
            inbox2_p = root / ".ai" / "inbox2.jsonl"
            digest2_p = root / ".ai" / "digest2.md"
            init_tasks(tasks2_p, budget_usd=5.0)
            add_task(
                tasks2_p,
                task_id="NET1",
                title="Flaky network recovery",
                goal="Recover after 2 transient VPN glitches",
                oracle_cmd="test -s net1.ok",
                max_attempts=1,
            )
            net_worker = (
                "python3 -c \"import pathlib, sys; "
                "c = pathlib.Path('tries.txt'); "
                "n = int(c.read_text()) + 1 if c.exists() else 1; "
                "c.write_text(str(n)); "
                "sys.stderr.write('HTTP 502 Bad Gateway: connection reset\\n') if n <= 2 else pathlib.Path('net1.ok').write_text('ok\\n'); "
                "sys.exit(1 if n <= 2 else 0)\""
            )
            s_net = run_sleep_loop(
                tasks_path=tasks2_p,
                inbox_path=inbox2_p,
                digest_path=digest2_p,
                heartbeat_path=hb_p,
                worker_cmd=net_worker,
                cwd=root,
                max_waves=2,
                retry_backoff_s=0.0,
                max_transient_retries=3,
            )
            self.assertEqual(s_net["done"], 1)
            self.assertEqual(s_net["blocked"], 0)
            self.assertEqual(s_net["transient_retries"], 2)
            self.assertEqual(s_net["waves_run"], 1)
            self.assertTrue(hb_p.is_file())
            st_md, st_sum = build_live_status(tasks2_p, inbox2_p, hb_p)
            self.assertEqual(st_sum["runner_state"], "IDLE")
            self.assertEqual(st_sum["done"], 1)
            self.assertEqual(st_sum["transient_retries"], 2)
            self.assertGreater(st_sum["waves_per_hour"], 0.0)
            self.assertIn("# Live Runner Status", st_md)

            # Disprover regressions: permanent syntax/cert errors NOT retried; HTTP/1.1 429 & Connection refused ARE retried;
            # non-finite backoff & heartbeat/tasks path collision rejected before writing!
            from agent_session_kit.overnight import _is_transient_worker_error

            self.assertFalse(_is_transient_worker_error("SyntaxError: unexpected EOF while parsing"))
            self.assertFalse(_is_transient_worker_error("SSLError: CERTIFICATE_VERIFY_FAILED"))
            self.assertFalse(_is_transient_worker_error("unit test timed out"))
            self.assertTrue(_is_transient_worker_error("Connection refused"))
            self.assertTrue(_is_transient_worker_error("HTTP/1.1 429 Too Many Requests"))
            self.assertTrue(_is_transient_worker_error("HTTP 500 Internal Server Error"))
            with self.assertRaises(ValueError):
                run_sleep_loop(tasks_path=tasks2_p, heartbeat_path=tasks2_p, worker_cmd="true", cwd=root)
            with self.assertRaises(ValueError):
                run_sleep_loop(tasks_path=tasks2_p, heartbeat_path=hb_p, worker_cmd="true", cwd=root, retry_backoff_s=float("inf"))

    def test_v223_doctor_json_client_hook_check_and_no_prompt_hook_shim(self) -> None:
        from agent_session_kit.cli import build_parser, check_client_hooks

        # Legacy compatibility shim removed (clean scope)
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["prompt-hook"])

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            claude_dir = td / ".claude"
            claude_dir.mkdir(parents=True)
            (claude_dir / "settings.json").write_text(
                json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"command": "askit prompt-hook --format claude"}]}]}}),
                encoding="utf-8",
            )
            warns = check_client_hooks(str(td))
            self.assertEqual(len(warns), 1)
            self.assertIn("prompt-hook", warns[0])

            # Unrelated metadata containing substrings must NOT false-positive
            (claude_dir / "settings.json").write_text(
                json.dumps({"note": "formerly used askit prompt-hook", "hooks": {}}),
                encoding="utf-8",
            )
            self.assertEqual(check_client_hooks(str(td)), [])

            # Malformed JSON is reported clearly
            (claude_dir / "settings.json").write_text("{not valid json", encoding="utf-8")
            bad_warns = check_client_hooks(str(td))
            self.assertEqual(len(bad_warns), 1)
            self.assertIn("invalid JSON", bad_warns[0])

            # v2.2.4: explicit absolute/$HOME/~ hook executable checks with zero false positives
            ok_bin = td / "good-hook.sh"
            ok_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            ok_bin.chmod(0o755)
            nonexec = td / "noexec.sh"
            nonexec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            nonexec.chmod(0o644)
            (claude_dir / "settings.json").write_text(
                json.dumps({
                    "hooks": {
                        "PreToolUse": [
                            {"command": f"{ok_bin} --flag"},
                            {"command": "$HOME/good-hook.sh"},
                            {"command": "~/missing-hook.sh --strict"},
                            {"command": f"FOO=1 {nonexec}"},
                            # Safe skips: relative path, bare command, shell pipeline, wrapper
                            {"command": "./project-hook.sh"},
                            {"command": "python3 -c 'print(1)'"},
                            {"command": "cat | grep foo"},
                            {"command": "bash -c 'echo ok'"},
                        ]
                    }
                }),
                encoding="utf-8",
            )
            exe_warns = check_client_hooks(str(td))
            self.assertEqual(len(exe_warns), 2)
            self.assertTrue(any("not found" in w and "missing-hook.sh" in w for w in exe_warns))
            self.assertTrue(any("not executable" in w and "noexec.sh" in w for w in exe_warns))

            # Fresh machine without archive repo still executes client hook check & respects --strict
            old_home = os.environ.get("HOME")
            try:
                os.environ["HOME"] = str(td)
                self.assertEqual(cli_main(["doctor", "--repo", str(td / "no-archive")]), 0)
                self.assertEqual(cli_main(["doctor", "--repo", str(td / "no-archive"), "--strict"]), 1)
                (claude_dir / "settings.json").write_text(
                    json.dumps({"hooks": {"PreToolUse": [{"command": str(ok_bin)}]}}),
                    encoding="utf-8",
                )
                self.assertEqual(cli_main(["doctor", "--repo", str(td / "no-archive"), "--strict"]), 0)
            finally:
                if old_home is not None:
                    os.environ["HOME"] = old_home

    def test_receipt_binding_rejects_unbound_pass_receipts(self) -> None:
        from agent_session_kit.overnight import _receipt_is_pass

        with tempfile.TemporaryDirectory() as tmp:
            receipt = Path(tmp) / "receipt.json"
            receipt.write_text(json.dumps({"verdict": "PASS"}), encoding="utf-8")
            self.assertFalse(
                _receipt_is_pass(
                    receipt,
                    expected_task_id="T1",
                    expected_oracle_cmd="test -s artifact.txt",
                )
            )

            receipt.write_text(
                json.dumps({"task_id": "T1", "verdict": "PASS"}),
                encoding="utf-8",
            )
            self.assertFalse(
                _receipt_is_pass(
                    receipt,
                    expected_task_id="T1",
                    expected_oracle_cmd="test -s artifact.txt",
                )
            )

            receipt.write_text(
                json.dumps({
                    "task_id": "T1",
                    "oracle_cmd": "test -s artifact.txt",
                    "verdict": "PASS",
                }),
                encoding="utf-8",
            )
            self.assertTrue(
                _receipt_is_pass(
                    receipt,
                    expected_task_id="T1",
                    expected_oracle_cmd="test -s artifact.txt",
                )
            )

    def test_v230_opencode_adapter_list_filter_and_sk_redaction(self) -> None:
        import sqlite3
        from agent_session_kit.adapters import discover_opencode_sessions, parse_opencode_session
        from agent_session_kit.redact import (
            PRE_COMMIT_HOOK_SCRIPT,
            find_secrets,
            install_pre_commit_hook,
        )

        # 1) sk_key catches real API keys (incl. base64url virtual keys & 16-char keys) and avoids CSS false positives
        for real_key in (
            "sk-proj-AbCdEf1234567890_XyZ",
            "sk-ant-api03-1234567890abcdef_XYZ",
            "sk-or-v1-abcdef1234567890123456",
            "sk-9fJ2xQ_ab-13ZkLmNoPqRs",
            "sk-dev-team-9fJ2xQab13ZkLmNoPqRs",
            "sk-ab-cd-9Xk2LmQ7Rt4Zw8Yb",
            "sk-Ab3dEf9hIj1lMn5p",
            "sk-1234567890abcdefghij1234",
        ):
            self.assertIn("sk_key", find_secrets(f"token={real_key}"), real_key)
            self.assertIn("[REDACTED_SK]", redact_text(f"token={real_key}"), real_key)

        for css_ident in (
            "sk-detail-header-skeleton",
            "sk-trigger-panel-collapsed",
            "sk-skeleton-card-body-row",
            "sk-btn-v2-primary-active",
        ):
            self.assertEqual(find_secrets(f"class={css_ident}"), [], css_ident)
            self.assertEqual(redact_text(f"class={css_ident}"), f"class={css_ident}")

        # 2) Exact unmodified legacy pre-commit hook auto-upgrades; user-extended hook is NEVER clobbered
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            managed_repo = td / "managed"
            (managed_repo / ".git" / "hooks").mkdir(parents=True)
            # Reconstruct exact v2.2.4 hook text (matches _LEGACY_MANAGED_HOOK_SHA256S)
            v224_hook = PRE_COMMIT_HOOK_SCRIPT.replace(
                r"\b(sk-(?:(?:proj|ant|svcacct|live|test|or-v1|admin)-[A-Za-z0-9_-]{16,}|(?![a-z]{2,}(?:-[a-z0-9]+)+(?![A-Za-z0-9_-]))[A-Za-z0-9_-]{16,}))\b",
                r"\b(sk-[A-Za-z0-9_-]{16,})\b",
            )
            legacy_hook = managed_repo / ".git" / "hooks" / "pre-commit"
            legacy_hook.write_text(v224_hook, encoding="utf-8")
            install_pre_commit_hook(str(managed_repo), overwrite=False)
            self.assertEqual(legacy_hook.read_text(encoding="utf-8"), PRE_COMMIT_HOOK_SCRIPT)

            extended_repo = td / "extended"
            (extended_repo / ".git" / "hooks").mkdir(parents=True)
            extended_hook = extended_repo / ".git" / "hooks" / "pre-commit"
            extended_content = v224_hook + "\n# custom user check\n"
            extended_hook.write_text(extended_content, encoding="utf-8")
            install_pre_commit_hook(str(extended_repo), overwrite=False)
            self.assertEqual(extended_hook.read_text(encoding="utf-8"), extended_content)

            # 3) OpenCode v2 SQLite adapter + CWE-22 path traversal guard + exact stub filtering
            oc_db = td / "opencode.db"
            con = sqlite3.connect(str(oc_db))
            con.executescript(
                """
                CREATE TABLE session_v2 (
                    id TEXT PRIMARY KEY,
                    directory TEXT,
                    title TEXT,
                    model TEXT,
                    time_created INTEGER,
                    time_updated INTEGER
                );
                CREATE TABLE session_message (
                    id TEXT PRIMARY KEY,
                    session_id TEXT,
                    type TEXT,
                    seq INTEGER,
                    time_created INTEGER,
                    data TEXT
                );
                CREATE TABLE session_part (
                    message_id TEXT,
                    session_id TEXT,
                    ordinal INTEGER,
                    type TEXT,
                    time_created INTEGER,
                    time_updated INTEGER,
                    data TEXT
                );
                """
            )
            con.execute(
                "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "ses_demo_oc1",
                    "/srv/stack/work",
                    "OpenCode migration check",
                    json.dumps({"id": "quanteex-anthropic/claude-sonnet-5-6"}),
                    1798548000000,
                    1798548100000,
                ),
            )
            # Adversarial path-traversal session ID must stay strictly inside archive repo!
            con.execute(
                "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "../../../tmp/askit-pwned-evil",
                    "/srv/stack/work",
                    "Why does the digest say (no user text)?",
                    json.dumps({"id": "quanteex-anthropic/claude-sonnet-5-6"}),
                    1798547000000,
                    1798547100000,
                ),
            )
            con.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?)",
                ("m1", "ses_demo_oc1", "user", 1, 1798548001000, json.dumps({"text": "Check CSS class sk-detail-header-skeleton"})),
            )
            con.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?)",
                ("m2", "ses_demo_oc1", "assistant", 2, 1798548002000, json.dumps({"model": {"id": "quanteex-anthropic/claude-sonnet-5-6"}})),
            )
            con.execute(
                "INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("m2", "ses_demo_oc1", 0, "reasoning", 1798548002100, 1798548002100, json.dumps({"type": "reasoning", "text": "internal thought"})),
            )
            con.execute(
                "INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("m2", "ses_demo_oc1", 1, "text", 1798548002200, 1798548002200, json.dumps({"type": "text", "text": "CSS class looks clean."})),
            )
            con.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?)",
                ("m3", "../../../tmp/askit-pwned-evil", "user", 1, 1798547001000, json.dumps({"text": "Why does the digest say (no user text)?"})),
            )
            con.commit()
            con.close()

            discovered = discover_opencode_sessions(str(oc_db))
            self.assertEqual(len(discovered), 2)
            ir = parse_opencode_session(str(oc_db), "ses_demo_oc1")
            self.assertEqual(ir.agent, "opencode")
            self.assertEqual(ir.cwd, "/srv/stack/work")
            self.assertEqual(ir.model, "quanteex-anthropic/claude-sonnet-5-6")
            self.assertEqual([(t.role, t.text) for t in ir.turns], [
                ("user", "Check CSS class sk-detail-header-skeleton"),
                ("assistant", "CSS class looks clean."),
            ])
            self.assertEqual(ir.dropped_items.get("opencode_reasoning"), 1)

            # Empty Antigravity stub + 2 OpenCode sessions -> backup commits cleanly, zero traversal, exact stub filter
            ag_empty = td / "ag" / "subagent-empty" / ".system_generated" / "logs"
            ag_empty.mkdir(parents=True)
            _write_jsonl(str(ag_empty / "transcript.jsonl"), [
                {"type": "PLANNER_RESPONSE", "created_at": "2026-12-29T10:00:00Z", "content": "Subagent-only reply"},
            ])
            roots = SourceRoots(
                antigravity_dir=str(td / "ag"),
                codex_dir=str(td / "no-codex"),
                claude_dir=str(td / "no-claude"),
                qwen_dir=str(td / "no-qwen"),
                gigacode_dir=str(td / "no-gigacode"),
                opencode_db=str(oc_db),
            )
            arch = str(td / "archive")
            summary = run_backup(arch, roots=roots, push=False)
            self.assertTrue(summary.committed)
            self.assertEqual(summary.exported_sessions, 3)
            self.assertFalse(os.path.exists("/tmp/askit-pwned-evil.md"))

            # Default list skips true '(no user text)' stub, keeps real prompt mentioning '(no user text)'!
            default_rows = list_archived_sessions(arch, limit=10)
            self.assertEqual(len(default_rows), 2)
            self.assertTrue(any("Why does the digest say (no user text)?" in r["title"] for r in default_rows))
            all_rows = list_archived_sessions(arch, limit=10, include_empty=True)
            self.assertEqual(len(all_rows), 3)

            # Handoff works for opencode
            _src, ho_md = build_handoff_markdown("opencode", "ses_demo_oc1", repo_dir=arch, refresh=False)
            self.assertIn("sk-detail-header-skeleton", ho_md)
            self.assertIn("CSS class looks clean.", ho_md)

            # Incremental session_part.data update without bumping session_v2.time_updated still invalidates backup cache!
            con2 = sqlite3.connect(str(oc_db))
            con2.execute(
                "UPDATE session_part SET data = ?, time_updated = ? WHERE message_id = 'm2' AND ordinal = 1",
                (json.dumps({"type": "text", "text": "CSS class looks clean and verified."}), 1798548009999),
            )
            con2.commit()
            con2.close()
            summary2 = run_backup(arch, roots=roots, push=False)
            self.assertEqual(summary2.exported_sessions, 1)
            _src2, ho_md2 = build_handoff_markdown("opencode", "ses_demo_oc1", repo_dir=arch, refresh=False)
            self.assertIn("CSS class looks clean and verified.", ho_md2)


if __name__ == "__main__":
    unittest.main()
