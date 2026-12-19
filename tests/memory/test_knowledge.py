"""Tests for knowledge/*.md world knowledge memory store, filtering, recall, and snapshots."""

from datetime import date
import json
from pathlib import Path
import unittest

from pa.context import recall
from pa.core.paths import WorkspaceLayout
from pa.core.profile import load_profile
from pa.harnesses import mcp_server
from pa.harnesses.dsh.sidecar import _dispatch_tool
from pa.memory import maintenance
from pa.memory.markdown import MemoryEntry, entry_side, render
from pa.memory.store import MemoryStore, RetrieveOptions, _recency
from tests.workspace import make_workspace


class KnowledgeMemoryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = make_workspace()
        self.workspace = Path(self._tmp.name)
        self.namespace = "world_ns"
        pa_dir = self.workspace / "pa"
        (pa_dir / "memory" / self.namespace).mkdir(parents=True)
        (pa_dir / "profile.json").write_text(
            json.dumps({
                "memory_enabled": True,
                "memory_namespace": self.namespace,
                "recall_enabled": True,
            }),
            encoding="utf-8",
        )
        self.profile = load_profile(self.workspace)
        self.layout = WorkspaceLayout(self.workspace)
        self.store = MemoryStore(self.layout)

    def tearDown(self):
        self._tmp.cleanup()

    def test_add_knowledge_defaults_and_rejects_decay(self):
        entry = self.store.add(
            namespace=self.namespace,
            title="Artemis II launch milestone",
            content="Source: NASA press release (2026-04). Artemis II completed its crewed lunar flyby.",
            occurred_at="2026-04-10",
            entities=("Artemis II", "NASA"),
            side="knowledge",
        )
        self.assertEqual(entry.type, "fact")
        self.assertEqual(entry.decay_policy, "none")
        self.assertEqual(entry.file_path, f"{self.namespace}/knowledge/knowledge.md")
        self.assertEqual(entry_side(entry.file_path, self.namespace), "knowledge")
        self.assertTrue((self.layout.memory_dir / self.namespace / "knowledge" / "knowledge.md").is_file())
        self.assertEqual(_recency(entry, date(2030, 1, 1)), 1.0)

        for bad_decay in ("normal", "fast"):
            with self.assertRaises(ValueError):
                self.store.add(
                    namespace=self.namespace,
                    title="Invalid decay knowledge",
                    content="Should be rejected.",
                    decay_policy=bad_decay,
                    occurred_at="2026-04-10",
                    side="knowledge",
                )

        with self.assertRaises(ValueError):
            self.store.add(
                namespace=self.namespace,
                title="Missing user decay",
                content="User side still requires explicit type and decay_policy.",
                occurred_at="2026-04-10",
                side="person",
            )

    def test_multi_file_knowledge_supersede_and_side_filtering(self):
        user_entry = self.store.add(
            namespace=self.namespace,
            title="Fusion energy interest",
            content="User follows fusion energy milestones closely.",
            type="preference",
            decay_policy="none",
            occurred_at="2026-12-01",
            side="person",
        )
        event_entry = self.store.add(
            namespace=self.namespace,
            title="Fusion talk attended",
            content="User attended a fusion energy seminar yesterday.",
            type="event",
            decay_policy="fast",
            occurred_at="2026-12-02",
            side="person",
        )
        self_entry = self.store.add(
            namespace=self.namespace,
            title="Fusion energy view",
            content="I think commercial fusion timelines remain optimistic.",
            type="fact",
            decay_policy="none",
            occurred_at="2026-12-03",
            side="self",
        )
        k_entry = self.store.add(
            namespace=self.namespace,
            title="ITER schedule update",
            content="Source: ITER Council (2026-06). Fusion baseline schedule revised.",
            occurred_at="2026-06-15",
            entities=("ITER", "fusion"),
            side="knowledge",
        )
        # Manually placed second file under knowledge/*.md
        extra_path = self.layout.memory_dir / self.namespace / "knowledge" / "science.md"
        extra_entry = MemoryEntry(
            id="mem_20260701_abcdef",
            namespace=self.namespace,
            title="SPARC fusion milestone",
            content="Source: CFS announcement (2026-07). SPARC fusion magnet assembly completed.",
            type="fact",
            decay_policy="none",
            status="active",
            occurred_at="2026-07-01",
            updated_at="2026-07-01",
            entities=("SPARC", "fusion"),
        )
        extra_path.write_text(render(extra_entry) + "\n", encoding="utf-8")

        all_hits = self.store.retrieve(RetrieveOptions(self.namespace, "fusion", top_k=10))
        self.assertEqual(
            {h.entry.id for h in all_hits},
            {user_entry.id, event_entry.id, self_entry.id, k_entry.id, extra_entry.id},
        )

        k_hits = self.store.retrieve(RetrieveOptions(self.namespace, "fusion", top_k=10, side="knowledge"))
        self.assertEqual({h.entry.id for h in k_hits}, {k_entry.id, extra_entry.id})

        u_hits = self.store.retrieve(RetrieveOptions(self.namespace, "fusion", top_k=10, side="person"))
        self.assertEqual({h.entry.id for h in u_hits}, {user_entry.id, event_entry.id})

        s_hits = self.store.retrieve(RetrieveOptions(self.namespace, "fusion", top_k=10, side="self"))
        self.assertEqual({h.entry.id for h in s_hits}, {self_entry.id})

        # Supersede old knowledge entry and add replacement
        self.store.update(
            k_entry.id,
            k_entry.content,
            namespace=self.namespace,
            reason="Superseded by 2026-11 ITER baseline.",
            action="supersede",
        )
        new_k = self.store.add(
            namespace=self.namespace,
            title="ITER schedule update (2026-11)",
            content="Source: ITER Council (2026-11). Updated fusion commissioning target confirmed.",
            occurred_at="2026-11-20",
            entities=("ITER", "fusion"),
            side="knowledge",
        )

        active_k = self.store.retrieve(RetrieveOptions(self.namespace, "ITER", top_k=10, side="knowledge"))
        self.assertEqual([h.entry.id for h in active_k], [new_k.id])

        with_superseded = self.store.retrieve(
            RetrieveOptions(self.namespace, "ITER", top_k=10, side="knowledge", include_superseded=True)
        )
        self.assertEqual({h.entry.id for h in with_superseded}, {k_entry.id, new_k.id})

        changelog = (self.layout.memory_dir / "_changelog" / "agent.md").read_text(encoding="utf-8")
        self.assertIn(f"supersede {k_entry.id}", changelog)
        self.assertIn(f"add {new_k.id}", changelog)

    def test_recall_mcp_dsh_tools_and_snapshots_include_knowledge(self):
        added = _dispatch_tool(
            self.profile,
            "memory_add",
            {
                "title": "Global treaty ratification",
                "content": "Source: UN archive (2026-09). The High Seas Biodiversity Treaty entered into force.",
                "occurred_at": "2026-09-01",
                "entities": ["High Seas Treaty", "UN"],
                "side": "knowledge",
            },
        )
        self.assertEqual(added["status"], "added")
        self.assertEqual(added["side"], "knowledge")

        # Recall tags knowledge side
        frag = recall.recall(self.profile, "sess-k1", 1, "High Seas Biodiversity Treaty", store=self.store)
        self.assertIn('"side":"knowledge"', frag)
        self.assertIn(added["target_id"], frag)

        # Tool search with side filter
        found_k = _dispatch_tool(self.profile, "memory_search", {"query": "High Seas Treaty", "side": "knowledge"})
        self.assertEqual(len(found_k["entries"]), 1)
        self.assertEqual(found_k["entries"][0]["side"], "knowledge")
        self.assertNotIn("continuity", found_k)

        found_u = mcp_server.search(self.profile, "High Seas Treaty", side="person")
        self.assertEqual(found_u["entries"], [])

        # List, snapshot, and restore
        listed = maintenance.list_entries(self.profile, side="knowledge")
        self.assertEqual(listed["counts"]["by_side"], {"person": 0, "self": 0, "knowledge": 1})
        self.assertEqual(listed["returned"], 1)
        self.assertEqual(listed["entries"][0]["side"], "knowledge")

        snap = maintenance.create_snapshot(self.profile, label="with-knowledge")
        self.assertEqual(snap["counts"]["by_side"]["knowledge"], 1)

        restore_parent = make_workspace()
        try:
            restore_target = Path(restore_parent.name) / "restored_copy"
            restored = maintenance.restore_snapshot(self.profile, snap["snapshot_id"], restore_target)
            self.assertEqual(restored["restored_entry_count"], 1)
            self.assertTrue(
                (restore_target / "pa" / "memory" / self.namespace / "knowledge" / "knowledge.md").is_file()
            )
        finally:
            restore_parent.cleanup()


if __name__ == "__main__":
    unittest.main()
