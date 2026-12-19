"""Tests for allowlisted prompt assets (situation / guidance / interface)."""

import io
import json
from pathlib import Path
import unittest

from pa.context import handoff, situation
from pa.core.paths import WorkspaceLayout
from pa.core.profile import load_profile
from pa.harnesses.dsh.sidecar import SidecarServer
from pa.persona import assets as persona_assets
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


class PromptAssetsTests(unittest.TestCase):
    def test_zone_a_manifest_tracks_rendered_blocks_without_private_data(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            layout = WorkspaceLayout(ws)
            ns = layout.memory_dir / "advisor"
            ns.mkdir(parents=True)
            (ns / "profile.md").write_text("PRIVATE🦊", encoding="utf-8")
            (ns / "anchors.md").write_bytes(b"x" * 4097)
            layout.self_path.write_bytes(b"\xff")
            persona_assets.write_prompt_asset(layout, "situation/chat", "  \n")
            layout.recent_activity_path.parent.mkdir(parents=True, exist_ok=True)
            items = [{"activity_id": f"PRIVATE{i}", "brief": "PRIVATE"} for i in range(10)]
            layout.recent_activity_path.write_text(json.dumps({"items": items}), encoding="utf-8")
            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            try:
                zone = server.handle_zone_a()
                self.assertEqual(zone["activity_class"], "chat")
                rows = {row["name"]: row for row in zone["manifest"]}
                self.assertNotIn("PRIVATE", json.dumps(rows))
                self.assertEqual(rows["self"]["status"], "error")
                self.assertEqual(rows["anchors"]["status"], "budget")
                self.assertEqual(rows["situation/chat"]["status"], "empty")
                self.assertEqual(rows["profile"]["status"], "fallback")
                self.assertEqual(rows["preferences"]["status"], "missing")
                self.assertEqual(rows["recent_activity"]["omitted"], 2)
                self.assertNotIn("PRIVATE8", zone["text"])
                sizes = [row["chars"] for row in zone["manifest"] if row["chars"]]
                self.assertEqual(sum(sizes) + 2 * (len(sizes) - 1), len(zone["text"]))
                auto = server.handle_zone_a({"activity_class": "autonomous"})
                self.assertEqual(auto["activity_class"], "autonomous")
                self.assertIn({"name": "profile", "status": "na", "chars": 0}, auto["manifest"])
                self.assertNotIn("🦊", auto["text"])
            finally:
                server._executor.shutdown(wait=True)

    def test_missing_or_empty_assets_stay_neutral(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            layout = WorkspaceLayout(ws)
            profile = load_profile(ws)

            self.assertEqual(situation.situation_steps(profile, "autonomous"), ())
            self.assertEqual(situation.situation_steps(profile, "autonomous", include_roam=True), ())
            self.assertEqual(situation.situation_steps(profile, "router"), ())
            self.assertEqual(situation.guidance_steps(layout, "wake"), ())
            self.assertEqual(situation.guidance_steps(layout, "wake_tick"), ())
            self.assertEqual(situation.guidance_steps(layout, "handoff"), ())
            self.assertEqual(situation.guidance_steps(layout, "flush"), ())
            self.assertEqual(situation.interface_preferences_step(layout), "")

            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            try:
                z = server.handle_zone_a({"activity_class": "autonomous"})
                self.assertIn('<pa_interface kind="protocol">', z["text"])
                self.assertNotIn('<pa_interface kind="preferences"', z["text"])
                self.assertNotIn('<pa_guidance part="', z["text"])
                roam = server.handle_activity_enter({"session_id": "s-roam", "mode": "roam"})
                joined = "\n".join(roam["situation_blocks"])
                self.assertIn("自由漫游", joined)
                self.assertNotIn("可以随便探索或什么都不做", joined)
            finally:
                server._executor.shutdown(wait=True)

    def test_situation_roam_guidance_and_interface_injection(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            layout = WorkspaceLayout(ws)
            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            try:
                server.handle_prompt_assets_set({"key": "situation/autonomous", "content": "AUTONOMOUS_TONE"})
                server.handle_prompt_assets_set({"key": "situation/roam", "content": "ROAM_TONE"})
                server.handle_prompt_assets_set({"key": "situation/router", "content": "ROUTER_TONE"})
                server.handle_prompt_assets_set({"key": "guidance/wake", "content": "WAKE_GUIDE"})
                server.handle_prompt_assets_set({"key": "guidance/wake_tick", "content": "TICK_GUIDE"})
                server.handle_prompt_assets_set({"key": "guidance/handoff", "content": "HANDOFF_GUIDE"})
                server.handle_prompt_assets_set({"key": "guidance/brief", "content": "BRIEF_GUIDE"})
                server.handle_prompt_assets_set({"key": "guidance/memory", "content": "MEMORY_GUIDE"})
                server.handle_prompt_assets_set({"key": "interface/AGENTS", "content": "PREFS_TEXT"})

                # Hot reload in zone_a
                z_auto = server.handle_zone_a({"activity_class": "autonomous"})
                self.assertIn('<pa_situation class="autonomous" part="fixed" source="pa/situation/autonomous.md">', z_auto["text"])
                self.assertIn("AUTONOMOUS_TONE", z_auto["text"])
                self.assertIn('<pa_interface kind="protocol">', z_auto["text"])
                self.assertIn('<pa_interface kind="preferences" source="pa/interface/AGENTS.md">', z_auto["text"])
                self.assertIn("PREFS_TEXT", z_auto["text"])

                z_router = server.handle_zone_a({"activity_class": "router"})
                self.assertIn("ROUTER_TONE", z_router["text"])
                self.assertNotIn("AUTONOMOUS_TONE", z_router["text"])

                # roam stacks on top of autonomous
                roam = server.handle_activity_enter({"session_id": "s-roam", "mode": "roam"})
                roam_text = "\n".join(roam["situation_blocks"])
                self.assertIn("AUTONOMOUS_TONE", roam_text)
                self.assertIn("ROAM_TONE", roam_text)
                self.assertIn('source="pa/situation/roam.md"', roam_text)

                # wake includes wake + brief (option A)
                wake_g = server.handle_guidance_render({"kind": "wake"})
                self.assertIn("WAKE_GUIDE", wake_g["text"])
                self.assertIn("BRIEF_GUIDE", wake_g["text"])
                self.assertNotIn("TICK_GUIDE", wake_g["text"])

                tick_g = server.handle_guidance_render({"kind": "wake_tick"})
                self.assertIn("TICK_GUIDE", tick_g["text"])
                self.assertNotIn("WAKE_GUIDE", tick_g["text"])

                # handoff includes memory + handoff + brief; flush includes only memory
                ho_prompt = server.handle_handoff_instruction({"mode": "handoff"})["prompt"]
                self.assertIn("MEMORY_GUIDE", ho_prompt)
                self.assertIn("HANDOFF_GUIDE", ho_prompt)
                self.assertIn("BRIEF_GUIDE", ho_prompt)

                fl_prompt = server.handle_handoff_instruction({"mode": "flush"})["prompt"]
                self.assertIn("MEMORY_GUIDE", fl_prompt)
                self.assertNotIn("HANDOFF_GUIDE", fl_prompt)
                self.assertNotIn("BRIEF_GUIDE", fl_prompt)

                # Runtime edit takes effect immediately
                server.handle_prompt_assets_set({"key": "guidance/wake", "content": "WAKE_UPDATED"})
                wake_g2 = server.handle_guidance_render({"kind": "wake"})
                self.assertIn("WAKE_UPDATED", wake_g2["text"])
                self.assertNotIn("WAKE_GUIDE", wake_g2["text"])

                # Clearing removes injected block
                server.handle_prompt_assets_set({"key": "interface/AGENTS", "content": ""})
                z_cleared = server.handle_zone_a({"activity_class": "autonomous"})
                self.assertNotIn('<pa_interface kind="preferences"', z_cleared["text"])
            finally:
                server._executor.shutdown(wait=True)

    def test_allowlist_and_locked_blocks_enforced(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            layout = WorkspaceLayout(ws)
            for bad in ("../outside", "memory/advisor/profile", "profile.json", "runtime/schedules", "interface/other"):
                with self.assertRaises(ValueError):
                    persona_assets.normalize_prompt_asset_key(bad)
            with self.assertRaises(ValueError):
                persona_assets.write_prompt_asset(layout, "../evil", "nope")

            # PA:LOCKED protection (pre-existing locked block written by human/host)
            locked_path = layout.pa_dir / "situation" / "autonomous.md"
            locked_path.parent.mkdir(parents=True, exist_ok=True)
            locked_block = "<!-- PA:LOCKED:START -->\nKEEP\n<!-- PA:LOCKED:END -->"
            locked_path.write_text(f"{locked_block}\nbody", encoding="utf-8")
            with self.assertRaises(ValueError):
                persona_assets.write_prompt_asset(layout, "situation/autonomous", "tampered")
            persona_assets.write_prompt_asset(layout, "situation/autonomous", f"{locked_block}\nupdated body")
            self.assertIn("updated body", persona_assets.read_prompt_asset(layout, "situation/autonomous"))

            # handoff sanitizer strips <pa_guidance>
            cleaned = handoff._body_parts("before <pa_guidance part=\"wake\">secret</pa_guidance> after")
            self.assertEqual(cleaned, ("before", "after"))

    def test_guidance_contract_matrix_and_diagnostics(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            layout = WorkspaceLayout(ws)
            gdir = layout.pa_dir / "guidance"
            gdir.mkdir(parents=True, exist_ok=True)
            # missing: guidance/wake.md not created
            (gdir / "brief.md").write_text("", encoding="utf-8")           # empty
            (gdir / "wake_tick.md").write_text("   \n\t  ", encoding="utf-8")  # whitespace-only
            (gdir / "handoff.md").write_bytes(b"\xff\xfe")                 # invalid utf-8 (error)
            (gdir / "memory.md").write_bytes(b"a" * (persona_assets.MAX_ASSET_BYTES + 1))  # oversized (budget)

            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            try:
                wake_res = server.handle_guidance_render({"kind": "wake"})
                self.assertEqual(wake_res["blocks"], [])
                wake_rows = {r["name"]: r for r in wake_res["manifest"]}
                self.assertEqual(wake_rows["guidance/wake"]["status"], "missing")
                self.assertEqual(wake_rows["guidance/brief"]["status"], "empty")

                tick_res = server.handle_guidance_render({"kind": "wake_tick"})
                self.assertEqual(tick_res["blocks"], [])
                self.assertEqual(tick_res["manifest"][0]["status"], "empty")

                ho_res = server.handle_handoff_instruction({"mode": "handoff"})
                ho_rows = {r["name"]: r for r in ho_res["guidance_manifest"]}
                self.assertEqual(ho_rows["guidance/memory"]["status"], "budget")
                self.assertEqual(ho_rows["guidance/handoff"]["status"], "error")
                self.assertEqual(ho_rows["guidance/brief"]["status"], "empty")
                self.assertIn("仅允许调用以下工具", ho_res["prompt"])
                self.assertNotIn('<pa_guidance part="', ho_res["prompt"])

                # prompt_assets_get distinguishes unreadable/oversized from empty
                get_err = server.handle_prompt_assets_get({"key": "guidance/handoff"})
                self.assertTrue(get_err["exists"])
                self.assertEqual(get_err["status"], "error")
                self.assertEqual(get_err["content"], "")
                self.assertTrue(get_err.get("error"))

                get_big = server.handle_prompt_assets_get({"key": "guidance/memory"})
                self.assertTrue(get_big["exists"])
                self.assertEqual(get_big["status"], "budget")
                self.assertEqual(get_big["content"], "")
                self.assertTrue(get_big.get("error"))

                get_ws = server.handle_prompt_assets_get({"key": "guidance/wake_tick"})
                self.assertEqual(get_ws["status"], "empty")
                self.assertEqual(get_ws["content"], "")

                get_missing = server.handle_prompt_assets_get({"key": "guidance/wake"})
                self.assertFalse(get_missing["exists"])
                self.assertEqual(get_missing["status"], "missing")

                # Unreadable files were not silently rewritten
                self.assertEqual((gdir / "handoff.md").read_bytes(), b"\xff\xfe")
                self.assertEqual((gdir / "memory.md").stat().st_size, persona_assets.MAX_ASSET_BYTES + 1)

                # Failures were logged for diagnostics
                log_text = (layout.runtime_dir / "worker.log").read_text(encoding="utf-8")
                self.assertIn("guidance_error kind=handoff asset=guidance/handoff", log_text)
                self.assertIn("guidance_budget kind=handoff asset=guidance/memory", log_text)

                # Unreadable files refuse silent overwrite via prompt_asset_set (protects potential PA:LOCKED blocks)
                with self.assertRaises(UnicodeDecodeError):
                    server.handle_prompt_assets_set({"key": "guidance/handoff", "content": "overwrite attempt"})
                self.assertEqual((gdir / "handoff.md").read_bytes(), b"\xff\xfe")

                # Deep custom rewrite on a valid asset is emitted verbatim inside <pa_guidance>
                custom = "## 自定义唤醒准则\n- 只记录未完成的反例和出处。\n- 可以不写总结。"
                server.handle_prompt_assets_set({"key": "guidance/wake", "content": custom})
                wake_res2 = server.handle_guidance_render({"kind": "wake"})
                self.assertIn(custom, wake_res2["text"])
                self.assertIn('source="pa/guidance/wake.md"', wake_res2["text"])
            finally:
                server._executor.shutdown(wait=True)

    def test_failed_handoff_publish_preserves_existing_valid_slot(self) -> None:
        with make_workspace() as tmp:
            ws = _init_ws(Path(tmp) / "ws")
            layout = WorkspaceLayout(ws)
            server = SidecarServer(ws, stdin=io.StringIO(""), stdout=io.StringIO())
            try:
                first = server.handle_publish_handoff({
                    "session_id": "s-1",
                    "raw_text": json.dumps({"title": "第一窗", "summary": "有效交接正文"}),
                })
                self.assertTrue(first["written"])
                self.assertTrue(layout.handoff_slot_path.is_file())

                # Invalid raw_text (empty summary after sanitization) must NOT delete existing valid slot
                with self.assertRaises(ValueError):
                    server.handle_publish_handoff({
                        "session_id": "s-2",
                        "raw_text": json.dumps({"title": "坏输出", "summary": "<pa_memory>only</pa_memory>"}),
                    })
                # Direct publish with injected tag / overwrite=True must NOT delete existing valid slot
                with self.assertRaises(ValueError):
                    handoff.publish(layout, "advisor", "<pa_handoff>bad</pa_handoff>", overwrite=True)

                # Direct publish with overwrite=False still refuses to clobber
                with self.assertRaises(FileExistsError):
                    handoff.publish(layout, "advisor", "new valid body")

                # Next window reads back the original valid slot intact
                body, _prev = handoff.consume_with_time(layout, "advisor")
                self.assertEqual(body, "有效交接正文")
                self.assertFalse(layout.handoff_slot_path.exists())
            finally:
                server._executor.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
