"""Tests for the DeepSeek Harness (dsh) adapter and stdio sidecar."""

from datetime import date, datetime, timezone
import io
import json
from pathlib import Path
from tests.workspace import make_workspace
import unittest

from pa.context import handoff
from pa.core.paths import WorkspaceLayout
from pa.harnesses.dsh.attach import DshHarness
from pa.harnesses.ownership import host_marker_path, read_host_marker
from pa.harnesses.dsh.sidecar import SidecarServer


def _init_pa_workspace(root: Path, *, recall_enabled: bool = True, extract_enabled: bool = True) -> Path:
    pa = root / "pa"
    (pa / "situation").mkdir(parents=True, exist_ok=True)
    (pa / "situation" / "chat.md").write_text("说话自然直接。", encoding="utf-8")
    (pa / "self.md").write_text("熟悉展厅。", encoding="utf-8")
    (pa / "memory" / "advisor").mkdir(parents=True, exist_ok=True)
    (pa / "memory" / "advisor" / "profile.md").write_text("职业：讲解员", encoding="utf-8")
    (pa / "runtime").mkdir(parents=True, exist_ok=True)
    profile = {
        "memory_enabled": True,
        "memory_namespace": "advisor",
        "recall_enabled": recall_enabled,
        "timezone": "+08:00",
        "extract": {"enabled": extract_enabled, "provider": "harness", "min_turns": 1},
        "handoff": {"auto": True},
    }
    (pa / "profile.json").write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    return root


def _init_dsh_profile(profile_dir: Path) -> Path:
    profile_dir.mkdir(parents=True, exist_ok=True)
    pkg = {
        "name": "dsh-profile-desktop",
        "private": True,
        "dependencies": {},
        "dsh": {"profile": {"bundles": ["@deepseek-ai/dsh-base"]}},
    }
    (profile_dir / "package.json").write_text(json.dumps(pkg, indent=2), encoding="utf-8")
    (profile_dir / "node_modules" / "@local" / "pa-dsh-bundle").mkdir(parents=True, exist_ok=True)
    return profile_dir


class DshAttachTests(unittest.TestCase):
    def test_failed_takeover_preserves_owner_and_handoff(self) -> None:
        with make_workspace() as tmp:
            root = Path(tmp)
            ws = _init_pa_workspace(root / "ws")
            layout = WorkspaceLayout(ws)
            host_marker_path(layout).write_text('{"harness":"antigravity"}', encoding="utf-8")
            handoff.publish(layout, "advisor", "pending")
            before = layout.handoff_slot_path.read_bytes()
            harness = DshHarness(profile_dir=root / "missing", run_pnpm=False)
            with self.assertRaisesRegex(ValueError, "package.json not found"):
                harness.attach(ws, takeover=True)
            self.assertEqual(read_host_marker(layout), "antigravity")
            self.assertEqual(layout.handoff_slot_path.read_bytes(), before)

    def test_same_host_reattach_preserves_handoff(self) -> None:
        with make_workspace() as tmp:
            root = Path(tmp)
            ws = _init_pa_workspace(root / "ws")
            harness = DshHarness(profile_dir=_init_dsh_profile(root / "profile"), run_pnpm=False)
            harness.attach(ws)
            layout = WorkspaceLayout(ws)
            handoff.publish(layout, "advisor", "pending")
            harness.attach(ws, takeover=True)
            harness.verify(ws)
            self.assertEqual(handoff.consume(layout, "advisor"), "pending")

    def test_attach_verify_detach_and_preemption(self) -> None:
        with make_workspace() as tmp:
            root = Path(tmp)
            ws = _init_pa_workspace(root / "ws")
            profile_dir = _init_dsh_profile(root / "dsh-profile")
            harness = DshHarness(profile_dir=profile_dir, run_pnpm=False)

            linked = harness.attach(ws)
            self.assertTrue(linked.exists())
            self.assertEqual(read_host_marker(WorkspaceLayout(ws)), "dsh")
            harness.verify(ws)

            # Simulate a residual plugin dir existing; dsh attach must reject without takeover.
            harness.detach(ws)
            self.assertIsNone(read_host_marker(WorkspaceLayout(ws)))
            legacy_dir = ws / ".agents" / "plugins" / "pa-memory-0123456789abcdef"
            legacy_dir.mkdir(parents=True)
            with self.assertRaises(ValueError):
                harness.attach(ws)

            # With takeover=True, single-slot runtime files are cleared while memory/persona stay intact.
            slot = WorkspaceLayout(ws).handoff_slot_path
            slot.write_text('{"namespace":"advisor","body":"old"}', encoding="utf-8")
            harness.attach(ws, takeover=True)
            self.assertFalse(slot.exists())
            self.assertTrue((ws / "pa" / "memory" / "advisor" / "profile.md").is_file())
            self.assertEqual(read_host_marker(WorkspaceLayout(ws)), "dsh")


class DshSidecarTests(unittest.TestCase):
    def test_runtime_status_is_read_only_and_does_not_disclose_contents(self) -> None:
        from pa.memory import index

        with make_workspace() as tmp:
            ws = _init_pa_workspace(Path(tmp) / "ws")
            layout = WorkspaceLayout(ws)
            output = io.StringIO()
            server = SidecarServer(ws, stdin=io.StringIO(), stdout=output)
            self.addCleanup(server._executor.shutdown)
            before = set(ws.rglob("*"))
            server._dispatch({"id": "test", "method": "runtime_status", "params": {"session_id": "A"}})
            self.assertEqual(json.loads(output.getvalue())["result"], {
                "memory_enabled": True, "namespace": "advisor", "recall_enabled": True,
                "index_status": "missing", "schedule_count": 0, "next_wake": None,
                "pending_handoff": False,
            })
            self.assertEqual(set(ws.rglob("*")), before)

            path = layout.memory_dir / "_state" / "index.sqlite"
            path.parent.mkdir()
            index.connect(path).close()
            layout.schedules_path.write_text(json.dumps({"schedules": [
                {"id": "a", "kind": "once", "next_run_at": "2030-01-03T00:00:00+00:00"},
                {"id": "b", "kind": "once", "next_run_at": "2030-01-02T00:00:00+00:00", "note": "PRIVATE"},
                {"id": "c", "kind": "once", "next_run_at": "2030-01-01T00:00:00+00:00", "status": "paused"},
            ]}), encoding="utf-8")
            handoff.publish(layout, "advisor", "PRIVATE")
            before = {p: p.read_bytes() for p in ws.rglob("*") if p.is_file()}
            status = server.handle_runtime_status({"session_id": "A"})
            self.assertEqual(status["index_status"], "readable")
            self.assertEqual(status["schedule_count"], 2)
            self.assertEqual(status["next_wake"], "2030-01-02T08:00:00+08:00")
            self.assertTrue(status["pending_handoff"])
            self.assertNotIn("PRIVATE", json.dumps(status))
            self.assertEqual({p: p.read_bytes() for p in ws.rglob("*") if p.is_file()}, before)

            path.write_bytes(b"broken")
            layout.schedules_path.write_bytes(b"broken")
            layout.handoff_slot_path.write_bytes(b"broken")
            status = server.handle_runtime_status({"session_id": "A"})
            self.assertEqual(status["index_status"], "error")
            self.assertIsNone(status["schedule_count"])
            self.assertIsNone(status["pending_handoff"])

    def test_runtime_status_observes_only_bound_activity_without_consuming(self) -> None:
        with make_workspace() as tmp:
            ws = _init_pa_workspace(Path(tmp) / "ws", recall_enabled=False)
            server = SidecarServer(ws, stdin=io.StringIO(), stdout=io.StringIO())
            self.addCleanup(server._executor.shutdown)
            aid = server._activities.ensure_default_chat().id
            server._activities.bind_session(aid, "A")
            server._activities.publish_situation(aid, "advisor", "pending")
            self.assertFalse(server.handle_runtime_status({"session_id": "B"})["pending_handoff"])
            self.assertTrue(server.handle_runtime_status({"session_id": "A"})["pending_handoff"])
            self.assertEqual(server._activities.consume_situation(aid, "advisor")[0], "pending")

    def test_running_legacy_bridge_can_restart_sidecar_before_upgrade(self) -> None:
        with make_workspace() as tmp:
            ws = _init_pa_workspace(Path(tmp) / "ws", recall_enabled=False)
            server = SidecarServer(ws, stdin=io.StringIO(), stdout=io.StringIO())
            try:
                server.handle_session_start({"session_id": "old"})
                handoff.publish(WorkspaceLayout(ws), "advisor", "pending")
                request = {"session_id": "old", "is_first_step": True}
                self.assertTrue(server.handle_pre_step(request)["handoff_consumed"])
                lease = server.handle_session_start({"session_id": "new", "routing_version": 2})
                self.assertTrue(lease["verify_legacy"])
                handoff.publish(WorkspaceLayout(ws), "advisor", "new slot")
                request.update(session_id="new")
                self.assertFalse(server.handle_pre_step(request)["handoff_consumed"])
                request.update(lease_id=lease["lease_id"])
                self.assertTrue(server.handle_pre_step(request)["handoff_consumed"])
            finally:
                server._executor.shutdown(wait=True)

    def test_stale_claim_cannot_consume_manual_or_inline_handoff(self) -> None:
        with make_workspace() as tmp:
            ws = _init_pa_workspace(Path(tmp) / "ws", recall_enabled=False)
            server = SidecarServer(ws, stdin=io.StringIO(), stdout=io.StringIO())
            try:
                first = server.handle_session_start({"routing_version": 2, "session_id": "a"})
                second = server.handle_session_start({"routing_version": 2, "session_id": "c"})
                self.assertFalse(server.handle_session_start({"routing_version": 2, "session_id": "a"})["claimed"])
                self.assertFalse(server.handle_session_start({"routing_version": 2, "session_id": "c"})["claimed"])
                handoff.publish(WorkspaceLayout(ws), "advisor", "manual")
                req = {"session_id": "a", "lease_id": first["lease_id"],
                       "is_first_step": True, "inline_handoff": "stale"}
                self.assertFalse(server.handle_pre_step(req)["handoff_consumed"])
                req.update(session_id="c", lease_id=second["lease_id"])
                result = server.handle_pre_step(req)
                self.assertIn("manual", "".join(result["blocks"]))
                self.assertNotIn("stale", "".join(result["blocks"]))
                self.assertFalse(server.handle_pre_step(req)["handoff_consumed"])
            finally:
                server._executor.shutdown(wait=True)

    def test_deferred_claim_rotates_token_and_preserves_next_manual_slot(self) -> None:
        with make_workspace() as tmp:
            ws = _init_pa_workspace(Path(tmp) / "ws", recall_enabled=False)
            server = SidecarServer(ws, stdin=io.StringIO(), stdout=io.StringIO())
            try:
                claim = server.handle_session_start({"routing_version": 2, "session_id": "c"})
                first = server.handle_pre_step({"session_id": "c", "is_first_step": True,
                                                "lease_id": claim["lease_id"], "await_inline": True})
                self.assertTrue(first["late_token"])
                self.assertNotEqual(first["late_token"], claim["lease_id"])
                handoff.publish(WorkspaceLayout(ws), "advisor", "manual-next")
                late = {"session_id": "c", "step": 2, "late_handoff": True,
                        "inline_handoff": "late-summary", "lease_id": claim["lease_id"]}
                self.assertFalse(server.handle_pre_step(late)["handoff_consumed"])
                late["lease_id"] = first["late_token"]
                self.assertIn("late-summary", server.handle_pre_step(late)["blocks"])
                self.assertFalse(server.handle_pre_step(late)["handoff_consumed"])
                d = server.handle_session_start({"routing_version": 2, "session_id": "d"})
                reply = server.handle_pre_step({"session_id": "d", "is_first_step": True, "lease_id": d["lease_id"]})
                self.assertIn("manual-next", "".join(reply["blocks"]))
            finally:
                server._executor.shutdown(wait=True)

    def test_interleaved_workspaces_keep_independent_sessions_and_handoffs(self) -> None:
        with make_workspace() as tmp:
            servers = []
            try:
                for name in ("left", "right"):
                    ws = _init_pa_workspace(Path(tmp) / name, recall_enabled=False)
                    server = SidecarServer(ws, stdin=io.StringIO(), stdout=io.StringIO())
                    servers.append(server)
                    first = server.handle_session_start({"routing_version": 2, "session_id": name})
                    self.assertIsNone(first["previous_session_id"])
                    handoff.publish(WorkspaceLayout(ws), "advisor", f"from-{name}")
                for server, name, other in zip(servers, ("left", "right"), ("right", "left")):
                    second = server.handle_session_start({"routing_version": 2, "session_id": "next"})
                    self.assertEqual(second["previous_session_id"], name)
                    params = {"lease_id": second["lease_id"], "session_id": "next", "step": 1, "query": "", "is_first_step": True}
                    blocks = "\n".join(server.handle_pre_step(params)["blocks"])
                    self.assertIn(f"from-{name}", blocks)
                    self.assertNotIn(f"from-{other}", blocks)
                    self.assertFalse(server.handle_pre_step(params)["handoff_consumed"])
            finally:
                for server in servers:
                    server._executor.shutdown(wait=True)

    def test_zone_a_pre_step_and_all_nine_tools(self) -> None:
        with make_workspace() as tmp:
            ws = _init_pa_workspace(Path(tmp) / "ws")
            layout = WorkspaceLayout(ws)
            handoff.publish(layout, "advisor", "上次聊到 DSH 接入方案。", previous_active=datetime.now(timezone.utc))

            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            try:
                z = server.handle_zone_a()
                self.assertIn("说话自然直接", z["text"])
                self.assertIn('<pa_situation class="chat" part="profile" profile_id="default">', z["text"])
                self.assertIn('<pa_interface kind="protocol">', z["text"])
                self.assertIn("职业：讲解员", z["text"])
                self.assertEqual(server.handle_zone_a(), z)

                s1 = server.handle_session_start({"routing_version": 2, "session_id": "sess-1"})
                self.assertIsNone(s1["previous_session_id"])
                s2 = server.handle_session_start({"routing_version": 2, "session_id": "sess-2"})
                self.assertEqual(s2["previous_session_id"], "sess-1")

                # Add a memory via tool_call, then recall it in pre_step.
                added = server.handle_tool_call({
                    "name": "memory_add",
                    "arguments": {
                        "title": "喜欢收集纪念章",
                        "content": "用户参观展览时喜欢收集纪念章。",
                        "type": "preference",
                        "decay_policy": "normal",
                    },
                })
                self.assertEqual(added["status"], "added")
                tid = added["target_id"]

                # Test all remaining 8 tools.
                self.assertGreaterEqual(len(server.handle_tool_call({"name": "memory_search", "arguments": {"query": "纪念章"}})["entries"]), 1)
                self.assertEqual(server.handle_tool_call({"name": "memory_update", "arguments": {"target_id": tid, "replacement_content": "喜欢收集花卉主题纪念章。"}})["status"], "applied")
                self.assertIn("讲解员", server.handle_tool_call({"name": "memory_profile_get", "arguments": {}})["content"])
                self.assertEqual(server.handle_tool_call({"name": "memory_profile_set", "arguments": {"content": "职业：植物园讲解员"}})["status"], "updated")
                self.assertIn("days", server.handle_tool_call({"name": "memory_daily_search", "arguments": {"query": ""}}))
                self.assertIn("熟悉展厅", server.handle_tool_call({"name": "self_get", "arguments": {}})["content"])
                self.assertEqual(server.handle_tool_call({"name": "self_set", "arguments": {"content": "熟悉展厅和花园。"}})["status"], "updated")
                self.assertEqual(server.handle_tool_call({"name": "memory_delete", "arguments": {"target_id": tid}})["action"], "delete")

                # pre_step on first step consumes handoff + injects <pa_time>.
                p1 = server.handle_pre_step({"lease_id": s2["lease_id"], "session_id": "sess-2", "step": 1, "query": "今天继续吧", "is_first_step": True})
                self.assertTrue(p1["handoff_consumed"])
                joined = "\n".join(p1["blocks"])
                self.assertIn('<pa_situation class="chat" part="handoff">', joined)
                self.assertIn("<pa_time>", joined)

                # Second step no longer has handoff.
                p2 = server.handle_pre_step({"session_id": "sess-2", "step": 2, "query": "好的", "is_first_step": False})
                self.assertFalse(p2["handoff_consumed"])
            finally:
                server._executor.shutdown(wait=False)

    def test_in_session_handoff_instruction_and_publish(self):
        with make_workspace() as raw_ws:
            ws = Path(raw_ws)
            _init_pa_workspace(ws, recall_enabled=False, extract_enabled=False)
            server = SidecarServer(ws)
            try:
                instr = server.handle_handoff_instruction({"session_id": "s-main"})
                self.assertEqual(instr["namespace"], "advisor")
                self.assertIn("memory_add", instr["prompt"])
                self.assertIn("self_set", instr["prompt"])

                # Fenced JSON with accidental injection tag stripped and overwritten cleanly.
                raw = '```json\n{"title": "  「测试标题」 ", "summary": "保留正文 <pa_memory>ignored</pa_memory> 尾段"}\n```'
                pub1 = server.handle_publish_handoff({"session_id": "s-main", "raw_text": raw})
                self.assertTrue(pub1["written"])
                self.assertEqual(pub1["title"], "测试标题")

                # Re-running replaces the existing manual slot.
                pub2 = server.handle_publish_handoff({
                    "session_id": "s-main",
                    "raw_text": '{"title":"新标题","summary":"覆盖后的便签"}',
                })
                self.assertTrue(pub2["written"])
                self.assertEqual(pub2["title"], "新标题")
                body = handoff.consume(server.layout, "advisor")
                self.assertEqual(body, "覆盖后的便签")

                # Invalid JSON must raise and not write slot.
                with self.assertRaises(ValueError):
                    server.handle_publish_handoff({"session_id": "s-main", "raw_text": "not json"})
                self.assertFalse(server.layout.handoff_slot_path.exists())

                # Inline-only auto handoff formats <pa_handoff> without touching the slot file.
                inline_res = server.handle_publish_handoff({
                    "session_id": "s-main",
                    "inline_only": True,
                    "raw_text": '{"title":"无感标题","summary":"无感交接正文"}',
                })
                self.assertFalse(inline_res["written"])
                self.assertEqual(inline_res["title"], "无感标题")
                self.assertIn('<pa_situation class="chat" part="handoff">', inline_res["inline_handoff"])
                self.assertIn("无感交接正文", inline_res["inline_handoff"])
                self.assertFalse(server.layout.handoff_slot_path.exists())

                # Flush mode parses title only and never creates a handoff slot.
                flush_instr = server.handle_handoff_instruction({"session_id": "s-opt", "mode": "flush"})
                self.assertEqual(flush_instr["mode"], "flush")
                self.assertIn("不要", flush_instr["prompt"])
                flush_res = server.handle_publish_handoff({
                    "session_id": "s-opt",
                    "mode": "flush",
                    "raw_text": '{"title":"仅落盘标题"}',
                })
                self.assertFalse(flush_res["written"])
                self.assertEqual(flush_res["title"], "仅落盘标题")
                self.assertFalse(server.layout.handoff_slot_path.exists())
            finally:
                server._executor.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
