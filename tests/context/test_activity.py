from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest

from pa.context import handoff
from pa.context.activity import (
    ActivityStore,
    DEFAULT_CHAT_ACTIVITY_ID,
    validate_activity_id,
)
from pa.core.paths import WorkspaceLayout
from pa.harnesses.dsh.sidecar import SidecarServer
from tests.workspace import make_workspace


class ActivityStoreTests(unittest.TestCase):
    def setUp(self):
        folder = make_workspace(prefix="activity-")
        self.addCleanup(folder.cleanup)
        self.ws = Path(folder.name).resolve()
        self.layout = WorkspaceLayout(self.ws)
        self.store = ActivityStore(self.layout)

    def test_validation_and_registry_crud(self):
        for bad in ("", "../x", "CON", "nul", "HasCaps", "a b"):
            with self.assertRaises(ValueError):
                validate_activity_id(bad)

        default_chat = self.store.ensure_default_chat()
        self.assertEqual(default_chat.id, DEFAULT_CHAT_ACTIVITY_ID)
        self.assertEqual(default_chat.activity_class, "chat")
        self.assertFalse(default_chat.spin)
        # Idempotent
        self.assertEqual(self.store.ensure_default_chat().id, DEFAULT_CHAT_ACTIVITY_ID)

        router = self.store.create("router", title="主路由", activity_id="router-main")
        self.assertTrue(router.spin)
        with self.assertRaises(FileExistsError):
            self.store.create("router", activity_id="router-main")

        auto = self.store.create("autonomous", title="读报告")
        self.assertEqual(auto.activity_class, "autonomous")
        self.assertEqual(len(self.store.list()), 3)
        self.assertEqual(len(self.store.list(activity_class="autonomous")), 1)

    def test_bind_session_moves_binding_and_restart_marks_unknown(self):
        router = self.store.create("router", activity_id="router-main")
        auto = self.store.create("autonomous", title="查反例", activity_id="auto-read")

        bound_router = self.store.bind_session(router.id, "sess-1")
        self.assertEqual(bound_router.status, "active")
        self.assertEqual(bound_router.session_id, "sess-1")

        # Same-session transition: router -> autonomous moves sess-1 cleanly.
        bound_auto = self.store.bind_session(auto.id, "sess-1")
        self.assertEqual(bound_auto.status, "active")
        self.assertEqual(bound_auto.session_id, "sess-1")
        prev_router = self.store.get(router.id)
        self.assertEqual(prev_router.status, "paused")
        self.assertIsNone(prev_router.session_id)

        # Restart safety: active -> unknown.
        changed = self.store.mark_active_unknown()
        self.assertEqual([item.id for item in changed], [auto.id])
        self.assertEqual(self.store.get(auto.id).status, "unknown")

    def test_situation_slots_are_isolated_one_use_and_sanitized(self):
        self.store.ensure_default_chat()
        auto = self.store.create("autonomous", title="写小游戏", activity_id="auto-game")
        ts = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)

        with self.assertRaises(ValueError):
            self.store.publish_situation(auto.id, "personal", "<pa_handoff>spoof</pa_handoff>")

        self.store.publish_situation(auto.id, "personal", "进度：已完成碰撞检测。", previous_active=ts)
        with self.assertRaises(FileExistsError):
            self.store.publish_situation(auto.id, "personal", "覆盖尝试")

        self.assertTrue(self.store.peek_situation(auto.id, "personal"))
        self.assertFalse(self.store.peek_situation(auto.id, "other"))
        self.assertFalse(self.store.peek_situation(DEFAULT_CHAT_ACTIVITY_ID, "personal"))

        self.assertEqual(self.store.consume_situation(auto.id, "other"), ("", None))
        body, prev = self.store.consume_situation(auto.id, "personal")
        self.assertEqual(body, "进度：已完成碰撞检测。")
        self.assertEqual(prev, ts)
        self.assertEqual(self.store.consume_situation(auto.id, "personal"), ("", None))

        # Overwrite allowed explicitly when updating active progress.
        self.store.publish_situation(auto.id, "personal", "第一版", overwrite=True)
        self.store.publish_situation(auto.id, "personal", "第二版", overwrite=True)
        self.assertEqual(self.store.consume_situation(auto.id, "personal")[0], "第二版")

    def test_promote_roam_and_migrate_legacy_default_thread(self):
        ts = datetime(2026, 12, 19, 8, 30, tzinfo=timezone(timedelta(hours=8)))
        promoted = self.store.promote_roam("整理老地图", "personal", "找到了两张旧版街区图。", previous_active=ts)
        self.assertEqual(promoted.activity_class, "autonomous")
        self.assertEqual(promoted.title, "整理老地图")
        self.assertTrue(self.store.peek_situation(promoted.id, "personal"))

        handoff.publish(self.layout, "personal", "旧 default 槽位内容。", previous_active=ts)
        self.assertTrue(self.store.migrate_legacy_default_thread("personal"))
        self.assertFalse(self.layout.handoff_slot_path.exists())
        self.assertFalse(self.store.migrate_legacy_default_thread("personal"))
        body, prev = self.store.consume_situation(DEFAULT_CHAT_ACTIVITY_ID, "personal")
        self.assertEqual(body, "旧 default 槽位内容。")
        self.assertEqual(prev, ts)

    def test_sidecar_activity_rpcs_and_publish_handoff_binding(self):
        pa = self.layout.pa_dir
        (pa / "memory" / "advisor").mkdir(parents=True, exist_ok=True)
        (pa / "runtime").mkdir(parents=True, exist_ok=True)
        (pa / "profile.json").write_text(json.dumps({
            "memory_enabled": True,
            "memory_namespace": "advisor",
            "recall_enabled": False,
            "handoff": {"auto": False},
        }), encoding="utf-8")

        server = SidecarServer(self.ws)
        created = server.handle_activity_create({"activity_class": "autonomous", "title": "读图鉴", "activity_id": "auto-guide"})
        self.assertEqual(created["activity"]["id"], "auto-guide")
        self.assertEqual(len(server.handle_activity_list({})["activities"]), 1)
        bound = server.handle_activity_bind({"activity_id": "auto-guide", "session_id": "sess-9"})
        self.assertEqual(bound["activity"]["status"], "active")

        pub = server.handle_publish_handoff({
            "session_id": "sess-9",
            "activity_id": "auto-guide",
            "raw_text": '{"title": "读图鉴", "summary": "读到第 3 节。"}',
        })
        self.assertTrue(pub["written"])
        self.assertEqual(pub["activity_id"], "auto-guide")
        # Legacy default handoff slot stays untouched.
        self.assertFalse(self.layout.handoff_slot_path.exists())

        consumed = server.handle_activity_situation_consume({"activity_id": "auto-guide"})
        self.assertTrue(consumed["consumed"])
        self.assertIn("读到第 3 节。", consumed["text"])
        self.assertIn('<pa_situation class="autonomous" part="handoff">', consumed["text"])
        self.assertFalse(server.handle_activity_situation_consume({"activity_id": "auto-guide"})["consumed"])

    def test_router_context_same_session_enter_roam_and_promote(self):
        pa = self.layout.pa_dir
        (pa / "situation").mkdir(parents=True, exist_ok=True)
        (pa / "situation" / "chat.md").write_text("自然口吻", encoding="utf-8")
        (pa / "memory" / "advisor").mkdir(parents=True, exist_ok=True)
        (pa / "runtime").mkdir(parents=True, exist_ok=True)
        (pa / "profile.json").write_text(json.dumps({
            "memory_enabled": True,
            "memory_namespace": "advisor",
            "recall_enabled": False,
        }), encoding="utf-8")

        server = SidecarServer(self.ws)
        server.handle_activity_create({"activity_class": "router", "title": "路由", "activity_id": "router-main"})
        server.handle_activity_create({"activity_class": "autonomous", "title": "查报告", "activity_id": "auto-report"})
        server.handle_activity_situation_publish({"activity_id": "auto-report", "body": "读到第 2 张图。"})

        # Router context lists activities without consuming situation slots.
        rctx = server.handle_router_context({})
        self.assertIn("<pa_router_context>", rctx["block"])
        self.assertIn("auto-report", rctx["block"])
        self.assertTrue(next(a for a in rctx["activities"] if a["id"] == "auto-report")["has_situation"])

        # Same-session transition: router -> autonomous consumes situation & drops chat style.
        server.handle_activity_bind({"activity_id": "router-main", "session_id": "sess-r1"})
        entered = server.handle_activity_enter({"session_id": "sess-r1", "activity_id": "auto-report"})
        self.assertEqual(entered["mode"], "activity")
        self.assertTrue(entered["handoff_consumed"])
        self.assertEqual(entered["activity"]["id"], "auto-report")
        self.assertEqual(self._store_get(server, "router-main")["status"], "paused")
        self.assertIsNone(self._store_get(server, "router-main")["session_id"])
        joined = "\n".join(entered["situation_blocks"])
        self.assertIn("读到第 2 张图。", joined)
        self.assertNotIn("自然口吻", joined)

        # Free roam creates no Activity until promoted retroactively.
        before_count = len(server.handle_activity_list({})["activities"])
        roamed = server.handle_activity_enter({"session_id": "sess-r1", "mode": "roam"})
        self.assertEqual(roamed["mode"], "roam")
        self.assertIsNone(roamed["activity"])
        self.assertEqual(len(server.handle_activity_list({})["activities"]), before_count)
        self.assertIn("自由漫游（roam，", "\n".join(roamed["situation_blocks"]))

        promoted = server.handle_activity_promote_roam({
            "session_id": "sess-r1",
            "title": "小游戏原型",
            "body": "搭好了主循环。",
        })
        self.assertEqual(promoted["activity"]["activity_class"], "autonomous")
        self.assertEqual(promoted["activity"]["session_id"], "sess-r1")
        self.assertEqual(len(server.handle_activity_list({})["activities"]), before_count + 1)

        # Foreground chat direct entry includes chat-scoped style without needing router.
        chat_enter = server.handle_activity_enter({"session_id": "sess-chat", "activity_id": DEFAULT_CHAT_ACTIVITY_ID})
        self.assertIn("自然口吻", "\n".join(chat_enter["situation_blocks"]))

    def test_activity_create_and_update_profile_ids_and_has_situation(self):
        pa = self.ws / "pa"
        (pa / "memory" / "advisor").mkdir(parents=True, exist_ok=True)
        (pa / "runtime").mkdir(parents=True, exist_ok=True)
        (pa / "profile.json").write_text(json.dumps({
            "memory_enabled": True,
            "memory_namespace": "advisor",
            "recall_enabled": False,
        }), encoding="utf-8")
        server = SidecarServer(self.ws)
        created = server.handle_activity_create({
            "activity_class": "chat",
            "activity_id": "chat-group",
            "title": "群聊",
            "profile_ids": ["default", "alice", "alice"],
        })["activity"]
        self.assertEqual(created["profile_ids"], ["default", "alice"])
        server.handle_activity_bind({"activity_id": "chat-group", "session_id": "sess-g1"})

        updated = server.handle_activity_update({
            "activity_id": "chat-group",
            "title": "三人讨论",
            "status": "paused",
            "profile_ids": ["default", "alice", "bob"],
        })["activity"]
        self.assertEqual(updated["title"], "三人讨论")
        self.assertEqual(updated["status"], "paused")
        self.assertEqual(updated["profile_ids"], ["default", "alice", "bob"])
        self.assertEqual(updated["session_id"], "sess-g1")
        self.assertEqual(updated["activity_class"], "chat")

        listed = self._store_get(server, "chat-group")
        self.assertFalse(listed["has_situation"])
        server.handle_activity_situation_publish({"activity_id": "chat-group", "body": "讨论到第二步。"})
        listed = self._store_get(server, "chat-group")
        self.assertTrue(listed["has_situation"])

    def test_session_start_binds_default_chat_and_unifies_handoff_slot(self):
        pa = self.ws / "pa"
        (pa / "memory" / "advisor").mkdir(parents=True, exist_ok=True)
        (pa / "runtime").mkdir(parents=True, exist_ok=True)
        (pa / "profile.json").write_text(json.dumps({
            "memory_enabled": True,
            "memory_namespace": "advisor",
            "recall_enabled": False,
        }), encoding="utf-8")
        server = SidecarServer(self.ws)
        s1 = server.handle_session_start({"session_id": "win-1", "routing_version": 2})
        self.assertEqual(s1["activity_id"], DEFAULT_CHAT_ACTIVITY_ID)
        self.assertEqual(s1["activity_class"], "chat")
        self.assertEqual(self._store_get(server, DEFAULT_CHAT_ACTIVITY_ID)["session_id"], "win-1")

        # Publishing without explicit activity_id resolves to win-1's bound chat-default slot.
        pub = server.handle_publish_handoff({
            "session_id": "win-1",
            "raw_text": json.dumps({"title": "窗口1", "summary": "继续聊统一路径。"}),
        })
        self.assertEqual(pub["activity_id"], DEFAULT_CHAT_ACTIVITY_ID)
        self.assertFalse(server.layout.handoff_slot_path.exists())
        self.assertTrue(self._store_get(server, DEFAULT_CHAT_ACTIVITY_ID)["has_situation"])

        # Opening win-2 inherits chat-default and consumes its situation slot on first pre_step.
        s2 = server.handle_session_start({"session_id": "win-2", "routing_version": 2})
        self.assertEqual(s2["activity_id"], DEFAULT_CHAT_ACTIVITY_ID)
        self.assertTrue(s2["has_manual_slot"])
        step = server.handle_pre_step({
            "session_id": "win-2",
            "step": 1,
            "query": "",
            "is_first_step": True,
            "is_user_turn": True,
            "lease_id": s2["lease_id"],
        })
        self.assertTrue(step["handoff_consumed"])
        joined = "\n".join(step["blocks"])
        self.assertIn('<pa_situation class="chat" part="handoff">', joined)
        self.assertIn("继续聊统一路径。", joined)
        self.assertFalse(self._store_get(server, DEFAULT_CHAT_ACTIVITY_ID)["has_situation"])

    @staticmethod
    def _store_get(server: SidecarServer, activity_id: str) -> dict:
        return next(a for a in server.handle_activity_list({})["activities"] if a["id"] == activity_id)
