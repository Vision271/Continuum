from datetime import timedelta
import json
import os
from pathlib import Path
import subprocess
from tests.workspace import make_workspace
import unittest
from unittest.mock import patch

from pa.core.fsio import replace_with_retry
from pa.core.paths import WorkspaceLayout, contained
from pa.core.profile import load_profile, resolve_timezone
from pa.core.protocols import LLMBackend
from pa.core.providers import OpenAIEmbedder, OpenAILLMBackend


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        fixtures = make_workspace(prefix="core-")
        self.addCleanup(fixtures.cleanup)
        self.workspace = Path(fixtures.name).resolve() / "workspace"
        self.layout = WorkspaceLayout(self.workspace)
        self.layout.pa_dir.mkdir(parents=True)

    def write_profile(self, **settings):
        self.layout.profile_path.write_text(json.dumps({"memory_enabled": False, **settings}), encoding="utf-8")

    def test_resolve_timezone(self):
        for spec, minutes in (("+08:00", 480), ("UTC+8", 480), ("utc-5:30", -330), ("+0800", 480), ("z", 0)):
            with self.subTest(spec=spec):
                self.assertEqual(resolve_timezone(spec).utcoffset(None), timedelta(minutes=minutes))
        for spec in ("Missing/Timezone", "+24:00", "UTC+05:60", " ", 8):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                resolve_timezone(spec)

    def test_load_profile_timezone(self):
        self.write_profile(timezone=" +08:00 ")
        profile = load_profile(self.workspace)
        self.assertEqual(profile.timezone, "+08:00")
        self.assertEqual(profile.tz.utcoffset(None), timedelta(hours=8))
        self.write_profile(timezone=None)
        self.assertIsNone(load_profile(self.workspace).tz)
        self.write_profile(timezone="+25:00")
        with self.assertRaisesRegex(ValueError, "invalid or unavailable timezone"):
            load_profile(self.workspace)

    def test_workspace_layout(self):
        root = self.workspace / "pa"
        self.assertEqual(self.layout.pa_dir, root)
        self.assertEqual(self.layout.profile_path, root / "profile.json")
        self.assertEqual(self.layout.persona_dir, root / "persona")
        self.assertEqual(self.layout.memory_dir, root / "memory")
        self.assertEqual(self.layout.continuity_dir, root / "continuity")
        self.assertEqual(self.layout.runtime_dir, root / "runtime")
        self.assertEqual(self.layout.recall_state_path, root / "runtime" / "recall-state.sqlite")
        self.assertEqual(self.layout.active_session_path, root / "runtime" / "active-session.json")
        self.assertEqual(self.layout.handoff_slot_path, root / "runtime" / "handoff.json")
        self.assertEqual(self.layout.pending_sessions_path, root / "runtime" / "pending-sessions.json")
        self.assertEqual(self.layout.pending_renames_path, root / "runtime" / "pending-renames.json")
        self.assertEqual(self.layout.worker_log_path, root / "runtime" / "worker.log")

    def test_contained_blocks_lexical_escape(self):
        root = self.workspace
        for path in (root / ".." / "secret", root.with_name("workspace-other") / "secret"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                contained(root, path)

    def test_contained_blocks_directory_redirect(self):
        target = self.workspace.with_name("outside")
        target.mkdir()
        link = self.layout.persona_dir
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/j", str(link), str(target)],
                           check=True, capture_output=True)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(target, target_is_directory=True)
            self.addCleanup(link.unlink)
        with self.assertRaises(ValueError):
            contained(self.workspace, link / "style.md")

    def test_loads_enabled_profile(self):
        self.write_profile(memory_enabled=True, memory_namespace="work-notes", recall_enabled=True,
                           extract={"enabled": True, "provider": "openai", "model": "extract-v1",
                                    "base_url": "https://inference.example/v1", "api_key_env": "EXTRACT_TOKEN"},
                           embedding={"base_url": "http://127.0.0.1:8000/v1", "model": "embed-v1"},
                           handoff={"model": " handoff-v1 ", "effort": "high"})
        profile = load_profile(self.workspace)
        self.assertTrue(profile.memory_enabled and profile.recall_enabled)
        self.assertEqual(profile.memory_namespace, "work-notes")
        self.assertEqual(profile.extract.api_key_env, "EXTRACT_TOKEN")
        self.assertEqual(profile.embedding.model, "embed-v1")
        self.assertEqual((profile.handoff.model, profile.handoff.effort), ("handoff-v1", "high"))

    def test_handoff_auto_accepts_only_booleans_and_defaults_to_true(self):
        self.write_profile()
        self.assertIs(load_profile(self.workspace).handoff.auto, True)
        self.assertIs(load_profile(self.workspace).handoff.rename, True)
        for auto in (True, False):
            with self.subTest(auto=auto):
                self.write_profile(handoff={"auto": auto})
                self.assertIs(load_profile(self.workspace).handoff.auto, auto)
        for rename in (True, False):
            with self.subTest(rename=rename):
                self.write_profile(handoff={"rename": rename})
                self.assertIs(load_profile(self.workspace).handoff.rename, rename)
        self.write_profile(handoff={"auto": 1})
        with self.assertRaisesRegex(ValueError, r"handoff\.auto must be boolean"):
            load_profile(self.workspace)
        self.write_profile(handoff={"rename": "yes"})
        with self.assertRaisesRegex(ValueError, r"handoff\.rename must be boolean"):
            load_profile(self.workspace)

    def test_rejects_unsafe_asset_paths(self):
        for value in ("persona/../private.md", "/outside.md", "C:\\outside.md",
                      "./Memory/core.md", "./CoNTinuity/main/continuity.md", "runtime\\notes.md"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.write_profile(style=value)
                load_profile(self.workspace)

    def test_rejects_oversized_profile(self):
        self.layout.profile_path.write_bytes(b'{"memory_enabled":false}' + b" " * 16_384)
        with self.assertRaisesRegex(ValueError, "16384 bytes"):
            load_profile(self.workspace)

    def test_rejects_duplicate_nested_keys(self):
        self.layout.profile_path.write_text(
            '{"memory_enabled":false,"handoff":{"model":"one","model":"two"}}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            load_profile(self.workspace)

    def test_rejects_invalid_profile_bindings(self):
        for settings in ({"memory_enabled": True}, {"memory_namespace": "../notes"},
                         {"recall_enabled": 1}, {"extract": {"provider": "openai"}},
                         {"handoff": {"effort": "unknown"}}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.write_profile(**settings)
                load_profile(self.workspace)

    def test_rejects_literal_credentials(self):
        for settings in ({"api_key": "secret-value"}, {"api_key_env": "secret-value"}):
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, "api_key_env"):
                self.write_profile(extract=settings)
                load_profile(self.workspace)


class ProviderTests(unittest.TestCase):
    def test_only_authorized_url_forms(self):
        OpenAILLMBackend("https://provider.example/v1")
        OpenAIEmbedder("http://[::1]:8000/v1", "embedding")
        for url in ("http://provider.example/v1", "http://localhost.evil.example/v1",
                    "https://key@provider.example/v1", "https://provider.example/v1?key=x",
                    "https://provider.example/v1#", "https://provider.example:99999/v1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                OpenAILLMBackend(url)

    @patch("pa.core.providers.build_opener")
    def test_openai_llm_completion_contract(self, build_opener):
        opened = build_opener.return_value.open
        response = opened.return_value.__enter__.return_value
        response.read.return_value = b'{"choices":[{"message":{"content":"summary"}}]}'
        backend: LLMBackend = OpenAILLMBackend("https://provider.example/v1/", "test-token")
        self.assertEqual(backend.complete("summarize", model="m", effort="high", timeout=2.0), "summary")
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "https://provider.example/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        self.assertEqual(opened.call_args.kwargs, {"timeout": 2.0})
        self.assertEqual(json.loads(request.data), {
            "model": "m", "messages": [{"role": "user", "content": "summarize"}], "reasoning_effort": "high",
        })

    @patch("pa.core.providers._post", return_value={"choices": [{"message": {"content": None}}]})
    def test_openai_llm_rejects_nontext_completion(self, post):
        backend = OpenAILLMBackend("https://provider.example/v1")
        with self.assertRaisesRegex(ValueError, "completion must be text"):
            backend.complete("summarize", model="m")
        self.assertNotIn("reasoning_effort", post.call_args.args[2])


class ReplaceRetryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = make_workspace()
        self.addCleanup(self._tmp.cleanup)
        self.source = Path(self._tmp.name) / "source"
        self.target = Path(self._tmp.name) / "target"
        self.source.write_text("new", encoding="utf-8")
        self.target.write_text("old", encoding="utf-8")

    @staticmethod
    def _winerror(code):
        error = OSError(13, "access denied")
        error.winerror = code
        return error

    def test_replace_retries_transient_sharing_violation(self):
        with patch("pa.core.fsio.os.replace", side_effect=[self._winerror(5), self._winerror(32), None]) as replace:
            replace_with_retry(self.source, self.target)
        self.assertEqual(replace.call_count, 3)

    def test_replace_raises_after_exhausting_retries(self):
        with patch("pa.core.fsio.os.replace", side_effect=self._winerror(5)) as replace:
            with self.assertRaises(OSError):
                replace_with_retry(self.source, self.target)
        self.assertEqual(replace.call_count, 3)

    def test_replace_does_not_retry_unrelated_errors(self):
        with patch("pa.core.fsio.os.replace", side_effect=self._winerror(3)) as replace:
            with self.assertRaises(OSError):
                replace_with_retry(self.source, self.target)
        self.assertEqual(replace.call_count, 1)
