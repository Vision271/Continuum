"""Tests for daily working memory, user_call anchor, self/*.md split, and character updates."""

from datetime import date, datetime, timezone
import json
from pathlib import Path
from tests.workspace import make_workspace
import unittest
from unittest.mock import patch

from pa.context import recall, zone_a
from pa.core.paths import WorkspaceLayout
from pa.core.profile import load_profile
from pa.core.protocols import TranscriptMessage
from pa.harnesses import mcp_server
from pa.memory.daily import append_daily, prune_daily, search_daily
from pa.memory.store import MemoryStore


from types import SimpleNamespace


class _FakeSource:
    def __init__(self, messages):
        self.messages = messages

    def resolve_session(self, workspace, session_ref):
        return SimpleNamespace(session_id=session_ref)

    def read_messages(self, ref):
        return self.messages


class _FakeBackend:
    def __init__(self, payload: dict):
        self.payload = payload

    def complete(self, prompt, *, model, effort=None, timeout=60.0):
        return json.dumps(self.payload, ensure_ascii=False)


class WorkingMemoryAndIdentityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = make_workspace()
        self.workspace = Path(self._tmp.name)
        pa_dir = self.workspace / "pa"
        (pa_dir / "memory" / "advisor").mkdir(parents=True)
        (pa_dir / "self.md").write_text(
            "<!-- PA:LOCKED:START -->\nCore anchor.\n<!-- PA:LOCKED:END -->\nInitial trait.\n",
            encoding="utf-8",
        )
        (pa_dir / "profile.json").write_text(
            json.dumps({
                "memory_enabled": True,
                "memory_namespace": "advisor",
                "recall_enabled": True,
                "user_call": "Ada",
                "extract": {"enabled": True, "min_turns": 1},
            }),
            encoding="utf-8",
        )
        self.profile = load_profile(self.workspace)
        self.layout = WorkspaceLayout(self.workspace)

    def tearDown(self):
        self._tmp.cleanup()

    def test_user_call_in_profile_and_zone_a(self):
        self.assertEqual(self.profile.user_call, "Ada")
        store = MemoryStore(self.layout)
        store.write_user_profile("advisor", "Prefers concise replies.")
        step = zone_a.user_profile_step(self.profile)
        self.assertIn("以下为Ada的常驻核心画像", step)
        self.assertNotIn("用户", step)

    def test_daily_append_search_and_prune(self):
        root = self.layout.memory_dir
        append_daily(root, "advisor", "Discussed short-term daily memory design.",
                     now=datetime(2026, 12, 3, 20, 30, tzinfo=timezone.utc))
        append_daily(root, "advisor", "Old note from last week.",
                     now=datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc))

        hits = search_daily(root, "advisor", query="daily memory", days=7, today=date(2026, 12, 3))
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["date"], "2026-12-03")
        self.assertIn("Discussed short-term daily memory design.", hits[0]["entries"][0])

        removed = prune_daily(root, "advisor", keep_days=7, today=date(2026, 12, 3))
        self.assertEqual(removed, ("2026-11-20.md",))
        self.assertFalse((root / "advisor" / "daily" / "2026-11-20.md").exists())

    def test_split_user_and_self_memories_and_recall_side(self):
        store = MemoryStore(self.layout)
        u_entry = store.add(
            namespace="advisor", title="Tea preference", content="Ada drinks oolong tea in winter.",
            type="preference", decay_policy="none", occurred_at="2026-12-03", side="person",
        )
        s_entry = store.add(
            namespace="advisor", title="Architecture stance",
            content="I judged that daily logs should stay unindexed.",
            type="fact", decay_policy="none", occurred_at="2026-12-03", side="self",
        )
        self.assertTrue((self.layout.memory_dir / "advisor" / "people" / "default.md").is_file())
        self.assertTrue((self.layout.memory_dir / "advisor" / "self" / "self.md").is_file())

        fragment = recall.recall(self.profile, "sess_recall", 1, "Ada oolong tea daily logs architecture stance")
        self.assertIn('"side":"person"', fragment)
        self.assertIn('"side":"self"', fragment)
        self.assertIn(u_entry.id, fragment)
        self.assertIn(s_entry.id, fragment)

        mcp_hits = mcp_server.search(self.profile, "oolong tea")
        self.assertEqual(mcp_hits["entries"][0]["side"], "person")

    def test_self_mcp_get_set_limits_and_locked_blocks(self):
        got = mcp_server.self_get(self.profile)
        self.assertEqual(got["max_bytes"], 2048)
        self.assertIn("Initial trait.", got["content"])

        updated = mcp_server.self_set(
            self.profile,
            "<!-- PA:LOCKED:START -->\nCore anchor.\n<!-- PA:LOCKED:END -->\nRefined trait.\n",
            reason="refine self positioning",
        )
        self.assertEqual(updated["status"], "updated")
        self.assertIn("Refined trait.", mcp_server.self_get(self.profile)["content"])
        changelog = (self.layout.memory_dir / "_changelog" / "agent.md").read_text(encoding="utf-8")
        self.assertIn("self_update", changelog)

        with self.assertRaises(ValueError):
            mcp_server.self_set(self.profile, "Changed locked block.\n")
        with self.assertRaises(ValueError):
            mcp_server.self_set(
                self.profile,
                "<!-- PA:LOCKED:START -->\nCore anchor.\n<!-- PA:LOCKED:END -->\n" + ("x" * 2100),
            )

    def test_self_get_missing_file_returns_empty_and_can_create(self):
        self_file = self.workspace / "pa" / "self.md"
        self_file.unlink()
        got = mcp_server.self_get(self.profile)
        self.assertEqual(got["content"], "")
        res = mcp_server.self_set(self.profile, "Freshly created self.\n")
        self.assertEqual(res["status"], "updated")
        self.assertEqual(mcp_server.self_get(self.profile)["content"], "Freshly created self.\n")

    def test_user_call_rejects_angle_brackets(self):
        (self.workspace / "pa" / "profile.json").write_text(
            json.dumps({"memory_enabled": False, "user_call": "Vis<ion>"}),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            load_profile(self.workspace)
