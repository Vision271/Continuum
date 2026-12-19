"""Unit tests for offline many-to-many curation migration on isolated copies."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import unittest

from pa.core.paths import WorkspaceLayout
from pa.memory import curation_apply, index, maintenance
from pa.memory.store import MemoryStore, RetrieveOptions
from tests.workspace import make_workspace


def _block(entry_id: str, title: str, body: str, *, status: str = "active",
           occurred: str = "2026-01-10", decay: str = "none", source: str = "sess-01") -> str:
    return (
        f"### [{entry_id}] {title}\n"
        f"- **type**: fact | **decay**: {decay} | **status**: {status}\n"
        f"- **occurred**: {occurred} | **updated**: {occurred} | **source**: {source}\n"
        f"\n"
        f"{body}\n"
    )


class CurationApplyTests(unittest.TestCase):
    def setUp(self):
        folder = make_workspace(prefix="curate-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.src_ws = self.root / "src-ws"
        self.src_ws.mkdir()
        self._seed_workspace(self.src_ws)

    def _seed_workspace(self, ws: Path) -> None:
        layout = WorkspaceLayout(ws)
        (layout.memory_dir / "alpha" / "self").mkdir(parents=True, exist_ok=True)
        (layout.memory_dir / "alpha" / "events").mkdir(parents=True, exist_ok=True)
        (layout.pa_dir / "runtime").mkdir(parents=True, exist_ok=True)
        layout.profile_path.write_text(json.dumps({
            "memory_enabled": True,
            "memory_namespace": "alpha",
            "recall_enabled": False,
            "extract": {"enabled": False, "provider": "harness"},
        }, indent=2) + "\n", encoding="utf-8")

        # Synthetic IDs: A, B (to be superseded by X, Y), C (to be archived), D (already superseded)
        (layout.memory_dir / "alpha" / "user.md").write_text(
            _block("mem_20260101_00000a", "Old A", "ORIGINAL_BODY_A alphauniqword", occurred="2026-01-01", source="sess-a")
            + "\n"
            + _block("mem_20260102_00000b", "Old B", "ORIGINAL_BODY_B betauniqword", occurred="2026-01-02", source="sess-b")
            + "\n"
            + _block("mem_20260103_00000c", "Archive C", "ORIGINAL_BODY_C gammauniqword", occurred="2026-01-03", source="sess-c")
            + "\n"
            + _block("mem_20260104_00000d", "Already Superseded D", "ORIGINAL_BODY_D deltauniqword", status="superseded", occurred="2026-01-04", source="sess-d"),
            encoding="utf-8",
        )

    def _base_digests(self, ws: Path) -> dict[str, str]:
        files = index.sources(WorkspaceLayout(ws).memory_dir, "alpha")
        return {
            b.entry.id: sha256(b.snapshot.encode("utf-8")).hexdigest()
            for src in files.values()
            for b in src.parse()
        }

    def _mapping(self, base_digests: dict[str, str]) -> dict:
        return {
            "batch_id": "curation-test-1",
            "base_source_digests": base_digests,
            "entries": [
                {
                    "key": "row-x",
                    "source_ids": ["mem_20260101_00000a", "mem_20260102_00000b"],
                    "side": "self",
                    "section": "life",
                    "title": "Curated X",
                    "content": "CURATED_BODY_X xuniqword merged from A and B",
                },
                {
                    "key": "row-y",
                    "source_ids": ["mem_20260101_00000a", "mem_20260102_00000b"],
                    "side": "person",
                    "section": "life",
                    "title": "Curated Y",
                    "content": "CURATED_BODY_Y yuniqword distilled from A and B",
                },
            ],
            "sources": [
                {"id": "mem_20260101_00000a", "side": "person", "status": "superseded", "targets": ["row-x", "row-y"]},
                {"id": "mem_20260102_00000b", "side": "person", "status": "superseded", "targets": ["row-x", "row-y"]},
                {"id": "mem_20260103_00000c", "side": "person", "status": "archived", "targets": []},
                {"id": "mem_20260104_00000d", "side": "person", "status": "already_superseded", "targets": []},
            ],
        }

    def test_restore_curate_idempotent_archive_and_local_lexical_recall(self):
        snap = maintenance.create_snapshot(self.src_ws, label="pre-curate")
        target_ws = self.root / "restored-copy"
        maintenance.restore_snapshot(self.src_ws, snap["snapshot_id"], target_ws)

        digests = self._base_digests(target_ws)
        # Simulate post-snapshot new entry E added before curation
        user_md = WorkspaceLayout(target_ws).memory_dir / "alpha" / "user.md"
        user_md.write_text(
            user_md.read_text(encoding="utf-8") + "\n"
            + _block("mem_20260110_00000e", "Post-Snapshot E", "ORIGINAL_BODY_E epsuniqword", occurred="2026-01-10", source="sess-e"),
            encoding="utf-8",
        )

        mapping = self._mapping(digests)
        # Preview must not mutate target
        before_bytes = user_md.read_bytes()
        preview = curation_apply.run_curation(target_ws, mapping, apply=False, forbid_source=self.src_ws)
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["unmapped_preserved_ids"], ["mem_20260110_00000e"])
        self.assertEqual(user_md.read_bytes(), before_bytes)

        # Apply
        applied = curation_apply.run_curation(target_ws, mapping, apply=True, forbid_source=self.src_ws)
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["counts"]["new_entries"], 2)
        self.assertEqual(applied["counts"]["superseded_sources"], 2)
        self.assertEqual(applied["counts"]["archived_sources"], 1)
        self.assertEqual(applied["counts"]["unmapped_preserved"], 1)
        self.assertEqual(applied["unmapped_preserved_ids"], ["mem_20260110_00000e"])

        # Re-run with identical mapping must be idempotent no-op
        rerun = curation_apply.run_curation(target_ws, mapping, apply=True, forbid_source=self.src_ws)
        self.assertEqual(rerun["status"], "noop")
        self.assertTrue(rerun["idempotent"])
        self.assertEqual(rerun["assigned_ids"], applied["assigned_ids"])

        # Verify A, B preserved original text & metadata with status=superseded; D untouched; E active
        entries_by_id = {
            e["id"]: e for e in maintenance.list_entries(target_ws, limit=50, include_superseded=True)["entries"]
        }
        self.assertEqual(entries_by_id["mem_20260101_00000a"]["status"], "superseded")
        self.assertEqual(entries_by_id["mem_20260102_00000b"]["status"], "superseded")
        self.assertEqual(entries_by_id["mem_20260104_00000d"]["status"], "superseded")
        self.assertEqual(entries_by_id["mem_20260110_00000e"]["status"], "active")
        self.assertNotIn("mem_20260103_00000c", entries_by_id)  # C moved to archive, not indexed

        # Verify A original text is untouched
        got_a = maintenance.get_entries(target_ws, ["mem_20260101_00000a"])["entries"][0]
        self.assertIn("ORIGINAL_BODY_A", got_a["content"])
        self.assertEqual(got_a["occurred_at"], "2026-01-01")
        self.assertEqual(got_a["source_session"], "sess-a")

        # Verify side=self, section=life landed in alpha/self/life.md and has side='self'
        id_x = applied["assigned_ids"]["row-x"]
        self.assertEqual(entries_by_id[id_x]["side"], "self")
        self.assertTrue((WorkspaceLayout(target_ws).memory_dir / "alpha" / "self" / "life.md").is_file())

        # Verify C is preserved intact in archive (not deleted, not marked superseded)
        archive_file = WorkspaceLayout(target_ws).memory_dir / "alpha" / "archive" / "person-archive.md"
        self.assertTrue(archive_file.is_file())
        archive_text = archive_file.read_text(encoding="utf-8")
        self.assertIn("ORIGINAL_BODY_C", archive_text)
        self.assertIn("**status**: active", archive_text)

        # Pure local index rebuild & lexical recall: X, Y, E found; A, B, C, D excluded
        rebuilt = maintenance.rebuild_index(target_ws)
        self.assertTrue(rebuilt["local_only"])
        store = MemoryStore(WorkspaceLayout(target_ws))  # no embedders, no reranker
        hit_x = [h.entry.id for h in store.retrieve(RetrieveOptions("alpha", "xuniqword"))]
        hit_e = [h.entry.id for h in store.retrieve(RetrieveOptions("alpha", "epsuniqword"))]
        hit_a = [h.entry.id for h in store.retrieve(RetrieveOptions("alpha", "alphauniqword"))]
        hit_c = [h.entry.id for h in store.retrieve(RetrieveOptions("alpha", "gammauniqword"))]
        hit_d = [h.entry.id for h in store.retrieve(RetrieveOptions("alpha", "deltauniqword"))]
        self.assertEqual(hit_x, [id_x])
        self.assertEqual(hit_e, ["mem_20260110_00000e"])
        self.assertEqual(hit_a, [])
        self.assertEqual(hit_c, [])
        self.assertEqual(hit_d, [])

    def test_detects_same_id_modification_and_refuses_source_overlap(self):
        snap = maintenance.create_snapshot(self.src_ws, label="pre-curate")
        target_ws = self.root / "restored-copy-2"
        maintenance.restore_snapshot(self.src_ws, snap["snapshot_id"], target_ws)
        digests = self._base_digests(target_ws)
        mapping = self._mapping(digests)

        # Refuse running against source workspace
        with self.assertRaises(ValueError):
            curation_apply.run_curation(self.src_ws, mapping, apply=False, forbid_source=self.src_ws)

        # Mutate A in target copy to simulate same-ID post-snapshot edit
        user_md = WorkspaceLayout(target_ws).memory_dir / "alpha" / "user.md"
        user_md.write_text(user_md.read_text(encoding="utf-8").replace("ORIGINAL_BODY_A", "MODIFIED_BODY_A"), encoding="utf-8")
        with self.assertRaises(curation_apply.CurationConflictError):
            curation_apply.run_curation(target_ws, mapping, apply=True, forbid_source=self.src_ws)

    def test_cli_snapshots_and_restore_snapshot_in_main_repo(self):
        cli_py = Path(__file__).resolve().parents[2] / "cli.py"
        snap_out = subprocess.check_output(
            [sys.executable, "-E", "-s", "-B", str(cli_py), "memory", "snapshot", str(self.src_ws), "--label", "cli-test"],
            text=True,
        )
        snap = json.loads(snap_out)
        snaps_out = subprocess.check_output(
            [sys.executable, "-E", "-s", "-B", str(cli_py), "memory", "snapshots", str(self.src_ws)],
            text=True,
        )
        snaps = json.loads(snaps_out)
        self.assertTrue(any(s["snapshot_id"] == snap["snapshot_id"] for s in snaps["snapshots"]))
        restored_dir = self.root / "cli-restored"
        restore_out = subprocess.check_output(
            [sys.executable, "-E", "-s", "-B", str(cli_py), "memory", "restore-snapshot",
             str(self.src_ws), snap["snapshot_id"], "--target", str(restored_dir)],
            text=True,
        )
        restored = json.loads(restore_out)
        self.assertEqual(restored["status"], "restored")
        self.assertTrue(restored_dir.is_dir())


if __name__ == "__main__":
    unittest.main()
