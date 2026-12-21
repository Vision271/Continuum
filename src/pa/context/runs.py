"""Append-only Continuum Run history store (pa/runtime/runs.jsonl) with bounded retention."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any
import uuid

from pa.core.fsio import file_lock
from pa.core.paths import WorkspaceLayout, contained
from pa.memory.store import _atomic_write

from .activity import validate_activity_id

RUN_STATUSES = ("queued", "running", "succeeded", "failed", "timed_out", "cancelled")
ACTIVE_RUN_STATUSES = ("queued", "running")
STOP_REASONS = (
    "yield",
    "max_rounds",
    "max_duration",
    "empty_circuit_breaker",
    "hop_limit",
    "continue_failed",
    "start_failed",
    "cancelled",
    "activity_busy",
)
MAX_RETAINED_RUNS = 5000
COMPACT_BUFFER_RUNS = 200
DEFAULT_LIST_LIMIT = 10
MAX_LIST_LIMIT = 50
_MAX_NOTE_CHARS = 400
_MAX_BRIEF_CHARS = 1000
_BRIEF_PREVIEW_CHARS = 160
_MAX_ERROR_CHARS = 500
_RUN_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_UNSET: Any = object()


def _now_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now.astimezone(timezone.utc) if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)


def _clean_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.replace("\x00", "").split()).strip()
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1].rstrip() + "…"


def _parse_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def validate_run_id(value: str) -> str:
    if not isinstance(value, str) or not _RUN_ID_RE.fullmatch(value):
        raise ValueError(f"invalid run_id: {value!r}")
    return value


def _compute_elapsed_seconds(
    started_at: str | None,
    finished_at: str | None,
    *,
    now: datetime | None = None,
) -> int | None:
    start_dt = _parse_iso(started_at)
    if start_dt is None:
        return None
    end_dt = _parse_iso(finished_at) or _now_utc(now)
    return max(0, int((end_dt - start_dt).total_seconds()))


@dataclass(frozen=True)
class RunEntry:
    """One concrete autonomous wake execution record."""

    run_id: str
    status: str
    entry_mode: str
    created_at: str
    schedule_id: str | None = None
    schedule_kind: str | None = None
    activity_id: str | None = None
    initial_activity_id: str | None = None
    session_id: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    rounds_used: int = 0
    max_rounds: int = 5
    max_runtime_seconds: int = 900
    force_new_session: bool = False
    reasoning_effort: str | None = None
    hops: int = 0
    stop_reason: str | None = None
    note: str = ""
    brief: str | None = None
    error: str | None = None

    def to_dict(self, *, now: datetime | None = None) -> dict[str, Any]:
        data = asdict(self)
        data["elapsed_seconds"] = _compute_elapsed_seconds(self.started_at, self.finished_at, now=now)
        return data

    def to_summary(self, *, now: datetime | None = None) -> dict[str, Any]:
        brief_preview = _clean_text(self.brief, _BRIEF_PREVIEW_CHARS) if self.brief else None
        return {
            "run_id": self.run_id,
            "schedule_id": self.schedule_id,
            "schedule_kind": self.schedule_kind,
            "activity_id": self.activity_id,
            "initial_activity_id": self.initial_activity_id,
            "entry_mode": self.entry_mode,
            "session_id": self.session_id,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "rounds_used": self.rounds_used,
            "max_rounds": self.max_rounds,
            "elapsed_seconds": _compute_elapsed_seconds(self.started_at, self.finished_at, now=now),
            "max_runtime_seconds": self.max_runtime_seconds,
            "reasoning_effort": self.reasoning_effort,
            "hops": self.hops,
            "stop_reason": self.stop_reason,
            **({"brief": brief_preview} if brief_preview else {}),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RunEntry":
        rid = validate_run_id(str(data.get("run_id", "")))
        status = str(data.get("status", ""))
        if status not in RUN_STATUSES:
            raise ValueError(f"invalid run status: {status!r}")
        entry_mode = str(data.get("entry_mode") or "router")
        if entry_mode not in ("router", "activity", "roam"):
            entry_mode = "router"
        schedule_kind = data.get("schedule_kind")
        if schedule_kind not in ("once", "recurring"):
            schedule_kind = None
        stop_reason = data.get("stop_reason")
        if stop_reason is not None and not isinstance(stop_reason, str):
            stop_reason = None
        rounds_used = data.get("rounds_used", 0)
        if isinstance(rounds_used, bool) or not isinstance(rounds_used, int) or rounds_used < 0:
            rounds_used = 0
        max_rounds = data.get("max_rounds", 5)
        if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 1:
            max_rounds = 5
        max_runtime_seconds = data.get("max_runtime_seconds", 900)
        if isinstance(max_runtime_seconds, bool) or not isinstance(max_runtime_seconds, int) or max_runtime_seconds < 1:
            max_runtime_seconds = 900
        hops = data.get("hops", 0)
        if isinstance(hops, bool) or not isinstance(hops, int) or hops < 0:
            hops = 0
        return cls(
            run_id=rid,
            status=status,
            entry_mode=entry_mode,
            created_at=str(data.get("created_at") or ""),
            schedule_id=str(data["schedule_id"]) if data.get("schedule_id") else None,
            schedule_kind=schedule_kind,
            activity_id=str(data["activity_id"]) if data.get("activity_id") else None,
            initial_activity_id=str(data["initial_activity_id"]) if data.get("initial_activity_id") else None,
            session_id=str(data["session_id"]) if data.get("session_id") else None,
            started_at=str(data["started_at"]) if data.get("started_at") else None,
            finished_at=str(data["finished_at"]) if data.get("finished_at") else None,
            rounds_used=rounds_used,
            max_rounds=max_rounds,
            max_runtime_seconds=max_runtime_seconds,
            force_new_session=bool(data.get("force_new_session", False)),
            reasoning_effort=str(data["reasoning_effort"]) if data.get("reasoning_effort") else None,
            hops=hops,
            stop_reason=stop_reason,
            note=_clean_text(data.get("note", ""), _MAX_NOTE_CHARS),
            brief=_clean_text(data["brief"], _MAX_BRIEF_CHARS) if data.get("brief") else None,
            error=_clean_text(data["error"], _MAX_ERROR_CHARS) if data.get("error") else None,
        )


def _trim_entries(entries: list[RunEntry], max_retained: int) -> list[RunEntry]:
    if len(entries) <= max_retained:
        return entries
    active = [e for e in entries if e.status in ACTIVE_RUN_STATUSES]
    finished = [e for e in entries if e.status not in ACTIVE_RUN_STATUSES]
    budget = max(0, max_retained - len(active))
    finished.sort(key=lambda e: (e.created_at, e.run_id))
    kept_finished = finished[-budget:] if budget > 0 else []
    combined = active + kept_finished
    combined.sort(key=lambda e: (e.created_at, e.run_id))
    return combined


class RunStore:
    """Append-only, file-locked JSONL store for Run history (bounded to MAX_RETAINED_RUNS)."""

    def __init__(
        self,
        layout: WorkspaceLayout,
        *,
        max_retained: int = MAX_RETAINED_RUNS,
        compact_buffer: int = COMPACT_BUFFER_RUNS,
    ) -> None:
        self.layout = layout
        self._lock_path = contained(self.layout.runtime_dir, self.layout.runs_path.with_suffix(".lock"))
        self.max_retained = max(1, int(max_retained))
        self.compact_buffer = max(0, int(compact_buffer))

    @property
    def path(self) -> Path:
        return self.layout.runs_path

    def _read_all_locked(self) -> tuple[dict[str, RunEntry], int]:
        if not self.path.is_file():
            return {}, 0
        raw_lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        by_id: dict[str, RunEntry] = {}
        for line in raw_lines:
            text = line.strip()
            if not text:
                continue
            try:
                data = json.loads(text)
                if not isinstance(data, dict):
                    continue
                entry = RunEntry.from_dict(data)
            except (ValueError, json.JSONDecodeError):
                continue
            by_id[entry.run_id] = entry
        return by_id, len(raw_lines)

    def _serialize_line(self, entry: RunEntry) -> str:
        return json.dumps(asdict(entry), ensure_ascii=False, separators=(",", ":"))

    def _append_or_compact_locked(self, entry: RunEntry, by_id: dict[str, RunEntry], line_count: int) -> None:
        by_id[entry.run_id] = entry
        if line_count + 1 > self.max_retained + self.compact_buffer:
            kept = _trim_entries(list(by_id.values()), self.max_retained)
            payload = "\n".join(self._serialize_line(item) for item in kept)
            if payload:
                payload += "\n"
            _atomic_write(self.path, payload)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(self._serialize_line(entry) + "\n")

    def create(
        self,
        *,
        run_id: str | None = None,
        status: str = "running",
        entry_mode: str = "router",
        schedule_id: str | None = None,
        schedule_kind: str | None = None,
        activity_id: str | None = None,
        session_id: str | None = None,
        max_rounds: int = 5,
        max_runtime_seconds: int = 900,
        force_new_session: bool = False,
        reasoning_effort: str | None = None,
        note: str = "",
        now: datetime | None = None,
    ) -> RunEntry:
        if status not in RUN_STATUSES:
            raise ValueError(f"invalid run status: {status!r}")
        if entry_mode not in ("router", "activity", "roam"):
            raise ValueError(f"invalid entry_mode: {entry_mode!r}")
        act_id = validate_activity_id(activity_id) if activity_id else None
        rid = validate_run_id(run_id) if run_id else f"run-{uuid.uuid4().hex[:12]}"
        stamp = _now_utc(now).isoformat()
        entry = RunEntry(
            run_id=rid,
            status=status,
            entry_mode=entry_mode,
            created_at=stamp,
            schedule_id=str(schedule_id) if schedule_id else None,
            schedule_kind=schedule_kind if schedule_kind in ("once", "recurring") else None,
            activity_id=act_id,
            initial_activity_id=act_id,
            session_id=str(session_id) if session_id else None,
            started_at=stamp if status == "running" else None,
            finished_at=None,
            rounds_used=0,
            max_rounds=max(1, int(max_rounds)),
            max_runtime_seconds=max(1, int(max_runtime_seconds)),
            force_new_session=bool(force_new_session),
            reasoning_effort=str(reasoning_effort).strip().lower() if reasoning_effort else None,
            hops=0,
            stop_reason=None,
            note=_clean_text(note, _MAX_NOTE_CHARS),
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("runs file is busy")
            by_id, line_count = self._read_all_locked()
            self._append_or_compact_locked(entry, by_id, line_count)
        return entry

    def enqueue(
        self,
        *,
        schedule_id: str | None,
        schedule_kind: str,
        activity_id: str,
        max_rounds: int = 5,
        max_runtime_seconds: int = 900,
        force_new_session: bool = False,
        reasoning_effort: str | None = None,
        note: str = "",
        now: datetime | None = None,
    ) -> tuple[RunEntry, bool]:
        """Queue a due schedule behind a busy Activity.

        Returns ``(entry, coalesced)``. Recurring schedules coalesce onto an existing queued Run
        for the same ``(schedule_id, activity_id)`` so backlog cannot accumulate; ``once`` schedules
        always append a new queued Run.
        """
        act_id = validate_activity_id(activity_id)
        if schedule_kind not in ("once", "recurring"):
            raise ValueError(f"invalid schedule_kind: {schedule_kind!r}")
        stamp = _now_utc(now).isoformat()
        clean_note = _clean_text(note, _MAX_NOTE_CHARS)
        effort = str(reasoning_effort).strip().lower() if reasoning_effort else None

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("runs file is busy")
            by_id, line_count = self._read_all_locked()
            if schedule_kind == "recurring" and schedule_id:
                existing = [
                    item for item in by_id.values()
                    if item.status == "queued"
                    and item.schedule_id == schedule_id
                    and item.activity_id == act_id
                ]
                if existing:
                    existing.sort(key=lambda e: (e.created_at, e.run_id))
                    target = existing[-1]
                    updated = RunEntry(**{
                        **asdict(target),
                        "created_at": stamp,
                        "max_rounds": max(1, int(max_rounds)),
                        "max_runtime_seconds": max(1, int(max_runtime_seconds)),
                        "force_new_session": bool(force_new_session),
                        "reasoning_effort": effort,
                        "note": clean_note,
                    })
                    self._append_or_compact_locked(updated, by_id, line_count)
                    return updated, True

            entry = RunEntry(
                run_id=f"run-{uuid.uuid4().hex[:12]}",
                status="queued",
                entry_mode="activity",
                created_at=stamp,
                schedule_id=str(schedule_id) if schedule_id else None,
                schedule_kind=schedule_kind,
                activity_id=act_id,
                initial_activity_id=act_id,
                max_rounds=max(1, int(max_rounds)),
                max_runtime_seconds=max(1, int(max_runtime_seconds)),
                force_new_session=bool(force_new_session),
                reasoning_effort=effort,
                note=clean_note,
            )
            self._append_or_compact_locked(entry, by_id, line_count)
            return entry, False

    def update(
        self,
        run_id: str,
        *,
        status: str = _UNSET,
        activity_id: str | None = _UNSET,
        session_id: str | None = _UNSET,
        rounds_used: int = _UNSET,
        hops: int = _UNSET,
        stop_reason: str | None = _UNSET,
        brief: str | None = _UNSET,
        error: str | None = _UNSET,
        now: datetime | None = None,
    ) -> RunEntry:
        rid = validate_run_id(run_id)
        if status is not _UNSET and status not in RUN_STATUSES:
            raise ValueError(f"invalid run status: {status!r}")
        if stop_reason is not _UNSET and stop_reason is not None and stop_reason not in STOP_REASONS:
            raise ValueError(f"invalid stop_reason: {stop_reason!r}")
        stamp = _now_utc(now).isoformat()
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("runs file is busy")
            by_id, line_count = self._read_all_locked()
            cur = by_id.get(rid)
            if cur is None:
                raise KeyError(f"run not found: {rid!r}")
            fields = asdict(cur)
            if status is not _UNSET:
                fields["status"] = status
                if status == "running" and not fields["started_at"]:
                    fields["started_at"] = stamp
                if status not in ACTIVE_RUN_STATUSES and not fields["finished_at"]:
                    fields["finished_at"] = stamp
            if activity_id is not _UNSET:
                fields["activity_id"] = validate_activity_id(activity_id) if activity_id else None
            if session_id is not _UNSET:
                fields["session_id"] = str(session_id) if session_id else None
            if rounds_used is not _UNSET:
                fields["rounds_used"] = max(0, int(rounds_used))
            if hops is not _UNSET:
                fields["hops"] = max(0, int(hops))
            if stop_reason is not _UNSET:
                fields["stop_reason"] = stop_reason
            if brief is not _UNSET:
                fields["brief"] = _clean_text(brief, _MAX_BRIEF_CHARS) if brief else None
            if error is not _UNSET:
                fields["error"] = _clean_text(error, _MAX_ERROR_CHARS) if error else None
            updated = RunEntry(**fields)
            self._append_or_compact_locked(updated, by_id, line_count)
            return updated

    def claim_next_queued(self, activity_id: str, *, now: datetime | None = None) -> RunEntry | None:
        """Atomically pop the oldest queued Run for ``activity_id`` and mark it running."""
        act_id = validate_activity_id(activity_id)
        if not self.path.is_file():
            return None
        stamp = _now_utc(now).isoformat()
        with file_lock(self._lock_path) as locked:
            if not locked:
                return None
            by_id, line_count = self._read_all_locked()
            queued = [
                item for item in by_id.values()
                if item.status == "queued" and item.activity_id == act_id
            ]
            if not queued:
                return None
            queued.sort(key=lambda e: (e.created_at, e.run_id))
            target = queued[0]
            updated = RunEntry(**{
                **asdict(target),
                "status": "running",
                "started_at": stamp,
            })
            self._append_or_compact_locked(updated, by_id, line_count)
            return updated

    def recover_stale(
        self,
        *,
        active_run_ids: set[str] | None = None,
        now: datetime | None = None,
    ) -> int:
        """Mark orphaned ``running`` Runs as ``cancelled`` (e.g. after host restart)."""
        if not self.path.is_file():
            return 0
        keep = active_run_ids or set()
        stamp = _now_utc(now).isoformat()
        count = 0
        with file_lock(self._lock_path) as locked:
            if not locked:
                return 0
            by_id, line_count = self._read_all_locked()
            for item in list(by_id.values()):
                if item.status == "running" and item.run_id not in keep:
                    updated = RunEntry(**{
                        **asdict(item),
                        "status": "cancelled",
                        "finished_at": stamp,
                        "stop_reason": "cancelled",
                        "error": item.error or "host restarted before run finalized",
                    })
                    self._append_or_compact_locked(updated, by_id, line_count)
                    line_count += 1
                    count += 1
        return count

    def get(self, run_id: str, *, now: datetime | None = None) -> dict[str, Any] | None:
        rid = validate_run_id(run_id)
        if not self.path.is_file():
            return None
        by_id, _ = self._read_all_locked()
        entry = by_id.get(rid)
        return entry.to_dict(now=now) if entry else None

    def list(
        self,
        *,
        activity_id: str | None = None,
        schedule_id: str | None = None,
        status: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        offset: int = 0,
        now: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        if status is not None and status not in RUN_STATUSES:
            raise ValueError(f"invalid run status: {status!r}")
        if not self.path.is_file():
            return [], 0
        safe_limit = max(1, min(MAX_LIST_LIMIT, int(limit)))
        safe_offset = max(0, int(offset))
        by_id, _ = self._read_all_locked()
        items = [
            item for item in by_id.values()
            if (activity_id is None or item.activity_id == activity_id or item.initial_activity_id == activity_id)
            and (schedule_id is None or item.schedule_id == schedule_id)
            and (status is None or item.status == status)
        ]
        items.sort(key=lambda e: (e.created_at, e.run_id), reverse=True)
        total = len(items)
        page = items[safe_offset : safe_offset + safe_limit]
        return [item.to_summary(now=now) for item in page], total
