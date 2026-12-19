from contextlib import closing
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
import sqlite3
from tests.workspace import make_workspace
import unittest
from unittest.mock import Mock, patch

from pa.core.paths import WorkspaceLayout
from pa.core.profile import ExtractConfig, WorkspaceProfile
from pa.core.protocols import LLMBackend, SessionRef, TranscriptMessage, TranscriptSource
from pa.memory import index
from pa.memory.store import MemoryStore, RetrieveOptions


class MemoryTests(unittest.TestCase):
    def setUp(self):
        folder = make_workspace(prefix="memory-")
        self.addCleanup(folder.cleanup)
        self.layout = WorkspaceLayout(Path(folder.name).resolve())
        self.store = MemoryStore(self.layout)

    def add(self, content, *, occurred="2020-01-01", decay="none"):
        return self.store.add(namespace="personal", title="SQLite", content=content, type="fact",
                              occurred_at=occurred, decay_policy=decay)

    def test_user_profile_write_read_and_clear(self):
        self.assertEqual(self.store.read_user_profile("personal"), "")
        self.assertEqual(self.store.write_user_profile("personal", "  Notes\r\nPreferences  ", reason="Confirmed"),
                         "Notes\nPreferences")
        self.assertEqual(self.store.read_user_profile("personal"), "Notes\nPreferences")
        self.assertEqual(self.store.write_user_profile("personal", " \n"), "")
        self.assertFalse(self.store.user_profile_path("personal").exists())
        log = (self.layout.memory_dir / "_changelog" / "agent.md").read_text(encoding="utf-8")
        self.assertEqual(log.count("profile_update profile (personal)"), 2)
        self.assertIn("- reason: Confirmed\n- after: Notes Preferences", log)
        self.assertIn("- before: Notes Preferences", log)

    def test_user_profile_byte_limit_and_reserved_tags(self):
        content = "猫" * 1365
        self.store.write_user_profile("personal", content)  # 4095 bytes plus newline.
        self.assertEqual(self.store.read_user_profile("personal"), content)
        with self.assertRaisesRegex(ValueError, "exceeds 4096 bytes"):
            self.store.write_user_profile("personal", content + "x")
        with self.assertRaises(ValueError):
            self.store.write_user_profile("personal", "Notes < / PA_TIME>")
        self.store.user_profile_path("personal").write_bytes(b"x" * 4097)
        with self.assertRaisesRegex(ValueError, "exceeds 4096 bytes"):
            self.store.read_user_profile("personal")

    def test_markdown_index_decay_and_direct_changes(self):
        old = self.add("SQLite archive", decay="fast")
        recent = self.add("SQLite current", occurred=date.today().isoformat(), decay="fast")
        core = self.add("SQLite persistent")
        opts = RetrieveOptions("personal", "SQLite")
        hits = self.store.retrieve(opts)
        self.assertLess([h.entry.id for h in hits].index(recent.id), [h.entry.id for h in hits].index(old.id))
        self.assertTrue(all("bm25" in h.match_sources for h in hits))
        self.assertEqual(self.store.rebuild_index(), {"indexed_count": 3})
        updated = self.store.update(core.id, "SQLite durable", reason="clarify\npreference")
        self.assertEqual(self.store.retrieve(RetrieveOptions("personal", "durable"))[0].entry, updated)
        with self.assertRaisesRegex(ValueError, "unchanged"):
            self.store.update(core.id, updated.content)
        superseded = self.store.update(core.id, "SQLite historical", action="supersede")
        self.assertEqual((superseded.status, superseded.content), ("superseded", "SQLite historical"))
        with self.assertRaisesRegex(ValueError, "already superseded"):
            self.store.update(core.id, "SQLite older", action="supersede")
        self.assertEqual(self.store.delete(core.id, reason="obsolete"), superseded)
        self.assertEqual(self.store.rebuild_index(), {"indexed_count": 2})

        logs = self.store.root / "_changelog"
        self.assertEqual({p.name for p in logs.iterdir()}, {"agent.md"})
        raw = (logs / "agent.md").read_text(encoding="utf-8")
        changes = [part.split("\n", 1) for part in raw.split("\n### [")]
        self.assertEqual([heading.split("] ", 1)[1] for heading, _ in changes], [
            f"{action} {entry_id} (personal)" for action, entry_id in (
                ("add", old.id), ("add", recent.id), ("add", core.id), ("update", core.id),
                ("supersede", core.id), ("delete", core.id),
            )
        ])
        self.assertEqual([body.strip() for _, body in changes[-4:]], [
            "- title: SQLite\n- after: SQLite persistent",
            "- title: SQLite\n- reason: clarify preference\n- before: SQLite persistent\n- after: SQLite durable",
            "- title: SQLite\n- before: SQLite durable\n- after: SQLite historical",
            "- title: SQLite\n- reason: obsolete\n- before: SQLite historical",
        ])
        self.assertFalse((self.store.root / "_backups").exists())

    def test_changelog_keeps_latest_50_changes(self):
        entry = self.add("initial")
        for i in range(51):
            self.store.update(entry.id, f"revision {i}", reason=f"revision {i}\n### [still a reason]")
        raw = (self.store.root / "_changelog" / "agent.md").read_text(encoding="utf-8")
        changes = raw.split("\n### [")
        self.assertEqual(len(changes), 50)
        self.assertIn("- reason: revision 1 ### [still a reason]", changes[0])
        self.assertIn("- after: revision 50", changes[-1])

    def test_optional_vector_retrieval_uses_mock_embedder(self):
        self.add("SQLite archive")
        embedder = Mock(space="mock-v1")
        embedder.embed.side_effect = lambda texts: [[1, 0] for _ in texts]
        store = MemoryStore(self.layout, embedders=(embedder,))
        hit, = store.retrieve(RetrieveOptions("personal", "database"))
        self.assertEqual(hit.match_sources, ("vector",))

    def test_chinese_tokenizer_strips_particles_and_stopwords(self):
        toks = index.tokens("数据库的迁移本来就极其缓慢，团队部署花了多久")
        self.assertNotIn("据的", toks)
        self.assertNotIn("的迁", toks)
        self.assertNotIn("来就", toks)
        self.assertNotIn("本来", toks)
        self.assertNotIn("花了", toks)
        self.assertIn("数据", toks)
        self.assertIn("迁移", toks)
        self.assertIn("部署", toks)

    def test_long_query_rejects_generic_lexical_false_positive_and_prefers_vector(self):
        noise = self.store.add(
            namespace="personal", title="对短视频剪辑的观感",
            content="节奏偏快，但整体观感尚可。",
            type="preference", decay_policy="none", occurred_at="2026-11-28",
        )
        cache_entry = self.store.add(
            namespace="personal", title="缓存失效策略的取舍",
            content="讨论过写穿透与回源的取舍。",
            type="fact", decay_policy="none", occurred_at="2026-11-29",
        )
        for i in range(4):
            self.store.add(
                namespace="personal", title=f"日常随记 {i}",
                content=f"今天天气不错，记录一些无关的日常琐事 {i}。",
                type="event", decay_policy="normal", occurred_at="2026-11-30",
            )
        long_query = (
            "今天先把缓存这一层过一遍，顺便说说节奏问题（）\n"
            "写穿透实现简单，回源压力却会集中到存储层，短期内还得再观察一阵子"
        )

        # Pure BM25 mode: generic Chinese overlap must not clear min_score=0.65.
        bm25_store = MemoryStore(self.layout, min_score=0.65)
        self.assertEqual(bm25_store.retrieve(RetrieveOptions("personal", long_query)), [])

        # Vector mode: semantic hit clears min_cosine=0.68 and suppresses weak BM25 noise.
        def fake_embed(texts):
            out = []
            for t in texts:
                if "观感" in t:
                    out.append([0.0, 1.0])
                elif "缓存" in t or "回源" in t:
                    out.append([1.0, 0.0])
                else:
                    out.append([0.1, 0.99])
            return out

        embedder = Mock(space="mock-bge")
        embedder.embed.side_effect = fake_embed
        vec_store = MemoryStore(self.layout, min_score=0.65, min_cosine=0.68, embedders=(embedder,))
        hits = vec_store.retrieve(RetrieveOptions("personal", long_query))
        self.assertEqual([h.entry.id for h in hits], [cache_entry.id])
        self.assertNotIn(noise.id, [h.entry.id for h in hits])

    def test_rerank_respects_coarse_limit_floor_and_top_k(self):
        for i in range(12):
            self.add(f"SQLite item {i}")
        reranker = Mock()
        reranker.score.side_effect = lambda q, docs: [0.9] * len(docs)
        store = MemoryStore(self.layout, min_score=0.35, rerank_top_n=4, reranker=reranker)
        hits = store.retrieve(RetrieveOptions("personal", "SQLite", top_k=3))
        self.assertEqual(len(hits), 3)
        self.assertEqual(len(reranker.score.call_args.args[1]), 4)
        hits_12 = store.retrieve(RetrieveOptions("personal", "SQLite", top_k=12))
        self.assertEqual(len(hits_12), 12)
        self.assertEqual(len(reranker.score.call_args.args[1]), 12)

    def test_index_v1_to_v2_migration_preserves_vectors_and_rebuilds_lexical(self):
        entry = self.add("索引重建与增量同步")
        chunk_key, _ = next(index.chunk_parts(entry))
        db_path = self.store.state_dir / "index.sqlite"
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO vectors (chunk_key, space, value) VALUES (?, ?, ?)",
                (chunk_key, "mock-v1", b"\x00\x00\x80?\x00\x00\x00\x00"),
            )
            db.execute("PRAGMA user_version = 1")
        embedder = Mock(space="mock-v1")
        embedder.embed.side_effect = lambda texts: [[1.0, 0.0] for _ in texts]
        migrated = MemoryStore(self.layout, embedders=(embedder,))
        hits = migrated.retrieve(RetrieveOptions("personal", "索引重建"))
        self.assertEqual([h.entry.id for h in hits], [entry.id])
        # Cached chunk vector was preserved, so embedder only embedded the query itself.
        self.assertEqual(embedder.embed.call_args.args[0], ["索引重建"])
        with closing(sqlite3.connect(db_path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_index_v2_to_v3_migration_preserves_vectors_and_splits_lexical_columns(self):
        entry = self.store.add(
            namespace="personal",
            title="Navier-Stokes 爆破进展",
            content="记录公开验证进度。",
            entities=("openai/math", "NS 爆破"),
            type="fact",
            decay_policy="none",
            occurred_at="2026-10-01",
        )
        chunk_key, _ = next(index.chunk_parts(entry))
        db_path = self.store.state_dir / "index.sqlite"
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("DROP TABLE IF EXISTS lexical")
            db.execute("CREATE VIRTUAL TABLE lexical USING fts5(terms, tokenize='unicode61 remove_diacritics 0')")
            db.execute(
                "INSERT OR REPLACE INTO vectors (chunk_key, space, value) VALUES (?, ?, ?)",
                (chunk_key, "mock-v2", b"\x00\x00\x80?\x00\x00\x00\x00"),
            )
            db.execute("PRAGMA user_version = 2")
        embedder = Mock(space="mock-v2")
        embedder.embed.side_effect = lambda texts: [[1.0, 0.0] for _ in texts]
        migrated = MemoryStore(self.layout, embedders=(embedder,))
        hits = migrated.retrieve(RetrieveOptions("personal", "openai/math"))
        self.assertEqual([h.entry.id for h in hits], [entry.id])
        self.assertEqual(embedder.embed.call_args.args[0], ["openai/math"])
        with closing(sqlite3.connect(db_path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            cols = [row[1] for row in db.execute("PRAGMA table_info(lexical)").fetchall()]
            self.assertEqual(cols, ["entity_terms", "body_terms"])

    def test_entity_and_title_hits_outrank_body_only_hit(self):
        body_only = self.store.add(
            namespace="personal",
            title="其他笔记",
            content="这里只是顺带提了一句 风铃展馆 相关的背景信息。",
            type="fact",
            decay_policy="none",
            occurred_at="2026-10-01",
        )
        entity_hit = self.store.add(
            namespace="personal",
            title="馆藏整理进展",
            content="整理了近期关于展品借调的公开登记记录。",
            entities=("风铃展馆", "WCH"),
            type="fact",
            decay_policy="none",
            occurred_at="2026-10-01",
        )
        hits = self.store.retrieve(RetrieveOptions("personal", "风铃展馆", top_k=5))
        self.assertEqual([h.entry.id for h in hits], [entity_hit.id, body_only.id])

    def test_long_query_vector_segments_use_max_pooling(self):
        target = self.add("讨论过缓存穿透与回源策略。")
        long_query = (
            "今天先随便聊聊天气和最近看的一些杂书，内容比较散乱，只是铺垫一下背景，顺便说说最近的生活节奏和作息变化。\n"
            "如果真要把缓存穿透这一层补上，回源策略肯定得重新设计，短期内还得再观察一阵子。\n"
            "另外顺便提一句，楼下咖啡店今天换了新豆子，味道还不错，下午打算再去买一杯。"
        )
        self.assertGreater(len(long_query), 120)

        def fake_embed(texts):
            out = []
            for t in texts:
                if "缓存穿透" in t and "天气" not in t:
                    out.append([1.0, 0.0])
                else:
                    out.append([0.0, 1.0])
            return out

        embedder = Mock(space="mock-seg")
        embedder.embed.side_effect = fake_embed
        store = MemoryStore(self.layout, min_score=0.65, min_cosine=0.68, embedders=(embedder,))
        hits = store.retrieve(RetrieveOptions("personal", long_query))
        self.assertEqual([h.entry.id for h in hits], [target.id])
        self.assertGreaterEqual(len(embedder.embed.call_args.args[0]), 3)

    def test_dual_embedder_fallback_and_empty_scores_fall_back_to_bm25(self):
        entry = self.add("SQLite 索引调优")
        broken = Mock(space="broken-v1")
        broken.embed.return_value = None
        backup = Mock(space="backup-v1")
        backup.embed.side_effect = lambda texts: [[1.0, 0.0] for _ in texts]
        dual = MemoryStore(self.layout, embedders=(broken, backup))
        hits = dual.retrieve(RetrieveOptions("personal", "database"))
        self.assertEqual([h.entry.id for h in hits], [entry.id])

        empty_scores = Mock(space="empty-v1")
        empty_scores.embed.side_effect = lambda texts: [[1.0, 0.0] for _ in texts]
        # Force dimension mismatch on cached/generated vector via 3D query vs 2D cached blob:
        db_path = self.store.state_dir / "index.sqlite"
        chunk_key, _ = next(index.chunk_parts(entry))
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO vectors (chunk_key, space, value) VALUES (?, ?, ?)",
                (chunk_key, "empty-v1", b"\x00\x00\x80?\x00\x00\x00\x00"),
            )
        mismatch = Mock(space="empty-v1")
        mismatch.embed.side_effect = lambda texts: [[1.0, 0.0, 0.0] for _ in texts]
        fallback_store = MemoryStore(self.layout, min_score=0.35, embedders=(mismatch,))
        bm25_hits = fallback_store.retrieve(RetrieveOptions("personal", "SQLite"))
        self.assertEqual([h.entry.id for h in bm25_hits], [entry.id])
        self.assertEqual(bm25_hits[0].match_sources, ("bm25",))

    def test_mixed_term_query_and_mcp_035_threshold(self):
        cache_fact = self.store.add(
            namespace="personal", title="缓存穿透的治理",
            content="回源策略对命中率有明显影响。",
            type="fact", decay_policy="none", occurred_at="2026-11-28",
        )
        for i in range(6):
            self.add(f"SQLite 索引笔记 {i}")
        mcp_store = MemoryStore(self.layout, min_score=0.35, min_cosine=0.55)
        hits_mixed = mcp_store.retrieve(RetrieveOptions("personal", "回源策略对命中率的影响"))
        self.assertIn(cache_fact.id, [h.entry.id for h in hits_mixed])
        hits_sql = mcp_store.retrieve(RetrieveOptions("personal", "SQLite 索引怎么优化"))
        self.assertGreaterEqual(len(hits_sql), 1)
