"""Isolated acceptance tests for bounded, visibility-filtered recent artifact index."""

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import unittest

from pa.context.artifacts import ArtifactIndexStore
from pa.core.paths import WorkspaceLayout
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
            "timezone": "+08:00",
            "extract": {"enabled": False, "provider": "harness"},
        }),
        encoding="utf-8",
    )
    return root


class ArtifactsIndexTests(unittest.TestCase):
    def test_private_filenames_never_leak_across_activities_and_no_disk_scan(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            # Unrecorded file on disk must never be discovered by scanning
            (ws / "unrecorded.md").write_text("do not scan", encoding="utf-8")

            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            try:
                server.handle_activity_create({"activity_class": "autonomous", "activity_id": "act-a", "title": "A"})
                server.handle_activity_create({"activity_class": "autonomous", "activity_id": "act-b", "title": "B"})

                for path in ("work/a_private.md", "work/b_secret.md", "shared/report.md"):
                    (ws / path).parent.mkdir(exist_ok=True)
                    (ws / path).touch()
                server.handle_artifact_record({"path": "work/a_private.md", "activity_id": "act-a"})
                server.handle_artifact_record({"path": "work/b_secret.md", "activity_id": "act-b"})
                server.handle_artifact_record({"path": "shared/report.md", "activity_id": "act-b", "visibility": "shared"})

                zone_a = server.handle_zone_a({"activity_id": "act-a"})
                self.assertIn('<pa_interface kind="artifacts" source="pa/runtime/artifacts.json">', zone_a["text"])
                self.assertIn("`work/a_private.md`", zone_a["text"])
                self.assertIn("`shared/report.md`", zone_a["text"])
                self.assertNotIn("b_secret", zone_a["text"])
                self.assertNotIn("b_secret", json.dumps(zone_a["manifest"]))
                self.assertNotIn("unrecorded.md", zone_a["text"])

                # No activity_id (e.g. ephemeral router) sees ONLY shared artifacts
                zone_router = server.handle_zone_a({"activity_class": "router"})
                self.assertIn("`shared/report.md`", zone_router["text"])
                self.assertNotIn("a_private", zone_router["text"])
                self.assertNotIn("b_secret", zone_router["text"])

                # Chat default also never sees act-b's private filename
                zone_chat = server.handle_zone_a({"activity_class": "chat"})
                self.assertNotIn("b_secret", zone_chat["text"])
            finally:
                server._executor.shutdown(wait=True)

    def test_session_defaults_explicit_target_and_roam(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            self.addCleanup(server._executor.shutdown, wait=True)
            session = {"session_id": "s1"}
            (ws / "chat.md").touch()
            (ws / "project.md").touch()
            default = server.handle_artifact_record({**session, "path": "chat.md"})
            self.assertEqual(default["item"]["activity_id"], "chat-default")
            zone = server.handle_zone_a(session)
            self.assertEqual(zone["activity_id"], "chat-default")
            self.assertIn("`chat.md`", zone["text"])

            server.handle_activity_create({"activity_class": "autonomous", "activity_id": "project"})
            server.handle_activity_enter({**session, "activity_id": "project"})
            server.handle_artifact_record({**session, "path": "project.md"})
            zone = server.handle_zone_a(session)
            self.assertEqual((zone["activity_id"], zone["activity_class"]), ("project", "autonomous"))
            self.assertIn("`project.md`", zone["text"])
            self.assertNotIn("`chat.md`", zone["text"])
            self.assertEqual(server.handle_artifact_list(session)["items"][0]["path"], "project.md")
            target = {**session, "activity_id": "chat-default"}
            self.assertEqual(server.handle_artifact_list(target)["items"][0]["path"], "chat.md")

            server.handle_activity_enter({**session, "mode": "roam"})
            for cls in ("autonomous", "router"):
                unbound = {**session, "activity_class": cls}
                zone = server.handle_zone_a(unbound)
                self.assertIsNone(zone["activity_id"])
                self.assertNotIn("`chat.md`", zone["text"])
                self.assertEqual(server.handle_artifact_list(unbound)["items"], [])
                with self.assertRaises(ValueError):
                    server.handle_artifact_record({**unbound, "path": "project.md"})
                explicit = {**unbound, "activity_id": "project"}
                self.assertEqual(server.handle_artifact_list(explicit)["items"][0]["path"], "project.md")
            (ws / "project.md").unlink()
            self.assertEqual(server.handle_artifact_list(explicit)["items"], [])
            self.assertNotIn("`project.md`", server.handle_zone_a(explicit)["text"])

    def test_filter_then_dedup_sort_and_cap(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            layout = WorkspaceLayout(ws)
            store = ArtifactIndexStore(layout, tz=timezone.utc)
            (ws / "docs").mkdir()
            (ws / "docs/shared.md").touch()
            (ws / "out").mkdir()
            (ws / "out/a.md").touch()

            # Record older shared entry and newer private entry for the same path -> act-a sees shared ts only
            store.record(path="docs/shared.md", activity_id="act-b", visibility="shared",
                         updated_at=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))
            store.record(path="docs/shared.md", activity_id="act-b", visibility="private",
                         updated_at=datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc))

            shown_a, _ = store.query_visible(activity_id="act-a")
            self.assertEqual(len(shown_a), 1)
            self.assertEqual(shown_a[0]["updated_at"], "2026-12-10T10:00:00+00:00")

            # Same path recorded twice for act-a deduplicates to newest
            store.record(path="out/a.md", activity_id="act-a",
                         updated_at=datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc))
            store.record(path="out/a.md", activity_id="act-a",
                         updated_at=datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc))
            for i in range(14):
                (ws / f"out/item-{i}.md").touch()
                store.record(path=f"out/item-{i}.md", activity_id="act-a",
                             updated_at=datetime(2026, 12, 1, 0, i, tzinfo=timezone.utc))

            shown, omitted = store.query_visible(activity_id="act-a")
            self.assertEqual(len(shown), 12)
            self.assertEqual(omitted, 4)
            # Newest first
            self.assertEqual(shown[0]["path"], "out/a.md")
            self.assertEqual(shown[0]["updated_at"], "2026-12-12T09:00:00+00:00")
            (ws / "out/a.md").unlink()
            shown, omitted = store.query_visible(activity_id="act-a")
            self.assertEqual((len(shown), omitted), (12, 3))
            self.assertEqual(shown[0]["path"], "docs/shared.md")

    def test_validation_rules(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            store = ArtifactIndexStore(WorkspaceLayout(ws))
            for bad in ("/abs.md", "../escape.md", "C:/win.md", ""):
                with self.assertRaises(ValueError):
                    store.record(path=bad, activity_id="act-a")
            with self.assertRaises(ValueError):
                store.record(path="ok.md", activity_id=None, visibility="private")
            with self.assertRaises(ValueError):
                store.record(path="ok.md", activity_id="act-a", visibility="public")


if __name__ == "__main__":
    unittest.main()
