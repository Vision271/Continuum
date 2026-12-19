"""Isolated acceptance tests for always-on world cognitive anchors (Life)."""

import io
import json
from pathlib import Path
import unittest

from pa.context import situation
from pa.harnesses.dsh.sidecar import SidecarServer
from tests.workspace import make_workspace


def _init_ws(root: Path) -> Path:
    pa_dir = root / "pa"
    pa_dir.mkdir(parents=True, exist_ok=True)
    (pa_dir / "profile.json").write_text(
        json.dumps({
            "memory_enabled": True,
            "memory_namespace": "advisor",
            "recall_enabled": False,
            "extract": {"enabled": False, "provider": "harness"},
        }),
        encoding="utf-8",
    )
    return root


class WorldAnchorsTests(unittest.TestCase):
    def test_visible_across_all_activity_classes_without_retrieval_and_clearable(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            try:
                content = (
                    "- 北厅因布展改走东侧通道\n"
                    "  截至：2026-12-19 | 证据：展馆导览图第2版 | 核验：notes/gallery.md"
                )
                saved = server.handle_anchors_set({"content": content})
                self.assertTrue(saved["ok"])
                self.assertEqual(saved["total_entries"], 1)
                self.assertEqual(saved["included_entries"], 1)
                self.assertEqual(saved["omitted_entries"], 0)

                for cls in ("chat", "autonomous", "router"):
                    zone = server.handle_zone_a({"activity_class": cls})
                    self.assertIn('<pa_life kind="anchors" namespace="advisor">', zone["text"])
                    self.assertIn("截至：2026-12-19", zone["text"])
                    self.assertIn("证据：展馆导览图第2版", zone["text"])

                # Clearing removes injection (0 tokens)
                cleared = server.handle_anchors_set({"content": ""})
                self.assertEqual(cleared["total_entries"], 0)
                info = server.handle_anchors_get()
                self.assertEqual(info["status"], "empty")
                zone_after = server.handle_zone_a({"activity_class": "autonomous"})
                self.assertNotIn('<pa_life kind="anchors"', zone_after["text"])
            finally:
                server._executor.shutdown(wait=True)

    def test_overflow_drops_whole_entries_without_slicing_qualifiers(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            try:
                entry1 = (
                    "- 判断1：核心结论完整保留\n"
                    "  截至：2026-12-19 | 证据：实测 | 核验：notes/e1.md\n"
                    + "  " + ("detail1 " * 150)
                )
                entry2 = (
                    "- 判断2：第二个完整条目\n"
                    "  截至：2026-12-18 | 证据：二手 | 核验：notes/e2.md\n"
                    + "  " + ("detail2 " * 150)
                )
                entry3 = (
                    "- 判断3：第三个完整条目\n"
                    "  截至：2026-12-17 | 证据：待核验 | 核验：notes/e3.md\n"
                    + "  " + ("detail3 " * 150)
                )
                entry4 = (
                    "- 判断4：超预算整条丢弃\n"
                    "  截至：2026-12-16 | 证据：弱 | 核验：notes/e4.md\n"
                    + "  " + ("detail4 " * 150)
                )
                content = "\n\n".join((entry1, entry2, entry3, entry4))
                saved = server.handle_anchors_set({"content": content})
                self.assertEqual(saved["total_entries"], 4)
                self.assertGreater(saved["included_entries"], 0)
                self.assertGreater(saved["omitted_entries"], 0)
                self.assertEqual(saved["included_entries"] + saved["omitted_entries"], 4)

                zone = server.handle_zone_a({"activity_class": "autonomous"})
                row = next(r for r in zone["manifest"] if r["name"] == "anchors")
                self.assertEqual(row["status"], "included")
                self.assertEqual(row["omitted"], saved["omitted_entries"])

                # Every included entry keeps its qualifier line intact
                self.assertIn("判断1：核心结论完整保留", zone["text"])
                self.assertIn("核验：notes/e1.md", zone["text"])
                # Omitted tail entry is completely absent (no partial slice)
                self.assertNotIn("判断4：超预算整条丢弃", zone["text"])
                self.assertNotIn("detail4", zone["text"])
                self.assertNotIn("核验：notes/e4.md", zone["text"])

                info = server.handle_anchors_get()
                self.assertEqual(info["status"], "included")
                self.assertEqual(info["omitted_entries"], saved["omitted_entries"])
            finally:
                server._executor.shutdown(wait=True)

    def test_single_oversized_entry_and_validation(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            try:
                big = "- " + ("x" * (situation._MAX_ANCHOR_BYTES + 10))
                saved = server.handle_anchors_set({"content": big})
                self.assertEqual(saved["included_entries"], 0)
                self.assertEqual(saved["omitted_entries"], 1)

                zone = server.handle_zone_a({"activity_class": "chat"})
                row = next(r for r in zone["manifest"] if r["name"] == "anchors")
                self.assertEqual(row["status"], "budget")
                self.assertEqual(row["omitted"], 1)
                self.assertNotIn('<pa_life kind="anchors"', zone["text"])

                with self.assertRaises(ValueError):
                    server.handle_anchors_set({"content": "bad <pa_life>injected</pa_life>"})
                with self.assertRaises(ValueError):
                    server.handle_anchors_set({"content": "bad\x00text"})
                with self.assertRaises(ValueError):
                    server.handle_anchors_set({"content": "a" * (situation._MAX_ANCHOR_FILE_BYTES + 1)})
            finally:
                server._executor.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
