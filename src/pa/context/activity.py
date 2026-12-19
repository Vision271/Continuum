"""First-class Activity registry and per-Activity situation handoff slots."""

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
from pa.memory.markdown import validate_namespace
from pa.memory.store import _atomic_write

from . import handoff
from .situation import validate_activity_class

DEFAULT_CHAT_ACTIVITY_ID = "chat-default"
ACTIVITY_STATUSES = ("active", "paused", "unknown", "ended")

_ACTIVITY_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_WINDOWS_RESERVED_RE = re.compile(r"con|prn|aux|nul|com[0-9]|lpt[0-9]")
_MAX_TITLE_CHARS = 80
_MAX_BODY_CHARS = 4000
_MAX_FILE_BYTES = 32768
_MAX_INDEX_BYTES = 262_144
_MAX_RECENT_ACTIVITIES = 8
_MAX_RECENT_BYTES = 16384
_UNSET: Any = object()


def validate_activity_id(value: str) -> str:
    """Validate an Activity identifier before persisting or joining paths."""
    if not isinstance(value, str) or not _ACTIVITY_ID_RE.fullmatch(value) or _WINDOWS_RESERVED_RE.fullmatch(value):
        raise ValueError(f"invalid activity_id: {value!r}")
    return value


def validate_activity_status(value: str) -> str:
    if value not in ACTIVITY_STATUSES:
        raise ValueError(f"invalid activity status: {value!r}")
    return value


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_profile_ids(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError("profile_ids must be a list of non-empty strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("profile_ids items must be non-empty strings")
        pid = item.strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", pid) or _WINDOWS_RESERVED_RE.fullmatch(pid):
            raise ValueError(f"invalid profile_id: {pid!r}")
        if pid not in out:
            out.append(pid)
    return tuple(out)


def _clean_title(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.replace("\x00", "").split()).strip()
    return cleaned if len(cleaned) <= _MAX_TITLE_CHARS else cleaned[:_MAX_TITLE_CHARS - 1].rstrip() + "…"


@dataclass(frozen=True)
class Activity:
    id: str
    activity_class: str
    title: str = ""
    status: str = "paused"
    session_id: str | None = None
    profile_ids: tuple[str, ...] = ()
    spin: bool = False
    updated_at: str = ""
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["profile_ids"] = list(self.profile_ids)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Activity":
        aid = validate_activity_id(data.get("id", ""))
        acls = validate_activity_class(data.get("activity_class", ""))
        status = validate_activity_status(data.get("status", "paused"))
        sid = data.get("session_id")
        if sid is not None and (not isinstance(sid, str) or not sid.strip()):
            raise ValueError(f"invalid session_id on activity {aid!r}")
        raw_pids = data.get("profile_ids")
        raw_pid = data.get("profile_id")
        pids: list[str] = []
        if raw_pids is not None:
            if not isinstance(raw_pids, list):
                raise ValueError(f"invalid profile_ids on activity {aid!r}")
            for item in raw_pids:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(f"invalid profile_ids item on activity {aid!r}")
                clean = item.strip()
                if clean not in pids:
                    pids.append(clean)
        elif raw_pid is not None:
            if not isinstance(raw_pid, str) or not raw_pid.strip():
                raise ValueError(f"invalid profile_id on activity {aid!r}")
            pids.append(raw_pid.strip())
        spin = bool(data.get("spin", False)) or acls == "router"
        version = data.get("version", 1)
        if type(version) is not int or version < 1:
            version = 1
        updated_at = data.get("updated_at") if isinstance(data.get("updated_at"), str) else ""
        return cls(
            id=aid,
            activity_class=acls,
            title=_clean_title(data.get("title", "")),
            status=status,
            session_id=sid,
            profile_ids=tuple(pids),
            spin=spin,
            updated_at=updated_at,
            version=version,
        )


class ActivityStore:
    """Atomic, file-locked Activity registry and per-Activity situation handoff slots."""

    def __init__(self, layout: WorkspaceLayout) -> None:
        self.layout = layout

    @property
    def root(self) -> Path:
        return self.layout.activities_dir

    @property
    def index_path(self) -> Path:
        return contained(self.root, self.root / "index.json")

    @property
    def _index_lock_path(self) -> Path:
        return contained(self.root, self.root / "index.lock")

    @property
    def situations_dir(self) -> Path:
        return contained(self.root, self.root / "situations")

    def situation_slot_path(self, activity_id: str) -> Path:
        aid = validate_activity_id(activity_id)
        return contained(self.situations_dir, self.situations_dir / f"{aid}.json")

    def _read_index_locked(self) -> tuple[list[Activity], bytes]:
        try:
            with self.index_path.open("rb") as stream:
                raw = stream.read(_MAX_INDEX_BYTES + 1)
        except FileNotFoundError:
            return [], b""
        if len(raw) > _MAX_INDEX_BYTES:
            raise ValueError("activity index exceeds size limit")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("activities"), list):
            raise ValueError("invalid activity index format")
        return [Activity.from_dict(item) for item in data["activities"]], raw

    def _write_index_locked(self, items: list[Activity], *, original: bytes) -> None:
        payload = json.dumps({"version": 1, "activities": [item.to_dict() for item in items]}, ensure_ascii=False, indent=2) + "\n"
        if len(payload.encode("utf-8")) > _MAX_INDEX_BYTES:
            raise ValueError("activity index exceeds size limit")
        _atomic_write(self.index_path, payload, original=original)

    def ensure_default_chat(self) -> Activity:
        """Ensure the default foreground chat Activity exists."""
        self.root.mkdir(parents=True, exist_ok=True)
        with file_lock(self._index_lock_path) as locked:
            if not locked:
                raise BlockingIOError("activity index is busy")
            items, raw = self._read_index_locked()
            for item in items:
                if item.id == DEFAULT_CHAT_ACTIVITY_ID:
                    return item
            created = Activity(
                id=DEFAULT_CHAT_ACTIVITY_ID,
                activity_class="chat",
                title="默认对话",
                status="paused",
                spin=False,
                updated_at=_now_iso(),
                version=1,
            )
            items.append(created)
            self._write_index_locked(items, original=raw)
            return created

    def create(
        self,
        activity_class: str,
        *,
        title: str = "",
        activity_id: str | None = None,
        profile_ids: tuple[str, ...] | list[str] | None = None,
        spin: bool = False,
        status: str = "paused",
    ) -> Activity:
        cls = validate_activity_class(activity_class)
        st = validate_activity_status(status)
        pids = _clean_profile_ids(profile_ids)
        if activity_id is None:
            aid = f"{cls}-{uuid.uuid4().hex[:12]}"
        else:
            aid = validate_activity_id(activity_id)
        self.root.mkdir(parents=True, exist_ok=True)
        with file_lock(self._index_lock_path) as locked:
            if not locked:
                raise BlockingIOError("activity index is busy")
            items, raw = self._read_index_locked()
            if any(item.id == aid for item in items):
                raise FileExistsError(f"activity already exists: {aid!r}")
            created = Activity(
                id=aid,
                activity_class=cls,
                title=_clean_title(title),
                status=st,
                profile_ids=pids,
                spin=bool(spin) or cls == "router",
                updated_at=_now_iso(),
                version=1,
            )
            items.append(created)
            self._write_index_locked(items, original=raw)
            return created

    def get(self, activity_id: str) -> Activity | None:
        aid = validate_activity_id(activity_id)
        if not self.index_path.is_file():
            return None
        items, _ = self._read_index_locked()
        for item in items:
            if item.id == aid:
                return item
        return None

    def list(self, *, activity_class: str | None = None, status: str | None = None) -> list[Activity]:
        cls = validate_activity_class(activity_class) if activity_class is not None else None
        st = validate_activity_status(status) if status is not None else None
        if not self.index_path.is_file():
            return []
        items, _ = self._read_index_locked()
        return [
            item for item in items
            if (cls is None or item.activity_class == cls) and (st is None or item.status == st)
        ]

    def bind_session(self, activity_id: str, session_id: str) -> Activity:
        """Bind a host session to an Activity (moves the session if previously bound elsewhere)."""
        aid = validate_activity_id(activity_id)
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be a non-empty string")
        sid = session_id.strip()
        now = _now_iso()
        self.root.mkdir(parents=True, exist_ok=True)
        with file_lock(self._index_lock_path) as locked:
            if not locked:
                raise BlockingIOError("activity index is busy")
            items, raw = self._read_index_locked()
            found: Activity | None = None
            updated: list[Activity] = []
            for item in items:
                if item.id == aid:
                    found = Activity(
                        id=item.id,
                        activity_class=item.activity_class,
                        title=item.title,
                        status="active",
                        session_id=sid,
                        profile_ids=item.profile_ids,
                        spin=item.spin,
                        updated_at=now,
                        version=item.version + 1,
                    )
                    updated.append(found)
                elif item.session_id == sid:
                    next_status = "paused" if item.status == "active" else item.status
                    updated.append(Activity(
                        id=item.id,
                        activity_class=item.activity_class,
                        title=item.title,
                        status=next_status,
                        session_id=None,
                        profile_ids=item.profile_ids,
                        spin=item.spin,
                        updated_at=now,
                        version=item.version + 1,
                    ))
                else:
                    updated.append(item)
            if found is None:
                raise KeyError(f"activity not found: {aid!r}")
            self._write_index_locked(updated, original=raw)
            return found

    def set_status(
        self,
        activity_id: str,
        status: str,
        *,
        title: str | None = None,
        session_id: str | None = _UNSET,
    ) -> Activity:
        aid = validate_activity_id(activity_id)
        st = validate_activity_status(status)
        now = _now_iso()
        self.root.mkdir(parents=True, exist_ok=True)
        with file_lock(self._index_lock_path) as locked:
            if not locked:
                raise BlockingIOError("activity index is busy")
            items, raw = self._read_index_locked()
            found: Activity | None = None
            updated: list[Activity] = []
            for item in items:
                if item.id == aid:
                    next_sid = item.session_id if session_id is _UNSET else session_id
                    if next_sid is not None and (not isinstance(next_sid, str) or not next_sid.strip()):
                        raise ValueError("session_id must be a non-empty string or None")
                    found = Activity(
                        id=item.id,
                        activity_class=item.activity_class,
                        title=item.title if title is None else _clean_title(title),
                        status=st,
                        session_id=next_sid,
                        profile_ids=item.profile_ids,
                        spin=item.spin,
                        updated_at=now,
                        version=item.version + 1,
                    )
                    updated.append(found)
                else:
                    updated.append(item)
            if found is None:
                raise KeyError(f"activity not found: {aid!r}")
            self._write_index_locked(updated, original=raw)
            return found

    def update(
        self,
        activity_id: str,
        *,
        title: str | None = _UNSET,
        status: str | None = _UNSET,
        profile_ids: tuple[str, ...] | list[str] | None = _UNSET,
    ) -> Activity:
        """Update model-editable metadata without changing id, activity_class, or session_id."""
        aid = validate_activity_id(activity_id)
        if status is not _UNSET and status is not None:
            next_status_arg = validate_activity_status(status)
        else:
            next_status_arg = None
        next_pids_arg = None if profile_ids is _UNSET else _clean_profile_ids(profile_ids)
        now = _now_iso()
        self.root.mkdir(parents=True, exist_ok=True)
        with file_lock(self._index_lock_path) as locked:
            if not locked:
                raise BlockingIOError("activity index is busy")
            items, raw = self._read_index_locked()
            found: Activity | None = None
            updated: list[Activity] = []
            for item in items:
                if item.id == aid:
                    found = Activity(
                        id=item.id,
                        activity_class=item.activity_class,
                        title=item.title if title is _UNSET or title is None else _clean_title(title),
                        status=item.status if next_status_arg is None else next_status_arg,
                        session_id=item.session_id,
                        profile_ids=item.profile_ids if profile_ids is _UNSET else next_pids_arg,
                        spin=item.spin,
                        updated_at=now,
                        version=item.version + 1,
                    )
                    updated.append(found)
                else:
                    updated.append(item)
            if found is None:
                raise KeyError(f"activity not found: {aid!r}")
            self._write_index_locked(updated, original=raw)
            return found

    def mark_active_unknown(self) -> list[Activity]:
        """Conservatively mark any active Activity as unknown after a restart."""
        if not self.index_path.is_file():
            return []
        now = _now_iso()
        with file_lock(self._index_lock_path) as locked:
            if not locked:
                raise BlockingIOError("activity index is busy")
            items, raw = self._read_index_locked()
            changed: list[Activity] = []
            updated: list[Activity] = []
            for item in items:
                if item.status == "active":
                    next_item = Activity(
                        id=item.id,
                        activity_class=item.activity_class,
                        title=item.title,
                        status="unknown",
                        session_id=item.session_id,
                        profile_ids=item.profile_ids,
                        spin=item.spin,
                        updated_at=now,
                        version=item.version + 1,
                    )
                    changed.append(next_item)
                    updated.append(next_item)
                else:
                    updated.append(item)
            if changed:
                self._write_index_locked(updated, original=raw)
            return changed

    def publish_situation(
        self,
        activity_id: str,
        namespace: str,
        body: str,
        *,
        previous_active: datetime | None = None,
        overwrite: bool = False,
    ) -> Path:
        """Write a situation handoff packet for a single Activity."""
        aid = validate_activity_id(activity_id)
        validate_namespace(namespace)
        if (not isinstance(body, str) or not body.strip() or len(body) > _MAX_BODY_CHARS
                or "\x00" in body or handoff._INJECTION.search(body)):
            raise ValueError("invalid situation handoff body")
        path = self.situation_slot_path(aid)
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = contained(self.situations_dir, path.with_suffix(".lock"))
        with file_lock(lock_path) as locked:
            if not locked:
                raise BlockingIOError("activity situation slot is busy")
            original = b""
            if path.exists():
                if not overwrite:
                    raise FileExistsError(f"situation slot already occupied for {aid!r}")
                original = path.read_bytes()
            packet: dict[str, Any] = {
                "namespace": namespace,
                "activity_id": aid,
                "body": body.strip(),
            }
            if previous_active is not None:
                packet["previous_active"] = previous_active.isoformat()
            payload = json.dumps(packet, ensure_ascii=False)
            if len(payload.encode("utf-8")) > _MAX_FILE_BYTES:
                raise ValueError("situation slot exceeds size limit")
            _atomic_write(path, payload, original=original)
        return path

    def peek_situation(self, activity_id: str, namespace: str) -> bool:
        """Non-destructively check whether a matching situation handoff packet exists."""
        aid = validate_activity_id(activity_id)
        validate_namespace(namespace)
        path = self.situation_slot_path(aid)
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_FILE_BYTES + 1)
        except FileNotFoundError:
            return False
        if len(raw) > _MAX_FILE_BYTES:
            return False
        try:
            packet = json.loads(raw.decode("utf-8"))
        except ValueError:
            return False
        return (
            isinstance(packet, dict)
            and packet.get("namespace") == namespace
            and packet.get("activity_id") == aid
        )

    def consume_situation(self, activity_id: str, namespace: str) -> tuple[str, datetime | None]:
        """Claim and remove an Activity's situation handoff packet once."""
        aid = validate_activity_id(activity_id)
        validate_namespace(namespace)
        path = self.situation_slot_path(aid)
        if not self.situations_dir.exists():
            return "", None
        lock_path = contained(self.situations_dir, path.with_suffix(".lock"))
        with file_lock(lock_path) as locked:
            if not locked:
                return "", None
            try:
                with path.open("rb") as stream:
                    raw = stream.read(_MAX_FILE_BYTES + 1)
            except FileNotFoundError:
                return "", None
            if len(raw) > _MAX_FILE_BYTES:
                raise ValueError("situation slot exceeds size limit")
            packet = json.loads(raw.decode("utf-8"))
            if (not isinstance(packet, dict)
                    or packet.get("namespace") != namespace
                    or packet.get("activity_id") != aid):
                return "", None
            body = packet.get("body")
            if (not isinstance(body, str) or not body.strip() or len(body) > _MAX_BODY_CHARS
                    or "\x00" in body or handoff._INJECTION.search(body)):
                raise ValueError("invalid situation handoff body")
            try:
                previous_active = datetime.fromisoformat(packet.get("previous_active"))
            except (TypeError, ValueError):
                previous_active = None
            path.unlink()
            return body, previous_active

    def promote_roam(
        self,
        title: str,
        namespace: str,
        body: str,
        *,
        activity_id: str | None = None,
        previous_active: datetime | None = None,
    ) -> Activity:
        """Retroactively promote a free roam run into a persistent autonomous Activity."""
        activity = self.create("autonomous", title=title, activity_id=activity_id, status="paused")
        self.publish_situation(activity.id, namespace, body, previous_active=previous_active)
        return activity

    def migrate_legacy_default_thread(self, namespace: str) -> bool:
        """Idempotently migrate a legacy default handoff slot into chat-default."""
        validate_namespace(namespace)
        self.ensure_default_chat()
        if self.peek_situation(DEFAULT_CHAT_ACTIVITY_ID, namespace):
            return False
        body, previous_active = handoff.consume_with_time(self.layout, namespace)
        if not body:
            return False
        self.publish_situation(
            DEFAULT_CHAT_ACTIVITY_ID,
            namespace,
            body,
            previous_active=previous_active,
            overwrite=False,
        )
        return True

    def record_recent(
        self,
        activity_id: str,
        activity_class: str,
        brief: str,
        *,
        title: str = "",
        updated_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Upsert one lightweight cross-Activity brief (one slot per activity_id)."""
        aid = validate_activity_id(activity_id)
        acls = validate_activity_class(activity_class)
        clean_brief = handoff._clean_brief(brief)
        if not clean_brief:
            return None
        stamp = (updated_at or datetime.now(timezone.utc)).isoformat()
        entry: dict[str, Any] = {
            "activity_id": aid,
            "activity_class": acls,
            "title": _clean_title(title),
            "brief": clean_brief,
            "updated_at": stamp,
        }
        path = self.layout.recent_activity_path
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = contained(self.layout.runtime_dir, path.with_suffix(".lock"))
        with file_lock(lock_path) as locked:
            if not locked:
                raise BlockingIOError("recent activity log is busy")
            raw = b""
            items: list[dict[str, Any]] = []
            try:
                with path.open("rb") as stream:
                    raw = stream.read(_MAX_RECENT_BYTES + 1)
                if len(raw) <= _MAX_RECENT_BYTES:
                    loaded = json.loads(raw.decode("utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("items"), list):
                        items = [x for x in loaded["items"] if isinstance(x, dict) and x.get("activity_id")]
            except (FileNotFoundError, ValueError):
                raw = b""
                items = []
            items = [x for x in items if x.get("activity_id") != aid]
            items.insert(0, entry)
            items = items[:_MAX_RECENT_ACTIVITIES]
            payload = json.dumps({"version": 1, "items": items}, ensure_ascii=False, indent=2) + "\n"
            _atomic_write(path, payload, original=raw)
        return entry

    def list_recent(self) -> list[dict[str, Any]]:
        """Read bounded cross-Activity recent briefs (newest first, one per activity_id)."""
        path = self.layout.recent_activity_path
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_RECENT_BYTES + 1)
        except FileNotFoundError:
            return []
        if len(raw) > _MAX_RECENT_BYTES:
            return []
        try:
            loaded = json.loads(raw.decode("utf-8"))
        except ValueError:
            return []
        if not isinstance(loaded, dict) or not isinstance(loaded.get("items"), list):
            return []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in loaded["items"]:
            if not isinstance(item, dict):
                continue
            aid = item.get("activity_id")
            brief = item.get("brief")
            if not isinstance(aid, str) or not aid or aid in seen or not isinstance(brief, str) or not brief.strip():
                continue
            seen.add(aid)
            out.append(item)
            if len(out) >= _MAX_RECENT_ACTIVITIES:
                break
        return out
