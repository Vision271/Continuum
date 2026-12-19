"""Bounded, visibility-filtered recent artifact index (no filesystem scan, no guessed purposes)."""

from datetime import datetime, timezone, tzinfo
import json
from pathlib import Path
from typing import Any

from pa.core.fsio import file_lock
from pa.core.paths import WorkspaceLayout, contained
from pa.core.profile import now_in
from pa.memory.store import _atomic_write

from .resources import _normalize_rel_path

_MAX_FILE_BYTES = 32_768
_MAX_STORED_RECORDS = 128
_MAX_ARTIFACT_ITEMS = 12
_VALID_VISIBILITIES = ("private", "shared")


def _parse_ts(raw: str) -> float:
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):
        return 0.0


def _display_ts(raw: str, tz: tzinfo | None = None) -> str:
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if tz is not None else dt.strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return raw


class ArtifactIndexStore:
    """Stores explicit artifact records (path + timestamp + owner activity + visibility).

    Never scans the filesystem and never infers or stores guessed purposes.
    """

    def __init__(self, layout: WorkspaceLayout, *, tz: tzinfo | None = None) -> None:
        self.layout = layout
        self.tz = tz

    @property
    def path(self) -> Path:
        return self.layout.artifacts_path

    @property
    def _lock_path(self) -> Path:
        return contained(self.layout.runtime_dir, self.path.with_suffix(".lock"))

    def _read_locked(self) -> tuple[list[dict[str, Any]], bytes]:
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(_MAX_FILE_BYTES + 1)
        except FileNotFoundError:
            return [], b""
        if len(raw) > _MAX_FILE_BYTES:
            raise ValueError(f"artifact index exceeds {_MAX_FILE_BYTES} bytes")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("invalid artifact index format")
        items: list[dict[str, Any]] = []
        for row in data["items"]:
            if not isinstance(row, dict):
                continue
            raw_path = row.get("path")
            updated_at = row.get("updated_at")
            visibility = row.get("visibility", "private")
            if (not isinstance(raw_path, str) or not isinstance(updated_at, str)
                    or visibility not in _VALID_VISIBILITIES):
                continue
            aid = row.get("activity_id")
            items.append({
                "path": raw_path,
                "updated_at": updated_at,
                "activity_id": str(aid).strip() if isinstance(aid, str) and aid.strip() else None,
                "visibility": visibility,
            })
        return items, raw

    def _write_locked(self, items: list[dict[str, Any]], *, original: bytes) -> None:
        # Keep the newest records bounded so runtime storage never grows without limit.
        trimmed = sorted(items, key=lambda r: _parse_ts(r["updated_at"]), reverse=True)[:_MAX_STORED_RECORDS]
        payload = json.dumps({"version": 1, "items": trimmed}, ensure_ascii=False, indent=2) + "\n"
        if len(payload.encode("utf-8")) > _MAX_FILE_BYTES:
            raise ValueError(f"artifact index exceeds {_MAX_FILE_BYTES} bytes")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.path, payload, original=original)

    def record(
        self,
        *,
        path: str,
        activity_id: str | None = None,
        visibility: str = "private",
        updated_at: datetime | None = None,
    ) -> dict[str, Any]:
        rel = _normalize_rel_path(path)
        contained(self.layout.workspace, self.layout.workspace / rel)
        vis = str(visibility or "private").strip()
        if vis not in _VALID_VISIBILITIES:
            raise ValueError(f"invalid artifact visibility: {visibility!r}")
        aid = str(activity_id).strip() if isinstance(activity_id, str) and activity_id.strip() else None
        if vis == "private" and not aid:
            raise ValueError("private artifact record requires activity_id")
        ts = (updated_at or now_in(self.tz)).isoformat(timespec="seconds")
        entry = {
            "path": rel,
            "updated_at": ts,
            "activity_id": aid,
            "visibility": vis,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("artifact index is busy")
            items, raw = self._read_locked()
            items.append(entry)
            self._write_locked(items, original=raw)
        return entry

    def query_visible(self, *, activity_id: str | None = None, limit: int = _MAX_ARTIFACT_ITEMS) -> tuple[list[dict[str, Any]], int]:
        """Filter by activity & visibility FIRST, then deduplicate, sort newest-first, and cap."""
        if not self.path.is_file():
            return [], 0
        items, _raw = self._read_locked()
        aid = str(activity_id).strip() if isinstance(activity_id, str) and activity_id.strip() else None

        # 1. Filter by activity & visibility BEFORE any deduplication/sorting/counting.
        visible: list[dict[str, Any]] = []
        for item in items:
            if item["visibility"] == "shared":
                visible.append(item)
            elif aid is not None and item.get("activity_id") == aid:
                visible.append(item)

        # 2. Deduplicate by normalized relative path (keeping newest timestamp among visible rows).
        latest_by_path: dict[str, dict[str, Any]] = {}
        for item in visible:
            try:
                rel = _normalize_rel_path(item["path"])
                target = contained(self.layout.workspace, self.layout.workspace / rel)
                if not target.exists():
                    continue
            except (OSError, ValueError, RuntimeError):
                continue
            prev = latest_by_path.get(rel)
            if prev is None or _parse_ts(item["updated_at"]) >= _parse_ts(prev["updated_at"]):
                latest_by_path[rel] = {**item, "path": rel}

        # 3. Sort descending by updated_at (newest first).
        ordered = sorted(latest_by_path.values(), key=lambda r: _parse_ts(r["updated_at"]), reverse=True)

        # 4. Cap to limit.
        shown = ordered[:max(0, limit)]
        omitted = max(0, len(ordered) - len(shown))
        return shown, omitted


def artifacts_step(
    layout: WorkspaceLayout,
    *,
    activity_id: str | None = None,
    tz: tzinfo | None = None,
    manifest: list[dict] | None = None,
) -> str:
    """Render visible recent artifact records (path + time only; never leaks other activities' private names)."""
    from .situation import _failure, record

    store = ArtifactIndexStore(layout, tz=tz)
    if not store.path.is_file():
        return record(manifest, "artifacts", status="missing")
    try:
        shown, omitted = store.query_visible(activity_id=activity_id, limit=_MAX_ARTIFACT_ITEMS)
    except (OSError, ValueError, RuntimeError) as exc:
        status = "budget" if "exceed" in str(exc) else _failure(exc)
        return record(manifest, "artifacts", status=status)
    if not shown:
        return record(manifest, "artifacts", status="empty")
    lines = [f"- `{item['path']}` ({_display_ts(item['updated_at'], tz)})" for item in shown]
    block = (
        '<pa_interface kind="artifacts" source="pa/runtime/artifacts.json">\n'
        "以下为当前活动可见的近期产物记录（仅路径与时间，不猜用途、不全盘扫描）：\n"
        + "\n".join(lines)
        + "\n</pa_interface>"
    )
    return record(manifest, "artifacts", block, omitted=omitted)
