"""Isolated acceptance tests for per-profile dynamic counterpart situations."""

import io
import json
from pathlib import Path
import unittest

from pa.context import situation
from pa.context.counterpart import CounterpartSituationStore, validate_profile_id
from pa.core.paths import WorkspaceLayout
from pa.core.profile import load_profile
from pa.harnesses.dsh.sidecar import SidecarServer
from pa.memory.store import MemoryStore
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


class CounterpartSituationTests(unittest.TestCase):
    def test_same_topic_isolated_across_profiles(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            profile = load_profile(ws)
            store = CounterpartSituationStore(profile.layout, "advisor", tz=profile.tz)

            store.upsert("default", topic="展览", summary="Mira 在修订展览手册。", confirmed_at="2026-12-10")
            store.upsert("alice", topic="展览", summary="Alice 准备开幕式花束。", confirmed_at="2026-12-12")

            chat_default = "\n".join(situation.situation_steps(profile, "chat", profile_id="default"))
            self.assertIn('part="counterpart" profile_id="default"', chat_default)
            self.assertIn("Mira 在修订展览手册", chat_default)
            self.assertNotIn("Alice 准备开幕式花束", chat_default)

            chat_alice = "\n".join(situation.situation_steps(profile, "chat", profile_id="alice"))
            self.assertIn('part="counterpart" profile_id="alice"', chat_alice)
            self.assertIn("Alice 准备开幕式花束", chat_alice)
            self.assertNotIn("Mira 在修订展览手册", chat_alice)

            chat_both = "\n".join(situation.situation_steps(profile, "chat", profile_ids=("default", "alice")))
            self.assertIn("Mira 在修订展览手册", chat_both)
            self.assertIn("Alice 准备开幕式花束", chat_both)

            # Updating default does not affect alice
            store.upsert("default", topic="展览", summary="Mira 已定稿展览手册。")
            self.assertEqual(store.list("alice")[0]["summary"], "Alice 准备开幕式花束。")

    def test_autonomous_and_router_never_inherit_chat_counterpart(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            try:
                server.handle_counterpart_situation_upsert({
                    "profile_id": "default",
                    "topic": "布展",
                    "summary": "正在整理展品标签。",
                })
                chat_zone = server.handle_zone_a({"activity_class": "chat"})
                self.assertIn("正在整理展品标签", chat_zone["text"])

                auto_zone = server.handle_zone_a({"activity_class": "autonomous"})
                self.assertNotIn("正在整理展品标签", auto_zone["text"])
                self.assertNotIn('part="counterpart"', auto_zone["text"])
                self.assertIn(
                    {"name": "counterpart_situation", "status": "na", "chars": 0},
                    auto_zone["manifest"],
                )

                router_zone = server.handle_zone_a({"activity_class": "router"})
                self.assertNotIn("正在整理展品标签", router_zone["text"])
                self.assertIn(
                    {"name": "counterpart_situation", "status": "na", "chars": 0},
                    router_zone["manifest"],
                )
            finally:
                server._executor.shutdown(wait=True)

    def test_rewording_preserves_confirmed_at_unless_explicit(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            profile = load_profile(ws)
            store = CounterpartSituationStore(profile.layout, "advisor", tz=profile.tz)

            created = store.upsert("default", topic="扩建", summary="展厅增大但展位没增加", confirmed_at="2026-12-01")
            self.assertEqual(created["confirmed_at"], "2026-12-01")

            polished = store.upsert("default", topic="扩建", summary="展厅扩建后展位数量仍未增加")
            self.assertEqual(polished["summary"], "展厅扩建后展位数量仍未增加")
            self.assertEqual(polished["confirmed_at"], "2026-12-01")

            reconfirmed = store.upsert("default", topic="扩建", summary="复核后仍如此", confirmed_at="2026-12-18")
            self.assertEqual(reconfirmed["confirmed_at"], "2026-12-18")

            today_confirmed = store.upsert("default", topic="扩建", summary="今日再次确认", confirm=True)
            self.assertNotEqual(today_confirmed["confirmed_at"], "")

    def test_archive_excludes_from_injection_without_deleting_memory(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            profile = load_profile(ws)
            mem = MemoryStore(profile.layout, tz=profile.tz)
            mem.add(
                namespace="advisor",
                title="巡展安排",
                content="Mira 下周有两场巡展。",
                type="fact",
                decay_policy="none",
                occurred_at="2026-12-10",
                side="person",
                profile_id="default",
            )
            people_path = profile.layout.memory_dir / "advisor" / "people" / "default.md"
            before_memory = people_path.read_text(encoding="utf-8")

            store = CounterpartSituationStore(profile.layout, "advisor", tz=profile.tz)
            store.upsert("default", topic="巡展", summary="下周有两场巡展。", confirmed_at="2026-12-10")
            archived = store.archive("default", topic="巡展")
            self.assertEqual(archived["status"], "archived")
            self.assertEqual(archived["confirmed_at"], "2026-12-10")

            # Excluded from active list and prompt injection
            self.assertEqual(store.list("default"), [])
            self.assertEqual(len(store.list("default", include_archived=True)), 1)
            chat_text = "\n".join(situation.situation_steps(profile, "chat", profile_id="default"))
            self.assertNotIn("下周有两场巡展", chat_text)

            # Historical memory file is completely untouched
            self.assertEqual(people_path.read_text(encoding="utf-8"), before_memory)

    def test_budget_cap_sanitization_and_profile_id_validation(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            profile = load_profile(ws)
            store = CounterpartSituationStore(profile.layout, "advisor", tz=profile.tz)

            for i in range(10):
                store.upsert("default", topic=f"t{i}", summary=f"状态 {i}")
            manifest: list[dict] = []
            text = "\n".join(situation.situation_steps(profile, "chat", profile_id="default", manifest=manifest))
            cp_row = next(r for r in manifest if r["name"] == "counterpart_situation")
            self.assertEqual(cp_row["omitted"], 2)
            self.assertIn("[t0]", text)
            self.assertNotIn("[t8]", text)

            # Tag injection is stripped
            cleaned = store.upsert("alice", topic="安全", summary="正常 <pa_memory>fake</pa_memory> 内容")
            self.assertEqual(cleaned["summary"], "正常 内容")

            for bad in ("../evil", "Alice", "con", "a/b"):
                with self.assertRaises(ValueError):
                    validate_profile_id(bad)


if __name__ == "__main__":
    unittest.main()
