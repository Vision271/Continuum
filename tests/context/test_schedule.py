"""Tests for ScheduleStore (once/recurring, pause/resume, claim_due) and two-tier recent activity."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import unittest
import uuid

from pa.context import handoff, situation
from pa.context.activity import ActivityStore
from pa.context.schedule import ScheduleStore, next_cron_time
from pa.core.paths import WorkspaceLayout
from pa.core.profile import load_profile
from tests.workspace import make_workspace


class ScheduleAndRecentActivityTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = make_workspace(prefix="schedule-")
        self.addCleanup(folder.cleanup)
        self.ws = Path(folder.name).resolve()
        self.layout = WorkspaceLayout(self.ws)
        self.schedules = ScheduleStore(self.layout)
        self.activities = ActivityStore(self.layout)

    def tearDown(self) -> None:
        pass

    def test_once_relative_and_claim(self) -> None:
        t0 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
        entry = self.schedules.create("once", when="+30m", target_activity_id="chat-default", note="check in", now=t0)
        self.assertEqual(entry.status, "active")
        self.assertEqual(self.schedules.claim_due(now=t0 + timedelta(minutes=29)), [])
        due = self.schedules.claim_due(now=t0 + timedelta(minutes=30))
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0].id, entry.id)
        updated = self.schedules.get(entry.id)
        assert updated is not None
        self.assertEqual(updated.status, "completed")
        self.assertIsNone(updated.next_run_at)

    def test_recurring_interval_pause_resume_no_storm(self) -> None:
        t0 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
        entry = self.schedules.create("recurring", interval_minutes=60, note="roam", now=t0)
        self.assertEqual(entry.next_run_at, (t0 + timedelta(minutes=60)).isoformat())

        # Pause stops claiming.
        paused = self.schedules.pause(entry.id, now=t0 + timedelta(minutes=10))
        self.assertEqual(paused.status, "paused")
        self.assertEqual(self.schedules.claim_due(now=t0 + timedelta(hours=5)), [])

        # Resume recomputes from now (no storm of missed ticks).
        t_resume = t0 + timedelta(hours=5)
        resumed = self.schedules.resume(entry.id, now=t_resume)
        self.assertEqual(resumed.status, "active")
        self.assertEqual(resumed.next_run_at, (t_resume + timedelta(minutes=60)).isoformat())

        # Claiming much later yields exactly one catch-up tick and jumps past now.
        t_late = t_resume + timedelta(hours=10)
        due = self.schedules.claim_due(now=t_late)
        self.assertEqual(len(due), 1)
        after = self.schedules.get(entry.id)
        assert after is not None and after.next_run_at is not None
        self.assertGreater(datetime.fromisoformat(after.next_run_at), t_late)

    def test_conflicting_schedule_fields_never_create_an_interval(self) -> None:
        with self.assertRaisesRegex(ValueError, "mutually exclusive"):
            self.schedules.create("recurring", when="0 9 * * *", interval_minutes=1)
        with self.assertRaisesRegex(ValueError, "only valid for recurring"):
            self.schedules.create("once", when="+30m", interval_minutes=1)
        self.assertEqual(self.schedules.list(), [])

    def test_recurring_cron_next_time(self) -> None:
        t0 = datetime(2026, 12, 19, 8, 15, tzinfo=timezone.utc)
        nxt = next_cron_time("0 9 * * *", t0, tz=timezone.utc)
        self.assertEqual(nxt, datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc))
        nxt_next_day = next_cron_time("0 8 * * *", t0, tz=timezone.utc)
        self.assertEqual(nxt_next_day, datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc))

    def test_once_resume_after_past_marks_expired(self) -> None:
        t0 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
        entry = self.schedules.create("once", when="+10m", now=t0)
        self.schedules.pause(entry.id, now=t0 + timedelta(minutes=1))
        resumed = self.schedules.resume(entry.id, now=t0 + timedelta(minutes=20))
        self.assertEqual(resumed.status, "expired")
        self.assertIsNone(resumed.next_run_at)

    def test_cancel_marks_schedule_cancelled_and_preserves_history(self) -> None:
        entry = self.schedules.create("once", when="+5m", target_activity_id="auto-read")
        self.assertTrue(self.schedules.cancel(entry.id))
        cancelled = self.schedules.get(entry.id)
        assert cancelled is not None
        self.assertEqual(cancelled.status, "cancelled")
        self.assertIsNone(cancelled.next_run_at)
        # Default list hides cancelled / completed / expired / failed.
        self.assertEqual(self.schedules.list(), [])
        self.assertEqual([s.id for s in self.schedules.list(include_inactive=True)], [entry.id])
        self.assertEqual([s.id for s in self.schedules.list(status="cancelled")], [entry.id])

    def test_list_filters_by_activity_and_schedule_id(self) -> None:
        t0 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
        s1 = self.schedules.create("once", when="+10m", target_activity_id="auto-read", now=t0)
        s2 = self.schedules.create("once", when="+20m", target_activity_id="auto-write", now=t0)
        self.schedules.pause(s2.id, now=t0 + timedelta(minutes=1))
        s3 = self.schedules.create("once", when="+5m", target_activity_id="auto-read", now=t0)
        self.schedules.claim_due(now=t0 + timedelta(minutes=6))  # s3 -> completed

        # Default returns active + paused only (s1, s2), excluding completed (s3).
        self.assertEqual({s.id for s in self.schedules.list()}, {s1.id, s2.id})
        self.assertEqual([s.id for s in self.schedules.list(activity_id="auto-read")], [s1.id])
        self.assertEqual({s.id for s in self.schedules.list(activity_id="auto-read", include_inactive=True)}, {s1.id, s3.id})
        self.assertEqual([s.id for s in self.schedules.list(schedule_id=s3.id, include_inactive=True)], [s3.id])
        self.assertEqual(self.schedules.list(schedule_id=s3.id), [])

    def test_reasoning_effort_create_update_and_clear(self) -> None:
        t0 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
        entry = self.schedules.create("once", when="+30m", reasoning_effort="HIGH", note="deep", now=t0)
        self.assertEqual(entry.reasoning_effort, "high")

        with self.assertRaisesRegex(ValueError, "invalid reasoning_effort"):
            self.schedules.create("once", when="+30m", reasoning_effort="turbo", now=t0)

        # Updating only reasoning_effort/note keeps next_run_at intact.
        updated = self.schedules.update(entry.id, reasoning_effort="low", note="quick", now=t0 + timedelta(minutes=5))
        self.assertEqual(updated.reasoning_effort, "low")
        self.assertEqual(updated.note, "quick")
        self.assertEqual(updated.next_run_at, entry.next_run_at)

        # Clearing reasoning_effort with None inherits default.
        cleared = self.schedules.update(entry.id, reasoning_effort=None, now=t0 + timedelta(minutes=6))
        self.assertIsNone(cleared.reasoning_effort)

        # Updating when recomputes next_run_at.
        rescheduled = self.schedules.update(entry.id, when="+60m", now=t0 + timedelta(minutes=10))
        self.assertEqual(rescheduled.next_run_at, (t0 + timedelta(minutes=70)).isoformat())

        # Completed schedules cannot be updated.
        self.schedules.claim_due(now=t0 + timedelta(minutes=80))
        with self.assertRaisesRegex(ValueError, "cannot update completed schedule"):
            self.schedules.update(entry.id, reasoning_effort="max", now=t0 + timedelta(minutes=81))

    def test_max_rounds_and_max_duration_minutes_caps_and_clear(self) -> None:
        t0 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
        entry = self.schedules.create("once", when="+30m", max_rounds=25, max_duration_minutes=180, now=t0)
        self.assertEqual(entry.max_rounds, 20)
        self.assertEqual(entry.max_duration_minutes, 120)

        updated = self.schedules.update(entry.id, max_rounds=15, max_duration_minutes=45, now=t0 + timedelta(minutes=1))
        self.assertEqual(updated.max_rounds, 15)
        self.assertEqual(updated.max_duration_minutes, 45)
        self.assertEqual(updated.next_run_at, entry.next_run_at)

        cleared = self.schedules.update(entry.id, max_rounds=None, max_duration_minutes=None, now=t0 + timedelta(minutes=2))
        self.assertIsNone(cleared.max_rounds)
        self.assertIsNone(cleared.max_duration_minutes)

        with self.assertRaisesRegex(ValueError, "max_duration_minutes must be a positive integer"):
            self.schedules.create("once", when="+30m", max_duration_minutes=0, now=t0)
        with self.assertRaisesRegex(ValueError, "max_duration_minutes must be a positive integer"):
            self.schedules.create("once", when="+30m", max_duration_minutes=True, now=t0)  # type: ignore[arg-type]

    def test_handoff_brief_and_recent_activity_per_id_budget(self) -> None:
        body, title, brief = handoff.parse_handoff_json(
            '{"title":"聊调度","brief":"刚定完自主唤醒方案","summary":"详细交接内容"}'
        )
        self.assertEqual(body, "详细交接内容")
        self.assertEqual(title, "聊调度")
        self.assertEqual(brief, "刚定完自主唤醒方案")

        # Same activity_id overwrites its single slot (never crowds out other activities).
        self.activities.record_recent("chat-default", "chat", "第一轮聊天", title="默认对话")
        self.activities.record_recent("auto-read", "autonomous", "在看图鉴笔记", title="读图鉴")
        self.activities.record_recent("chat-default", "chat", "第二轮聊天", title="默认对话")

        items = self.activities.list_recent()
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["activity_id"], "chat-default")
        self.assertEqual(items[0]["brief"], "第二轮聊天")
        self.assertEqual(items[1]["activity_id"], "auto-read")

        # Both chat and autonomous see cross-Activity recent briefs in the life layer.
        profile = load_profile(self.ws)
        auto_layers = "\n".join(situation.assemble_layers(profile, "autonomous"))
        self.assertIn('<pa_life kind="recent">', auto_layers)
        self.assertIn("chat-default [chat] 默认对话: 第二轮聊天", auto_layers)
        self.assertIn("auto-read [autonomous] 读图鉴: 在看图鉴笔记", auto_layers)


if __name__ == "__main__":
    unittest.main()
