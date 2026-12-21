"""Tests for RunStore (JSONL persistence, queuing/coalescing, summaries, retention cap)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest

from pa.context.runs import RunStore
from pa.core.paths import WorkspaceLayout
from tests.workspace import make_workspace


class RunStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = make_workspace(prefix="runs-")
        self.addCleanup(folder.cleanup)
        self.ws = Path(folder.name).resolve()
        self.layout = WorkspaceLayout(self.ws)
        self.runs = RunStore(self.layout)

    def test_create_update_summary_vs_detail_and_elapsed(self) -> None:
        t0 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
        entry = self.runs.create(
            status="running",
            entry_mode="activity",
            schedule_id="sch-abc",
            schedule_kind="once",
            activity_id="auto-research",
            session_id="session-wake-1",
            max_rounds=10,
            max_runtime_seconds=1800,
            reasoning_effort="high",
            note="long detailed note for the run",
            now=t0,
        )
        # Running elapsed_seconds computed dynamically from started_at.
        live = self.runs.get(entry.run_id, now=t0 + timedelta(seconds=273))
        assert live is not None
        self.assertEqual(live["elapsed_seconds"], 273)
        self.assertEqual(live["note"], "long detailed note for the run")

        # Update rounds and finalize.
        self.runs.update(entry.run_id, rounds_used=3, now=t0 + timedelta(seconds=300))
        self.runs.update(
            entry.run_id,
            status="timed_out",
            stop_reason="max_duration",
            brief="hit time cap after reading 2 papers",
            error="deadline reached",
            now=t0 + timedelta(seconds=1800),
        )
        summaries, total = self.runs.list()
        self.assertEqual(total, 1)
        self.assertEqual(summaries[0]["status"], "timed_out")
        self.assertEqual(summaries[0]["stop_reason"], "max_duration")
        self.assertEqual(summaries[0]["rounds_used"], 3)
        self.assertEqual(summaries[0]["elapsed_seconds"], 1800)
        self.assertNotIn("note", summaries[0])
        self.assertNotIn("error", summaries[0])

        detail = self.runs.get(entry.run_id)
        assert detail is not None
        self.assertEqual(detail["note"], "long detailed note for the run")
        self.assertEqual(detail["error"], "deadline reached")

    def test_enqueue_once_queues_and_recurring_coalesces(self) -> None:
        t0 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
        # Two once schedules both queue independently.
        r1, c1 = self.runs.enqueue(
            schedule_id="sch-once-1",
            schedule_kind="once",
            activity_id="auto-research",
            note="task 1",
            now=t0,
        )
        r2, c2 = self.runs.enqueue(
            schedule_id="sch-once-2",
            schedule_kind="once",
            activity_id="auto-research",
            note="task 2",
            now=t0 + timedelta(seconds=10),
        )
        self.assertFalse(c1)
        self.assertFalse(c2)
        self.assertNotEqual(r1.run_id, r2.run_id)

        # Recurring schedule coalesces onto a single queued Run.
        r3, c3 = self.runs.enqueue(
            schedule_id="sch-rec-1",
            schedule_kind="recurring",
            activity_id="auto-research",
            note="tick 1",
            now=t0 + timedelta(seconds=20),
        )
        r4, c4 = self.runs.enqueue(
            schedule_id="sch-rec-1",
            schedule_kind="recurring",
            activity_id="auto-research",
            note="tick 2",
            now=t0 + timedelta(seconds=30),
        )
        self.assertFalse(c3)
        self.assertTrue(c4)
        self.assertEqual(r3.run_id, r4.run_id)
        self.assertEqual(r4.note, "tick 2")

        # Claim FIFO.
        first = self.runs.claim_next_queued("auto-research", now=t0 + timedelta(seconds=40))
        second = self.runs.claim_next_queued("auto-research", now=t0 + timedelta(seconds=50))
        third = self.runs.claim_next_queued("auto-research", now=t0 + timedelta(seconds=60))
        fourth = self.runs.claim_next_queued("auto-research", now=t0 + timedelta(seconds=70))
        assert first is not None and second is not None and third is not None
        self.assertEqual([first.run_id, second.run_id, third.run_id], [r1.run_id, r2.run_id, r3.run_id])
        self.assertEqual(first.status, "running")
        self.assertIsNone(fourth)

    def test_list_default_limit_pagination_and_filters(self) -> None:
        t0 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
        ids = []
        for i in range(15):
            r = self.runs.create(
                status="running",
                entry_mode="activity",
                activity_id="act-a" if i % 2 == 0 else "act-b",
                schedule_id="sch-1" if i < 5 else "sch-2",
                now=t0 + timedelta(minutes=i),
            )
            self.runs.update(r.run_id, status="succeeded", stop_reason="yield", now=t0 + timedelta(minutes=i, seconds=30))
            ids.append(r.run_id)

        # Default limit 10, newest first.
        page1, total = self.runs.list()
        self.assertEqual(total, 15)
        self.assertEqual(len(page1), 10)
        self.assertEqual([p["run_id"] for p in page1], list(reversed(ids[-10:])))

        # Offset pagination.
        page2, _ = self.runs.list(limit=10, offset=10)
        self.assertEqual(len(page2), 5)
        self.assertEqual([p["run_id"] for p in page2], list(reversed(ids[:5])))

        # Filter by activity_id & schedule_id.
        act_b, total_b = self.runs.list(activity_id="act-b")
        self.assertEqual(total_b, 7)
        self.assertTrue(all(item["activity_id"] == "act-b" for item in act_b))

        sch_1, total_s1 = self.runs.list(schedule_id="sch-1")
        self.assertEqual(total_s1, 5)
        self.assertTrue(all(item["schedule_id"] == "sch-1" for item in sch_1))

    def test_recover_stale_marks_orphaned_running_cancelled(self) -> None:
        t0 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
        keep = self.runs.create(status="running", entry_mode="activity", activity_id="act-a", now=t0)
        stale = self.runs.create(status="running", entry_mode="activity", activity_id="act-b", now=t0)
        recovered = self.runs.recover_stale(active_run_ids={keep.run_id}, now=t0 + timedelta(minutes=5))
        self.assertEqual(recovered, 1)
        self.assertEqual(self.runs.get(keep.run_id)["status"], "running")  # type: ignore[index]
        stale_after = self.runs.get(stale.run_id)
        assert stale_after is not None
        self.assertEqual(stale_after["status"], "cancelled")
        self.assertEqual(stale_after["stop_reason"], "cancelled")

    def test_retention_compaction_keeps_active_and_newest_finished(self) -> None:
        store = RunStore(self.layout, max_retained=5, compact_buffer=0)
        t0 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
        queued, _ = store.enqueue(
            schedule_id="sch-q",
            schedule_kind="once",
            activity_id="act-q",
            note="keep me",
            now=t0,
        )
        finished_ids = []
        for i in range(8):
            r = store.create(status="running", entry_mode="activity", activity_id="act-f", now=t0 + timedelta(minutes=i + 1))
            store.update(r.run_id, status="succeeded", stop_reason="yield", now=t0 + timedelta(minutes=i + 2))
            finished_ids.append(r.run_id)

        all_runs, total = store.list(limit=50)
        self.assertEqual(total, 5)
        kept_ids = {item["run_id"] for item in all_runs}
        self.assertIn(queued.run_id, kept_ids)
        self.assertEqual(kept_ids - {queued.run_id}, set(finished_ids[-4:]))


if __name__ == "__main__":
    unittest.main()
