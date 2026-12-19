"""Unit tests for host-independent memory maintenance, snapshots, and DSH sidecar guards."""

import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from pa.core.paths import WorkspaceLayout
from pa.core.profile import load_profile
from pa.harnesses.dsh.sidecar import SidecarServer
from pa.memory import daily, index, maintenance
from pa.memory.store import MemoryStore
from tests.workspace import make_workspace


class FakeEmbedder:
    def __init__(self, space: str = "fake:embed-v1", *, fail_on_call: int | None = None):
        self.space = space
        self.fail_on_call = fail_on_call
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        if self.fail_on_call is not None and self.calls >= self.fail_on_call:
            raise RuntimeError("simulated embedding backend failure")
        return [[1.0, 0.0, 0.0] for _ in texts]


class MemoryMaintenanceTests(unittest.TestCase):
    def setUp(self):
        folder = make_workspace(prefix="maint-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        self.layout = WorkspaceLayout(self.workspace)
        (self.layout.pa_dir / "memory").mkdir(parents=True, exist_ok=True)
        (self.layout.pa_dir / "runtime").mkdir(parents=True, exist_ok=True)
        self._write_profile()

    def _write_profile(self, **overrides):
        profile = {
            "memory_enabled": True,
            "memory_namespace": "alpha",
            "recall_enabled": False,
            "extract": {"enabled": False, "provider": "harness"},
            **overrides,
        }
        self.layout.profile_path.write_text(json.dumps(profile, indent=2), encoding="utf-8")

    def _seed_dual_namespace(self):
        store = MemoryStore(self.layout)
        alpha_ids = []
        # 3 user permanent entries
        for i in range(1, 4):
            e = store.add(
                namespace="alpha",
                title=f"Alpha User {i}",
                content=f"SYNTH_ALPHA_USER_BODY_{i} " + ("x" * 20),
                type="fact",
                decay_policy="none",
                occurred_at=f"2026-01-0{i}",
                side="person",
            )
            alpha_ids.append(e.id)
        # 2 event entries (one will be superseded)
        e_ev1 = store.add(
            namespace="alpha",
            title="Alpha Event Old",
            content="SYNTH_ALPHA_EVENT_OLD_BODY",
            type="event",
            decay_policy="normal",
            occurred_at="2026-01-10",
            side="person",
        )
        e_ev2 = store.add(
            namespace="alpha",
            title="Alpha Event New",
            content="SYNTH_ALPHA_EVENT_NEW_BODY",
            type="event",
            decay_policy="normal",
            occurred_at="2026-01-11",
            side="person",
        )
        store.update(
            e_ev1.id,
            "SYNTH_ALPHA_EVENT_OLD_BODY (superseded)",
            namespace="alpha",
            reason=f"replaced by {e_ev2.id}",
            action="supersede",
            channel="agent",
        )
        alpha_ids.extend([e_ev1.id, e_ev2.id])
        # 2 self entries (one superseded)
        e_s1 = store.add(
            namespace="alpha",
            title="Alpha Self Active",
            content="SYNTH_ALPHA_SELF_ACTIVE_BODY",
            type="preference",
            decay_policy="none",
            occurred_at="2026-01-12",
            side="self",
        )
        e_s2 = store.add(
            namespace="alpha",
            title="Alpha Self Old",
            content="SYNTH_ALPHA_SELF_OLD_BODY",
            type="preference",
            decay_policy="none",
            occurred_at="2026-01-13",
            side="self",
        )
        store.update(
            e_s2.id,
            "SYNTH_ALPHA_SELF_OLD_BODY (old)",
            namespace="alpha",
            reason="retired self note",
            action="supersede",
            channel="agent",
        )
        alpha_ids.extend([e_s1.id, e_s2.id])

        # Profile + daily for alpha
        store.write_user_profile("alpha", "SYNTH_ALPHA_PROFILE_CONTENT", reason="seed")
        daily.append_daily(self.layout.memory_dir, "alpha", "SYNTH_ALPHA_DAILY_NOTE", occurred_date="2026-12-14")

        # Separate namespace beta (must never leak into alpha)
        beta_ids = []
        for i in range(1, 3):
            b = store.add(
                namespace="beta",
                title=f"Beta Secret {i}",
                content=f"BETA_CANARY_SECRET_{i}",
                type="fact",
                decay_policy="none",
                occurred_at=f"2026-01-2{i}",
                side="person",
            )
            beta_ids.append(b.id)
        store.write_user_profile("beta", "BETA_PROFILE_SECRET", reason="seed")
        return {
            "alpha_ids": alpha_ids,
            "superseded_linked": (e_ev1.id, e_ev2.id),
            "superseded_unlinked": e_s2.id,
            "self_active": e_s1.id,
            "beta_ids": beta_ids,
        }

    def test_paginated_inventory_multi_page_multi_status_dual_namespace_no_embedding(self):
        seeded = self._seed_dual_namespace()
        with patch("pa.memory.maintenance.OpenAIEmbedder") as mock_embedder:
            # Active only, page size 2
            collected = []
            cursor = None
            pages = 0
            while True:
                page = maintenance.list_entries(self.workspace, limit=2, cursor=cursor, include_superseded=False)
                pages += 1
                self.assertEqual(page["namespace"], "alpha")
                self.assertEqual(page["counts"], {
                    "total": 7,
                    "active": 5,
                    "superseded": 2,
                    "by_side": {"person": 5, "self": 2, "knowledge": 0},
                })
                self.assertEqual(page["filtered_total"], 5)
                self.assertIn("Hard-deleted", page["deletion_semantics"])
                collected.extend(page["entries"])
                if not page["has_more"]:
                    self.assertIsNone(page["next_cursor"])
                    break
                cursor = page["next_cursor"]

            self.assertEqual(pages, 3)
            active_ids = [item["id"] for item in collected]
            self.assertEqual(len(active_ids), 5)
            self.assertEqual(len(set(active_ids)), 5)
            for bid in seeded["beta_ids"]:
                self.assertNotIn(bid, active_ids)

            # Include superseded, page size 3 -> all 7 entries
            all_items = []
            cursor = None
            while True:
                page = maintenance.list_entries(self.workspace, limit=3, cursor=cursor, include_superseded=True)
                all_items.extend(page["entries"])
                if not page["has_more"]:
                    break
                cursor = page["next_cursor"]

            all_ids = [item["id"] for item in all_items]
            self.assertEqual(set(all_ids), set(seeded["alpha_ids"]))
            by_id = {item["id"]: item for item in all_items}
            old_id, new_id = seeded["superseded_linked"]
            self.assertEqual(by_id[old_id]["status"], "superseded")
            self.assertEqual(by_id[old_id]["superseded_by"], [new_id])
            self.assertEqual(by_id[new_id]["supersedes"], [old_id])
            self.assertEqual(by_id[seeded["self_active"]]["side"], "self")

            # Filter side=self
            self_page = maintenance.list_entries(self.workspace, limit=10, include_superseded=True, side="self")
            self.assertEqual(self_page["filtered_total"], 2)
            self.assertTrue(all(item["side"] == "self" for item in self_page["entries"]))
            mock_embedder.assert_not_called()

    def test_only_empty_cursor_is_equivalent_to_omission(self):
        self._seed_dual_namespace()
        first = maintenance.list_entries(self.workspace, limit=2)
        self.assertEqual(maintenance.list_entries(self.workspace, limit=2, cursor=""), first)
        with self.assertRaisesRegex(ValueError, "invalid pagination cursor"):
            maintenance.list_entries(self.workspace, cursor="bad!")

    def test_pagination_cursor_detects_concurrent_mutation(self):
        self._seed_dual_namespace()
        page1 = maintenance.list_entries(self.workspace, limit=2)
        self.assertTrue(page1["has_more"])
        cursor = page1["next_cursor"]

        # Mutate alpha namespace concurrently
        MemoryStore(self.layout).add(
            namespace="alpha",
            title="Concurrent Addition",
            content="Added mid-pagination",
            type="fact",
            decay_policy="none",
            occurred_at="2026-01-20",
        )
        with self.assertRaises(maintenance.StaleCursorError):
            maintenance.list_entries(self.workspace, limit=2, cursor=cursor)

    def test_batch_get_missing_deferred_and_single_entry_truncation_continuation(self):
        seeded = self._seed_dual_namespace()
        # Add a long entry to test single-entry truncation and char_offset continuation
        long_body = ("L" * 600) + "MIDDLE_MARKER" + ("R" * 600)
        long_entry = MemoryStore(self.layout).add(
            namespace="alpha",
            title="Long Entry",
            content=long_body,
            type="fact",
            decay_policy="none",
            occurred_at="2026-01-15",
        )
        fake_missing = "mem_20260101_000000"
        with patch("pa.memory.maintenance.OpenAIEmbedder") as mock_embedder:
            # Missing ID + other-namespace ID must both appear in missing_ids
            res = maintenance.get_entries(
                self.workspace,
                [seeded["alpha_ids"][0], seeded["beta_ids"][0], fake_missing, seeded["alpha_ids"][1]],
                max_chars=1000,
            )
            self.assertEqual(res["missing_ids"], [seeded["beta_ids"][0], fake_missing])
            self.assertEqual([e["id"] for e in res["entries"]], [seeded["alpha_ids"][0], seeded["alpha_ids"][1]])
            self.assertFalse(res["truncated"])
            self.assertFalse(res["has_more"])
            self.assertEqual(res["deferred_ids"], [])

            # Budget causes deferral without dropping IDs
            res_defer = maintenance.get_entries(
                self.workspace,
                [long_entry.id, seeded["alpha_ids"][0]],
                max_chars=500,
            )
            self.assertTrue(res_defer["truncated"])
            self.assertTrue(res_defer["has_more"])
            self.assertEqual(res_defer["deferred_ids"], [seeded["alpha_ids"][0]])
            self.assertEqual(len(res_defer["entries"]), 1)
            part1 = res_defer["entries"][0]
            self.assertTrue(part1["truncated"])
            self.assertEqual(part1["char_offset"], 0)
            self.assertEqual(part1["next_char_offset"], 500)

            # Continue reading the truncated entry to completion
            reconstructed = part1["content"]
            next_off = part1["next_char_offset"]
            while next_off is not None:
                cont = maintenance.get_entries(
                    self.workspace,
                    [long_entry.id],
                    max_chars=500,
                    char_offset=next_off,
                )
                entry_part = cont["entries"][0]
                reconstructed += entry_part["content"]
                next_off = entry_part["next_char_offset"]
            self.assertEqual(reconstructed, long_body)
            mock_embedder.assert_not_called()

    def test_snapshot_immutable_scoped_concurrent_guard_and_isolated_restore(self):
        self._write_profile(
            embedding={"base_url": "http://127.0.0.1:9999/v1", "model": "m", "api_key_env": "FAKE_SECRET_ENV"}
        )
        seeded = self._seed_dual_namespace()
        MemoryStore(self.layout).rebuild_index("alpha")

        snap1 = maintenance.create_snapshot(self.workspace, label="before-audit-1")
        snap2 = maintenance.create_snapshot(self.workspace, label="before-audit-2")
        self.assertEqual(snap1["status"], "created")
        self.assertNotEqual(snap1["snapshot_id"], snap2["snapshot_id"])
        self.assertTrue(snap1["profile_included"])
        self.assertEqual(snap1["daily_file_count"], 1)
        self.assertEqual(snap1["counts"]["total"], 7)

        listed = maintenance.list_snapshots(self.workspace)
        snap_ids = {s["snapshot_id"] for s in listed["snapshots"]}
        self.assertEqual(snap_ids, {snap1["snapshot_id"], snap2["snapshot_id"]})

        # Inspect snapshot dir: must NOT contain beta, _state, _changelog, or profile.json
        snap_dir = maintenance.snapshots_root(self.layout, "alpha") / snap1["snapshot_id"]
        rel_files = {p.relative_to(snap_dir).as_posix() for p in snap_dir.rglob("*") if p.is_file()}
        self.assertIn("manifest.json", rel_files)
        self.assertIn("files/alpha/people/default.md", rel_files)
        self.assertIn("files/alpha/profiles/default.md", rel_files)
        self.assertIn("files/alpha/daily/2026-12-14.md", rel_files)
        for rf in rel_files:
            self.assertNotIn("beta", rf)
            self.assertNotIn("_state", rf)
            self.assertNotIn("index.sqlite", rf)
            self.assertNotIn("_changelog", rf)
            self.assertNotIn("profile.json", rf)

        # Concurrent modification during snapshot aborts cleanly
        def mutate_during_capture():
            MemoryStore(self.layout).add(
                namespace="alpha",
                title="Mid Snapshot Write",
                content="Concurrent write during snapshot",
                type="fact",
                decay_policy="none",
                occurred_at="2026-01-25",
            )

        with self.assertRaises(maintenance.ConcurrentModificationError):
            maintenance.create_snapshot(self.workspace, label="race", _before_verify_hook=mutate_during_capture)
        # No staging dirs left behind
        leftover_staging = [p for p in maintenance.snapshots_root(self.layout, "alpha").iterdir() if p.name.startswith(".staging-")]
        self.assertEqual(leftover_staging, [])

        # Restore safety: reject source workspace, subpath, and existing dir
        with self.assertRaises(ValueError):
            maintenance.restore_snapshot(self.workspace, snap1["snapshot_id"], self.workspace)
        with self.assertRaises(ValueError):
            maintenance.restore_snapshot(self.workspace, snap1["snapshot_id"], self.workspace / "sub")
        existing = self.root / "already-exists"
        existing.mkdir()
        with self.assertRaises(FileExistsError):
            maintenance.restore_snapshot(self.workspace, snap1["snapshot_id"], existing)

        # Controlled restore to brand-new isolated target
        target = self.root / "restored-copy"
        restored = maintenance.restore_snapshot(self.workspace, snap1["snapshot_id"], target)
        self.assertEqual(restored["status"], "restored")
        self.assertEqual(restored["restored_entry_count"], 7)
        self.assertFalse(restored["index_created"])
        self.assertFalse((target / "pa" / "memory" / "_state" / "index.sqlite").exists())
        self.assertFalse((target / "pa" / "memory" / "beta").exists())

        # Restored profile.json has no credentials
        restored_profile_json = json.loads((target / "pa" / "profile.json").read_text(encoding="utf-8"))
        self.assertNotIn("embedding", restored_profile_json)
        self.assertEqual(restored_profile_json["memory_namespace"], "alpha")

        # Verify every restored entry's ID & original content matches snap1 (before concurrent mutation)
        restored_list = maintenance.list_entries(target, limit=50, include_superseded=True)
        self.assertEqual(set(e["id"] for e in restored_list["entries"]), set(seeded["alpha_ids"]))
        restored_get = maintenance.get_entries(target, seeded["alpha_ids"][:3])
        self.assertEqual(len(restored_get["entries"]), 3)
        self.assertIn("SYNTH_ALPHA_USER_BODY_1", restored_get["entries"][0]["content"])
        self.assertEqual(MemoryStore(WorkspaceLayout(target)).read_user_profile("alpha"), "SYNTH_ALPHA_PROFILE_CONTENT")

        # Local rebuild-index on restored copy
        rebuilt = maintenance.rebuild_index(target)
        self.assertEqual(rebuilt["indexed_count"], 7)
        self.assertTrue(rebuilt["local_only"])
        self.assertFalse(rebuilt["vectors_warmed"])

    def test_disabled_memory_and_dsh_sidecar_guards_and_log_sanitization(self):
        seeded = self._seed_dual_namespace()
        server = SidecarServer(self.workspace, stdin=io.StringIO(), stdout=io.StringIO())
        try:
            # Foreground call succeeds without caller-supplied role/mode/namespace
            res = server.handle_tool_call({
                "name": "memory_list",
                "arguments": {"limit": 2},
            })
            self.assertEqual(res["returned"], 2)

            snap = server.handle_tool_call({
                "name": "memory_snapshot",
                "arguments": {"label": "foreground-run"},
            })
            self.assertEqual(snap["status"], "created")

            got = server.handle_tool_call({
                "name": "memory_get",
                "arguments": {"ids": [seeded["alpha_ids"][0]]},
            })
            self.assertEqual(got["returned_count"], 1)

            # Arbitrary workspace/path/namespace/role/mode arguments rejected on all three tools
            for bad_args in (
                {"namespace": "beta"},
                {"workspace": str(self.root)},
                {"path": "C:/outside"},
                {"role": "subject"},
                {"caller_role": "subject"},
                {"mode": "foreground"},
            ):
                with self.assertRaisesRegex(ValueError, "unsupported"):
                    server.handle_tool_call({"name": "memory_list", "arguments": bad_args})
                with self.assertRaisesRegex(ValueError, "unsupported"):
                    server.handle_tool_call({
                        "name": "memory_get",
                        "arguments": {"ids": [seeded["alpha_ids"][0]], **bad_args},
                    })
                with self.assertRaisesRegex(ValueError, "unsupported"):
                    server.handle_tool_call({"name": "memory_snapshot", "arguments": bad_args})

            # Disable memory_enabled -> rejected
            self._write_profile(memory_enabled=False)
            for tool_name, args in (
                ("memory_list", {}),
                ("memory_get", {"ids": [seeded["alpha_ids"][0]]}),
                ("memory_snapshot", {}),
            ):
                with self.assertRaisesRegex(ValueError, "enabled"):
                    server.handle_tool_call({"name": tool_name, "arguments": args})

            # Verify worker.log contains no raw memory content
            if self.layout.worker_log_path.exists():
                log_text = self.layout.worker_log_path.read_text(encoding="utf-8")
                self.assertNotIn("SYNTH_ALPHA_USER_BODY_1", log_text)
                self.assertNotIn("BETA_CANARY_SECRET_1", log_text)
        finally:
            server._executor.shutdown(wait=False)

    def test_warm_vectors_unconfigured_missing_cred_bounded_resumable_and_failure(self):
        self._seed_dual_namespace()  # 5 active entries in alpha

        # 1. Unconfigured embedding
        r_unconf = maintenance.warm_vectors(self.workspace, max_batches=2)
        self.assertEqual(r_unconf["status"], "unconfigured")
        self.assertFalse(r_unconf["complete"])

        # 2. Missing credential env var
        self._write_profile(
            embedding={"base_url": "http://127.0.0.1:9999/v1", "model": "fake-m", "api_key_env": "PA_TEST_MISSING_KEY_XYZ"}
        )
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PA_TEST_MISSING_KEY_XYZ", None)
            r_cred = maintenance.warm_vectors(self.workspace, max_batches=2)
        self.assertEqual(r_cred["status"], "missing_credential")
        self.assertFalse(r_cred["complete"])
        self.assertEqual(r_cred["api_key_env"], "PA_TEST_MISSING_KEY_XYZ")

        # 3. Bounded resumable warming with fake embedder (embedding_batch=2, 5 active chunks -> 3 rounds of max_batches=1)
        embedder = FakeEmbedder("fake:space-1")
        store = MemoryStore(self.layout, embedders=(embedder,), embedding_batch=2)
        user_md_before = (self.layout.memory_dir / "alpha" / "people" / "default.md").read_bytes()

        r1 = maintenance.warm_vectors(self.workspace, max_batches=1, store=store)
        self.assertEqual(r1["status"], "partial")
        self.assertFalse(r1["complete"])
        self.assertEqual(r1["spaces"]["fake:space-1"], {
            "status": "partial",
            "complete": False,
            "missing_before": 5,
            "filled": 2,
            "remaining": 3,
            "failed": False,
        })

        # Local rebuild_index must NOT clear cached vectors or call embedder
        calls_before_rebuild = embedder.calls
        maintenance.rebuild_index(self.workspace)
        self.assertEqual(embedder.calls, calls_before_rebuild)

        r2 = maintenance.warm_vectors(self.workspace, max_batches=1, store=store)
        self.assertEqual(r2["status"], "partial")
        self.assertEqual(r2["spaces"]["fake:space-1"]["missing_before"], 3)
        self.assertEqual(r2["spaces"]["fake:space-1"]["filled"], 2)
        self.assertEqual(r2["spaces"]["fake:space-1"]["remaining"], 1)

        r3 = maintenance.warm_vectors(self.workspace, max_batches=1, store=store)
        self.assertEqual(r3["status"], "complete")
        self.assertTrue(r3["complete"])
        self.assertEqual(r3["spaces"]["fake:space-1"]["filled"], 1)
        self.assertEqual(r3["spaces"]["fake:space-1"]["remaining"], 0)

        # Markdown source of truth untouched
        self.assertEqual((self.layout.memory_dir / "alpha" / "people" / "default.md").read_bytes(), user_md_before)

        # 4. Failure on first batch: zero filled must NOT be reported as complete
        fail_all = FakeEmbedder("fake:space-fail", fail_on_call=1)
        store_fail = MemoryStore(self.layout, embedders=(fail_all,), embedding_batch=2)
        rf = maintenance.warm_vectors(self.workspace, max_batches=2, store=store_fail)
        self.assertEqual(rf["status"], "failed")
        self.assertFalse(rf["complete"])
        self.assertEqual(rf["spaces"]["fake:space-fail"]["filled"], 0)
        self.assertEqual(rf["spaces"]["fake:space-fail"]["remaining"], 5)
        self.assertTrue(rf["spaces"]["fake:space-fail"]["failed"])

        # 5. Partial failure: batch 1 succeeds, batch 2 fails
        fail_second = FakeEmbedder("fake:space-partial-fail", fail_on_call=2)
        store_pf = MemoryStore(self.layout, embedders=(fail_second,), embedding_batch=2)
        rpf = maintenance.warm_vectors(self.workspace, max_batches=2, store=store_pf)
        self.assertEqual(rpf["status"], "partial_failed")
        self.assertFalse(rpf["complete"])
        self.assertEqual(rpf["spaces"]["fake:space-partial-fail"]["filled"], 2)
        self.assertEqual(rpf["spaces"]["fake:space-partial-fail"]["remaining"], 3)
        self.assertTrue(rpf["spaces"]["fake:space-partial-fail"]["failed"])

if __name__ == "__main__":
    unittest.main()
