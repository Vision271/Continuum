"""Lightweight Continuum schedule store (once & recurring, pause/resume, no missed-tick storm)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import json
from pathlib import Path
import re
from typing import Any
import uuid

from pa.core.fsio import file_lock
from pa.core.paths import WorkspaceLayout, contained
from pa.memory.store import _atomic_write

from .activity import validate_activity_id

SCHEDULE_KINDS = ("once", "recurring")
SCHEDULE_STATUSES = ("active", "paused", "completed", "expired", "failed", "cancelled")
ACTIVE_SCHEDULE_STATUSES = ("active", "paused")
REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_UNSET: Any = object()
DEFAULT_MAX_ROUNDS = 5
MAX_ALLOWED_ROUNDS = 20
DEFAULT_MAX_DURATION_MINUTES = 15
MAX_ALLOWED_DURATION_MINUTES = 120
DEFAULT_MAX_RETRIES = 3
_RETRY_BACKOFF_MINUTES = (1, 5, 15)
_MAX_ERROR_CHARS = 300
_SCHEDULE_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_WINDOWS_RESERVED_RE = re.compile(r"con|prn|aux|nul|com[0-9]|lpt[0-9]")
_MAX_NOTE_CHARS = 400
_MAX_FILE_BYTES = 131_072
_CRON_SEARCH_LIMIT_DAYS = 366


def validate_schedule_id(value: str) -> str:
    if not isinstance(value, str) or not _SCHEDULE_ID_RE.fullmatch(value) or _WINDOWS_RESERVED_RE.fullmatch(value):
        raise ValueError(f"invalid schedule_id: {value!r}")
    return value


def _now_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now.astimezone(timezone.utc) if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)


def _clean_note(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.replace("\x00", "").split()).strip()
    return cleaned if len(cleaned) <= _MAX_NOTE_CHARS else cleaned[:_MAX_NOTE_CHARS - 1].rstrip() + "…"


def _normalize_reasoning_effort(value: object, *, strict: bool = True) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if not cleaned:
            return None
        if cleaned in REASONING_EFFORTS:
            return cleaned
    if strict:
        raise ValueError(
            f"invalid reasoning_effort: {value!r}; expected one of {', '.join(REASONING_EFFORTS)}"
        )
    return None


def _parse_cron_field(field: str, low: int, high: int) -> set[int]:
    field = field.strip()
    if not field:
        raise ValueError("empty cron field")
    values: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"invalid cron part: {field!r}")
        step = 1
        if "/" in part:
            base, raw_step = part.split("/", 1)
            step = int(raw_step)
            if step <= 0:
                raise ValueError(f"cron step must be positive: {part!r}")
        else:
            base = part
        if base == "*":
            start, end = low, high
        elif "-" in base:
            raw_start, raw_end = base.split("-", 1)
            start, end = int(raw_start), int(raw_end)
        else:
            start = end = int(base)
        if start < low or end > high or start > end:
            raise ValueError(f"cron range out of bounds ({low}-{high}): {part!r}")
        values.update(range(start, end + 1, step))
    if not values:
        raise ValueError(f"cron field matched nothing: {field!r}")
    return values


def parse_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    """Parse a standard 5-field cron expression: minute hour dom month dow (0=Sun..6=Sat or 7=Sun)."""
    if not isinstance(expr, str):
        raise ValueError("cron expression must be text")
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"cron expression must have 5 fields, got {len(parts)}: {expr!r}")
    minutes = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    doms = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)
    raw_dows = _parse_cron_field(parts[4], 0, 7)
    dows = {0 if d == 7 else d for d in raw_dows}
    return minutes, hours, doms, months, dows


def next_cron_time(expr: str, after: datetime, tz: tzinfo | None = None) -> datetime:
    """Compute the next UTC datetime strictly after ``after`` matching ``expr`` in ``tz``."""
    minutes, hours, doms, months, dows = parse_cron(expr)
    local_tz = tz or timezone.utc
    start_local = _now_utc(after).astimezone(local_tz).replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = start_local + timedelta(days=_CRON_SEARCH_LIMIT_DAYS)
    cur = start_local
    while cur <= limit:
        if cur.month not in months:
            if cur.month == 12:
                cur = cur.replace(year=cur.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cur = cur.replace(month=cur.month + 1, day=1, hour=0, minute=0)
            continue
        # Python weekday(): Mon=0..Sun=6 -> cron: Sun=0..Sat=6
        cron_dow = (cur.weekday() + 1) % 7
        if cur.day not in doms or cron_dow not in dows:
            cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.hour not in hours:
            cur = (cur + timedelta(hours=1)).replace(minute=0)
            continue
        if cur.minute not in minutes:
            cur += timedelta(minutes=1)
            continue
        return cur.astimezone(timezone.utc)
    raise ValueError(f"cron expression did not match within {_CRON_SEARCH_LIMIT_DAYS} days: {expr!r}")


def parse_once_time(when: str, *, now: datetime | None = None, tz: tzinfo | None = None) -> datetime:
    """Parse an ISO-8601 timestamp or relative offset (+30m, +2h, +1d) into UTC."""
    if not isinstance(when, str) or not when.strip():
        raise ValueError("once schedule requires a non-empty 'when' timestamp or relative offset")
    raw = when.strip()
    ref = _now_utc(now)
    rel = re.fullmatch(r"\+(\d+)\s*([smhd])", raw, re.IGNORECASE)
    if rel:
        amount = int(rel.group(1))
        unit = rel.group(2).lower()
        if amount <= 0:
            raise ValueError("relative offset must be positive")
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        return ref + timedelta(seconds=amount * mult)
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz or timezone.utc)
    return parsed.astimezone(timezone.utc)


def compute_next_run(
    kind: str,
    *,
    when: str | None = None,
    interval_minutes: int | None = None,
    after: datetime | None = None,
    tz: tzinfo | None = None,
) -> datetime:
    ref = _now_utc(after)
    if kind == "once":
        if interval_minutes is not None:
            raise ValueError("interval_minutes is only valid for recurring schedules")
        return parse_once_time(when or "", now=ref, tz=tz)
    if kind == "recurring":
        if interval_minutes is not None:
            if when:
                raise ValueError("'when' and 'interval_minutes' are mutually exclusive; omit interval_minutes for cron")
            if isinstance(interval_minutes, bool) or not isinstance(interval_minutes, int) or interval_minutes < 1:
                raise ValueError("interval_minutes must be a positive integer")
            return ref + timedelta(minutes=interval_minutes)
        if when:
            return next_cron_time(when, ref, tz=tz)
        raise ValueError("recurring schedule requires either 'when' (5-field cron) or 'interval_minutes'")
    raise ValueError(f"invalid schedule kind: {kind!r}")


@dataclass(frozen=True)
class ScheduleEntry:
    id: str
    kind: str
    status: str = "active"
    when: str | None = None
    interval_minutes: int | None = None
    target_activity_id: str | None = None
    note: str = ""
    max_rounds: int | None = None
    max_duration_minutes: int | None = None
    force_new_session: bool = False
    reasoning_effort: str | None = None
    next_run_at: str | None = None
    last_run_at: str | None = None
    retry_count: int = 0
    last_error: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ScheduleEntry":
        sid = validate_schedule_id(str(data.get("id", "")))
        kind = str(data.get("kind", ""))
        if kind not in SCHEDULE_KINDS:
            raise ValueError(f"invalid schedule kind: {kind!r}")
        status = str(data.get("status", "active"))
        if status not in SCHEDULE_STATUSES:
            raise ValueError(f"invalid schedule status: {status!r}")
        when = data.get("when")
        when_str = str(when).strip() if isinstance(when, str) and when.strip() else None
        raw_interval = data.get("interval_minutes")
        interval = raw_interval if type(raw_interval) is int and raw_interval >= 1 else None
        raw_target = data.get("target_activity_id")
        target = validate_activity_id(str(raw_target)) if isinstance(raw_target, str) and raw_target.strip() else None
        raw_rounds = data.get("max_rounds")
        max_rounds = raw_rounds if type(raw_rounds) is int and 1 <= raw_rounds <= MAX_ALLOWED_ROUNDS else None
        raw_duration = data.get("max_duration_minutes")
        max_duration_minutes = (
            raw_duration if type(raw_duration) is int and 1 <= raw_duration <= MAX_ALLOWED_DURATION_MINUTES else None
        )
        return cls(
            id=sid,
            kind=kind,
            status=status,
            when=when_str,
            interval_minutes=interval,
            target_activity_id=target,
            note=_clean_note(data.get("note", "")),
            max_rounds=max_rounds,
            max_duration_minutes=max_duration_minutes,
            force_new_session=bool(data.get("force_new_session", False)),
            reasoning_effort=_normalize_reasoning_effort(data.get("reasoning_effort"), strict=False),
            next_run_at=data.get("next_run_at") if isinstance(data.get("next_run_at"), str) else None,
            last_run_at=data.get("last_run_at") if isinstance(data.get("last_run_at"), str) else None,
            retry_count=data["retry_count"] if type(data.get("retry_count")) is int and data["retry_count"] >= 0 else 0,
            last_error=str(data.get("last_error") or "")[:_MAX_ERROR_CHARS],
            created_at=data.get("created_at") if isinstance(data.get("created_at"), str) else "",
            updated_at=data.get("updated_at") if isinstance(data.get("updated_at"), str) else "",
        )


class ScheduleStore:
    """Atomic, file-locked store for PA autonomous schedules (pa/runtime/schedules.json)."""

    def __init__(self, layout: WorkspaceLayout) -> None:
        self.layout = layout

    @property
    def path(self) -> Path:
        return self.layout.schedules_path

    @property
    def _lock_path(self) -> Path:
        return contained(self.layout.runtime_dir, self.path.with_suffix(".lock"))

    def _read_locked(self) -> tuple[list[ScheduleEntry], bytes]:
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(_MAX_FILE_BYTES + 1)
        except FileNotFoundError:
            return [], b""
        if len(raw) > _MAX_FILE_BYTES:
            raise ValueError("schedules file exceeds size limit")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("schedules"), list):
            raise ValueError("invalid schedules file format")
        return [ScheduleEntry.from_dict(item) for item in data["schedules"]], raw

    def _write_locked(self, items: list[ScheduleEntry], *, original: bytes) -> None:
        payload = json.dumps(
            {"version": 1, "schedules": [item.to_dict() for item in items]},
            ensure_ascii=False,
            indent=2,
        ) + "\n"
        if len(payload.encode("utf-8")) > _MAX_FILE_BYTES:
            raise ValueError("schedules file exceeds size limit")
        _atomic_write(self.path, payload, original=original)

    def create(
        self,
        kind: str,
        *,
        schedule_id: str | None = None,
        when: str | None = None,
        interval_minutes: int | None = None,
        target_activity_id: str | None = None,
        note: str = "",
        max_rounds: int | None = None,
        max_duration_minutes: int | None = None,
        force_new_session: bool = False,
        reasoning_effort: str | None = None,
        now: datetime | None = None,
        tz: tzinfo | None = None,
    ) -> ScheduleEntry:
        if kind not in SCHEDULE_KINDS:
            raise ValueError(f"invalid schedule kind: {kind!r}")
        ref = _now_utc(now)
        sid = validate_schedule_id(schedule_id) if schedule_id is not None else f"sch-{uuid.uuid4().hex[:12]}"
        target = validate_activity_id(target_activity_id) if target_activity_id else None
        effort = _normalize_reasoning_effort(reasoning_effort, strict=True)
        clamped_rounds: int | None = None
        if max_rounds is not None:
            if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 1:
                raise ValueError("max_rounds must be a positive integer")
            clamped_rounds = min(max_rounds, MAX_ALLOWED_ROUNDS)
        clamped_duration: int | None = None
        if max_duration_minutes is not None:
            if isinstance(max_duration_minutes, bool) or not isinstance(max_duration_minutes, int) or max_duration_minutes < 1:
                raise ValueError("max_duration_minutes must be a positive integer")
            clamped_duration = min(max_duration_minutes, MAX_ALLOWED_DURATION_MINUTES)
        when_stored = when.strip() or None if isinstance(when, str) else None
        next_at = compute_next_run(
            kind,
            when=when_stored,
            interval_minutes=interval_minutes,
            after=ref,
            tz=tz,
        )
        stamp = ref.isoformat()
        entry = ScheduleEntry(
            id=sid,
            kind=kind,
            status="active",
            when=when_stored,
            interval_minutes=interval_minutes if kind == "recurring" else None,
            target_activity_id=target,
            note=_clean_note(note),
            max_rounds=clamped_rounds,
            max_duration_minutes=clamped_duration,
            force_new_session=bool(force_new_session),
            reasoning_effort=effort,
            next_run_at=next_at.isoformat(),
            last_run_at=None,
            created_at=stamp,
            updated_at=stamp,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("schedules file is busy")
            items, raw = self._read_locked()
            if any(item.id == sid for item in items):
                raise FileExistsError(f"schedule already exists: {sid!r}")
            items.append(entry)
            self._write_locked(items, original=raw)
        return entry

    def get(self, schedule_id: str) -> ScheduleEntry | None:
        sid = validate_schedule_id(schedule_id)
        if not self.path.is_file():
            return None
        items, _ = self._read_locked()
        for item in items:
            if item.id == sid:
                return item
        return None

    def list(
        self,
        *,
        status: str | None = None,
        activity_id: str | None = None,
        schedule_id: str | None = None,
        include_inactive: bool = False,
    ) -> list[ScheduleEntry]:
        if status is not None and status not in SCHEDULE_STATUSES:
            raise ValueError(f"invalid schedule status: {status!r}")
        if schedule_id is not None:
            schedule_id = validate_schedule_id(schedule_id)
        if activity_id is not None:
            activity_id = validate_activity_id(activity_id)
        if not self.path.is_file():
            return []
        items, _ = self._read_locked()
        result: list[ScheduleEntry] = []
        for item in items:
            if schedule_id is not None and item.id != schedule_id:
                continue
            if activity_id is not None and item.target_activity_id != activity_id:
                continue
            if status is not None:
                if item.status != status:
                    continue
            elif not include_inactive and item.status not in ACTIVE_SCHEDULE_STATUSES:
                continue
            result.append(item)
        return result

    def update(
        self,
        schedule_id: str,
        *,
        when: str | None = _UNSET,
        interval_minutes: int | None = _UNSET,
        target_activity_id: str | None = _UNSET,
        note: str = _UNSET,
        max_rounds: int | None = _UNSET,
        max_duration_minutes: int | None = _UNSET,
        force_new_session: bool = _UNSET,
        reasoning_effort: str | None = _UNSET,
        now: datetime | None = None,
        tz: tzinfo | None = None,
    ) -> ScheduleEntry:
        sid = validate_schedule_id(schedule_id)
        ref = _now_utc(now)
        stamp = ref.isoformat()
        if target_activity_id is not _UNSET:
            target_val = validate_activity_id(target_activity_id) if target_activity_id else None
        if max_rounds is not _UNSET:
            if max_rounds is None:
                rounds_val = None
            elif isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 1:
                raise ValueError("max_rounds must be a positive integer")
            else:
                rounds_val = min(max_rounds, MAX_ALLOWED_ROUNDS)
        if max_duration_minutes is not _UNSET:
            if max_duration_minutes is None:
                duration_val = None
            elif isinstance(max_duration_minutes, bool) or not isinstance(max_duration_minutes, int) or max_duration_minutes < 1:
                raise ValueError("max_duration_minutes must be a positive integer")
            else:
                duration_val = min(max_duration_minutes, MAX_ALLOWED_DURATION_MINUTES)
        if reasoning_effort is not _UNSET:
            effort_val = _normalize_reasoning_effort(reasoning_effort, strict=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("schedules file is busy")
            items, raw = self._read_locked()
            found: ScheduleEntry | None = None
            updated: list[ScheduleEntry] = []
            for item in items:
                if item.id != sid:
                    updated.append(item)
                    continue
                if item.status in ("completed", "expired"):
                    raise ValueError(f"cannot update {item.status} schedule: {sid!r}")
                fields = item.to_dict()
                timing_changed = False
                if when is not _UNSET:
                    fields["when"] = when.strip() or None if isinstance(when, str) else None
                    timing_changed = True
                if interval_minutes is not _UNSET:
                    fields["interval_minutes"] = interval_minutes
                    timing_changed = True
                if target_activity_id is not _UNSET:
                    fields["target_activity_id"] = target_val
                if note is not _UNSET:
                    fields["note"] = _clean_note(note)
                if max_rounds is not _UNSET:
                    fields["max_rounds"] = rounds_val
                if max_duration_minutes is not _UNSET:
                    fields["max_duration_minutes"] = duration_val
                if force_new_session is not _UNSET:
                    fields["force_new_session"] = bool(force_new_session)
                if reasoning_effort is not _UNSET:
                    fields["reasoning_effort"] = effort_val
                if timing_changed:
                    fields["next_run_at"] = compute_next_run(
                        item.kind,
                        when=fields["when"],
                        interval_minutes=fields["interval_minutes"],
                        after=ref,
                        tz=tz,
                    ).isoformat()
                elif item.kind == "once" and interval_minutes is not _UNSET and interval_minutes is not None:
                    raise ValueError("interval_minutes is only valid for recurring schedules")
                fields["updated_at"] = stamp
                found = ScheduleEntry(**fields)
                updated.append(found)
            if found is None:
                raise KeyError(f"schedule not found: {sid!r}")
            self._write_locked(updated, original=raw)
            return found

    def pause(self, schedule_id: str, *, now: datetime | None = None) -> ScheduleEntry:
        sid = validate_schedule_id(schedule_id)
        stamp = _now_utc(now).isoformat()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("schedules file is busy")
            items, raw = self._read_locked()
            found: ScheduleEntry | None = None
            updated: list[ScheduleEntry] = []
            for item in items:
                if item.id == sid:
                    if item.status in ("completed", "expired"):
                        raise ValueError(f"cannot pause {item.status} schedule: {sid!r}")
                    found = ScheduleEntry(**{**item.to_dict(), "status": "paused", "updated_at": stamp})
                    updated.append(found)
                else:
                    updated.append(item)
            if found is None:
                raise KeyError(f"schedule not found: {sid!r}")
            self._write_locked(updated, original=raw)
            return found

    def resume(self, schedule_id: str, *, now: datetime | None = None, tz: tzinfo | None = None) -> ScheduleEntry:
        sid = validate_schedule_id(schedule_id)
        ref = _now_utc(now)
        stamp = ref.isoformat()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("schedules file is busy")
            items, raw = self._read_locked()
            found: ScheduleEntry | None = None
            updated: list[ScheduleEntry] = []
            for item in items:
                if item.id == sid:
                    if item.status in ("completed", "expired"):
                        raise ValueError(f"cannot resume {item.status} schedule: {sid!r}")
                    if item.kind == "recurring":
                        next_at = compute_next_run(
                            "recurring",
                            when=item.when,
                            interval_minutes=item.interval_minutes,
                            after=ref,
                            tz=tz,
                        ).isoformat()
                        next_status = "active"
                    else:
                        if item.next_run_at:
                            due = datetime.fromisoformat(item.next_run_at)
                            if due.tzinfo is None:
                                due = due.replace(tzinfo=timezone.utc)
                            if due <= ref:
                                next_status = "expired"
                                next_at = None
                            else:
                                next_status = "active"
                                next_at = due.astimezone(timezone.utc).isoformat()
                        else:
                            next_status = "expired"
                            next_at = None
                    found = ScheduleEntry(**{
                        **item.to_dict(),
                        "status": next_status,
                        "next_run_at": next_at,
                        "updated_at": stamp,
                    })
                    updated.append(found)
                else:
                    updated.append(item)
            if found is None:
                raise KeyError(f"schedule not found: {sid!r}")
            self._write_locked(updated, original=raw)
            return found

    def cancel(self, schedule_id: str, *, now: datetime | None = None) -> bool:
        sid = validate_schedule_id(schedule_id)
        if not self.path.is_file():
            return False
        stamp = _now_utc(now).isoformat()
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("schedules file is busy")
            items, raw = self._read_locked()
            updated: list[ScheduleEntry] = []
            found = False
            for item in items:
                if item.id == sid:
                    found = True
                    updated.append(ScheduleEntry(**{
                        **item.to_dict(),
                        "status": "cancelled",
                        "next_run_at": None,
                        "updated_at": stamp,
                    }))
                else:
                    updated.append(item)
            if not found:
                return False
            self._write_locked(updated, original=raw)
            return True

    def claim_due(self, *, now: datetime | None = None, tz: tzinfo | None = None) -> list[ScheduleEntry]:
        """Claim all due active schedules once (at most one catch-up tick per recurring schedule)."""
        if not self.path.is_file():
            return []
        ref = _now_utc(now)
        stamp = ref.isoformat()
        with file_lock(self._lock_path) as locked:
            if not locked:
                return []
            items, raw = self._read_locked()
            claimed: list[ScheduleEntry] = []
            updated: list[ScheduleEntry] = []
            changed = False
            for item in items:
                if item.status != "active" or not item.next_run_at:
                    updated.append(item)
                    continue
                try:
                    due = datetime.fromisoformat(item.next_run_at)
                    if due.tzinfo is None:
                        due = due.replace(tzinfo=timezone.utc)
                except ValueError:
                    updated.append(item)
                    continue
                if due > ref:
                    updated.append(item)
                    continue
                changed = True
                if item.kind == "once":
                    next_item = ScheduleEntry(**{
                        **item.to_dict(),
                        "status": "completed",
                        "next_run_at": None,
                        "last_run_at": stamp,
                        "updated_at": stamp,
                    })
                else:
                    next_at = compute_next_run(
                        "recurring",
                        when=item.when,
                        interval_minutes=item.interval_minutes,
                        after=ref,
                        tz=tz,
                    )
                    next_item = ScheduleEntry(**{
                        **item.to_dict(),
                        "status": "active",
                        "next_run_at": next_at.isoformat(),
                        "last_run_at": stamp,
                        "updated_at": stamp,
                    })
                claimed.append(item)
                updated.append(next_item)
            if changed:
                self._write_locked(updated, original=raw)
            return claimed

    def report_outcome(
        self,
        schedule_id: str,
        *,
        ok: bool,
        error: str = "",
        max_retries: int = DEFAULT_MAX_RETRIES,
        now: datetime | None = None,
        tz: tzinfo | None = None,
    ) -> ScheduleEntry:
        """Record wake startup outcome; failed once schedules retry with backoff before marking failed."""
        sid = validate_schedule_id(schedule_id)
        ref = _now_utc(now)
        stamp = ref.isoformat()
        clean_err = " ".join(str(error or "").replace("\x00", "").split())[:_MAX_ERROR_CHARS]
        limit = max(1, int(max_retries))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("schedules file is busy")
            items, raw = self._read_locked()
            found: ScheduleEntry | None = None
            updated: list[ScheduleEntry] = []
            for item in items:
                if item.id != sid:
                    updated.append(item)
                    continue
                if ok:
                    found = ScheduleEntry(**{
                        **item.to_dict(),
                        "retry_count": 0,
                        "last_error": "",
                        "updated_at": stamp,
                    })
                else:
                    next_retries = item.retry_count + 1
                    if next_retries < limit:
                        backoff = _RETRY_BACKOFF_MINUTES[min(next_retries - 1, len(_RETRY_BACKOFF_MINUTES) - 1)]
                        next_at = (ref + timedelta(minutes=backoff)).isoformat()
                        found = ScheduleEntry(**{
                            **item.to_dict(),
                            "status": "active",
                            "next_run_at": next_at,
                            "retry_count": next_retries,
                            "last_error": clean_err,
                            "updated_at": stamp,
                        })
                    elif item.kind == "once":
                        found = ScheduleEntry(**{
                            **item.to_dict(),
                            "status": "failed",
                            "next_run_at": None,
                            "retry_count": next_retries,
                            "last_error": clean_err,
                            "updated_at": stamp,
                        })
                    else:
                        next_at = compute_next_run(
                            "recurring",
                            when=item.when,
                            interval_minutes=item.interval_minutes,
                            after=ref,
                            tz=tz,
                        ).isoformat()
                        found = ScheduleEntry(**{
                            **item.to_dict(),
                            "status": "active",
                            "next_run_at": next_at,
                            "retry_count": 0,
                            "last_error": clean_err,
                            "updated_at": stamp,
                        })
                updated.append(found)
            if found is None:
                raise KeyError(f"schedule not found: {sid!r}")
            self._write_locked(updated, original=raw)
            return found
