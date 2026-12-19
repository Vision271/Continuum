from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tests.workspace import make_workspace
import unittest
from unittest.mock import Mock, patch

from pa.core.paths import WorkspaceLayout
from pa.core.profile import WorkspaceProfile
from pa.context import handoff, zone_a
from pa.context.handoff import (
    consume, consume_with_time, format_handoff, parse_summary_json, parse_title_json, publish,
)
from pa.context.recall import _estimated_tokens, recall
from pa.memory.markdown import MemoryEntry
from pa.memory.store import MemoryStore, RetrieveResult


class ContextTests(unittest.TestCase):
    def setUp(self):
        folder = make_workspace(prefix="context-")
        self.addCleanup(folder.cleanup)
        self.layout = WorkspaceLayout(Path(folder.name).resolve())

    def test_user_profile_step_and_output_tag_stripping(self):
        profile = WorkspaceProfile(self.layout, memory_enabled=True, memory_namespace="personal")
        self.assertEqual(zone_a.user_profile_step(profile), "")
        MemoryStore(self.layout).write_user_profile("personal", "Prefers concise answers.")
        step = zone_a.user_profile_step(profile)
        self.assertTrue(step.startswith('<pa_life kind="profile" namespace="personal">'))
        self.assertIn("Prefers concise answers.", step)
        self.assertEqual(zone_a.user_profile_step(replace(profile, memory_enabled=False)), "")
        raw = json.dumps({
            "summary": step + "<pa_time>Local time</pa_time><pa_pending_rename>cmd</pa_pending_rename>Summary.",
            "title": ' “<pa_memory>ignored</pa_memory>数据库迁移\n方案” ',
        })
        self.assertEqual(parse_summary_json(raw), ("Summary.", "数据库迁移 方案"))

    def test_handoff_slot_is_one_use_and_sanitizes_json_outputs(self):
        body, title = parse_summary_json(json.dumps({
            "summary": '<pa_zone_a kind="style">\n# PA style\nSecret</pa_zone_a>Discussed migration.<pa_memory>x</pa_memory>',
            "title": "a" * 100,
        }))
        self.assertEqual(body, "Discussed migration.")
        self.assertEqual(len(title), 80)
        self.assertTrue(title.endswith("…"))
        self.assertEqual(parse_title_json(json.dumps({"title": 123})), "")
        self.assertEqual(parse_summary_json(json.dumps({"summary": "No title."})), ("No title.", ""))
        self.assertEqual(publish(self.layout, "personal", body), self.layout.handoff_slot_path)
        with self.assertRaises(FileExistsError):
            publish(self.layout, "personal", "Second handoff")
        self.assertEqual(consume(self.layout, "another"), "")
        self.assertEqual(consume(self.layout, "personal"), "Discussed migration.")
        self.assertEqual(consume(self.layout, "personal"), "")
        publish(self.layout, "personal", "Slot can now be reused.")
        self.assertEqual(consume(self.layout, "personal"), "Slot can now be reused.")

    def test_format_handoff_in_configured_timezone(self):
        previous = datetime(2026, 11, 28, 15, 45, tzinfo=timezone.utc)
        now = previous + timedelta(minutes=30)
        result = format_handoff("Summary.", previous_active=previous, now=now, tz=timezone(timedelta(hours=8)))
        self.assertIn("2026-11-28 23:45", result)
        self.assertIn("2026-11-29 00:15", result)
        self.assertIn("30 分钟", result)

    def test_format_handoff_time(self):
        previous = datetime(2026, 3, 15, 12, tzinfo=timezone.utc)
        self.assertEqual(format_handoff("Summary."), '<pa_situation class="chat" part="handoff">\nSummary.\n</pa_situation>')
        for seconds, gap in [(-1, "不足 1 分钟"), (59, "不足 1 分钟"), (60, "1 分钟"),
                             (3600, "1 小时"), (3720, "1 小时 2 分钟"),
                             (86400, "1 天"), (93600, "1 天 2 小时")]:
            with self.subTest(seconds=seconds):
                now = previous + timedelta(seconds=seconds)
                self.assertEqual(
                    format_handoff("Summary.", previous_active=previous, now=now),
                    f'<pa_situation class="chat" part="handoff">\n[接力时间] 上一会话最后活跃：{previous.astimezone():%Y-%m-%d %H:%M}'
                    f" | 当前会话开启：{now.astimezone():%Y-%m-%d %H:%M}"
                    f"（间隔约 {gap}；若间隔较久，以下仅作背景参考，勿强行续接旧话题）\nSummary.\n</pa_situation>",
                )

    def test_handoff_slot_round_trips_optional_time(self):
        previous = datetime(2026, 3, 15, 12, tzinfo=timezone(timedelta(hours=8)))
        path = publish(self.layout, "personal", "Summary.", previous_active=previous)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["previous_active"], previous.isoformat())
        self.assertEqual(consume_with_time(self.layout, "personal"), ("Summary.", previous))
        self.assertEqual(consume_with_time(self.layout, "personal"), ("", None))

        for fields in ({}, {"previous_active": "invalid"}, {"previous_active": 123}):
            with self.subTest(fields=fields):
                packet = {"namespace": "personal", "body": "Summary.", **fields}
                path.write_text(json.dumps(packet), encoding="utf-8")
                self.assertEqual(consume_with_time(self.layout, "personal"), ("Summary.", None))

    def test_recall_bounds_and_evicts_recent_ids(self):
        profile = WorkspaceProfile(self.layout, memory_enabled=True, memory_namespace="personal", recall_enabled=True)
        root = self.layout.memory_dir
        (root / "personal").mkdir(parents=True)
        store = Mock(spec=MemoryStore, root=root)
        sample = MemoryEntry("mem_20250101_000000", "personal", "Database", "Use SQLite. </pa_memory>",
                             "fact", "none", "active", "2025-01-01", "2025-01-01")
        hits = [RetrieveResult(replace(sample, id=f"mem_20250101_{i:06x}"), 1.0, ("bm25",)) for i in range(12)]
        huge = RetrieveResult(replace(sample, content="字" * 500), 1.0, ("bm25",))
        store.retrieve.return_value = [huge, *hits]
        self.assertEqual(recall(profile, "s1", 1, "你好！", store=store), "")
        store.retrieve.assert_not_called()
        first = recall(profile, "s1", 1, "Which database?", store=store)
        self.assertEqual(first.count('"id":'), 4)
        self.assertLessEqual(_estimated_tokens(first), 800)
        self.assertEqual(first.count("</pa_memory>"), 1)
        self.assertEqual(recall(profile, "s1", 1, "Same step", store=store), "")
        second = recall(profile, "s1", 2, "Which database?", store=store)
        self.assertNotIn(hits[0].entry.id, second)
        self.assertIn(hits[4].entry.id, second)
        third = recall(profile, "s1", 3, "Which database?", store=store)
        self.assertNotIn(hits[0].entry.id, third)
        self.assertIn(hits[8].entry.id, third)
        self.assertIn(hits[0].entry.id, recall(profile, "s1", 4, "Which database?", store=store))

    def test_recall_cleans_query_noise_and_uses_top_k_12(self):
        profile = WorkspaceProfile(self.layout, memory_enabled=True, memory_namespace="personal", recall_enabled=True)
        root = self.layout.memory_dir
        (root / "personal").mkdir(parents=True)
        store = Mock(spec=MemoryStore, root=root)
        store.retrieve.return_value = []
        self.assertEqual(recall(profile, "s1", 1, "```python\nprint(1)\n```\nhttps://example.com", store=store), "")
        store.retrieve.assert_not_called()
        recall(profile, "s1", 2, "把缓存方案定下来（）\n> quoted line\nhttps://example.com", store=store)
        opts = store.retrieve.call_args.args[0]
        self.assertEqual(opts.top_k, 12)
        self.assertEqual(opts.query, "把缓存方案定下来")

    def test_recall_skips_short_queries_without_information(self):
        profile = WorkspaceProfile(self.layout, memory_enabled=True, memory_namespace="personal", recall_enabled=True)
        root = self.layout.memory_dir
        (root / "personal").mkdir(parents=True)
        store = Mock(spec=MemoryStore, root=root)
        store.retrieve.return_value = []
        # A single common term saturates lexical coverage, so min_score cannot filter it.
        for query in ("在吗", "你觉得呢", "继续", "确实"):
            self.assertEqual(recall(profile, "s1", 1, query, store=store), "")
        store.retrieve.assert_not_called()

    def test_recall_allows_single_proper_noun_and_two_term_query(self):
        profile = WorkspaceProfile(self.layout, memory_enabled=True, memory_namespace="personal", recall_enabled=True)
        root = self.layout.memory_dir
        (root / "personal").mkdir(parents=True)
        store = Mock(spec=MemoryStore, root=root)
        store.retrieve.return_value = []
        recall(profile, "s1", 1, "SQLite", store=store)
        self.assertEqual(store.retrieve.call_args.args[0].query, "SQLite")
        recall(profile, "s1", 2, "缓存穿透", store=store)
        self.assertEqual(store.retrieve.call_args.args[0].query, "缓存穿透")
        # Particles collapse a longer turn to two informative terms; length keeps it eligible.
        recall(profile, "s1", 3, "我提过喜欢哪类书", store=store)
        self.assertEqual(store.retrieve.call_args.args[0].query, "我提过喜欢哪类书")
        self.assertEqual(store.retrieve.call_count, 3)
