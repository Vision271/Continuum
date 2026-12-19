"""Workspace-scoped resource catalog (Interface layer): discoverable pointers without body injection."""

import json
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

from pa.core.fsio import file_lock
from pa.core.paths import WorkspaceLayout, contained
from pa.memory.store import _atomic_write

_MAX_FILE_BYTES = 32_768
_MAX_CATALOG_ITEMS = 16
_MAX_PURPOSE_CHARS = 160
_VALID_CLASSES = ("router", "chat", "autonomous")


def _normalize_rel_path(raw: str) -> str:
    if not isinstance(raw, str) or "\x00" in raw:
        raise ValueError("resource path must be a string")
    text = raw.strip().replace("\\", "/")
    if not text or text.startswith("/") or (len(text) >= 2 and text[1] == ":"):
        raise ValueError(f"resource path must be relative to workspace: {raw!r}")
    parts = PurePosixPath(text).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"invalid relative resource path: {raw!r}")
    return "/".join(parts)


def _clean_purpose(raw: str) -> str:
    from .handoff import _body_parts

    if not isinstance(raw, str) or "\x00" in raw:
        raise ValueError("resource purpose must be text")
    cleaned = " ".join(" ".join(_body_parts(raw)).split())
    if not cleaned:
        raise ValueError("resource purpose cannot be empty")
    if len(cleaned) > _MAX_PURPOSE_CHARS:
        raise ValueError(f"resource purpose exceeds {_MAX_PURPOSE_CHARS} chars")
    return cleaned


def _clean_classes(classes: Sequence[str] | None) -> list[str]:
    if not classes:
        return []
    out: list[str] = []
    for item in classes:
        cls = str(item).strip()
        if cls not in _VALID_CLASSES:
            raise ValueError(f"invalid activity class in resource entry: {item!r}")
        if cls not in out:
            out.append(cls)
    return out


class ResourceCatalogStore:
    """Stores workspace-relative resource pointers under ``pa/interface/resources.json``."""

    def __init__(self, layout: WorkspaceLayout) -> None:
        self.layout = layout

    @property
    def path(self) -> Path:
        return self.layout.interface_resources_path

    @property
    def _lock_path(self) -> Path:
        return contained(self.layout.interface_dir, self.path.with_suffix(".lock"))

    def _read_locked(self) -> tuple[list[dict[str, Any]], bytes]:
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(_MAX_FILE_BYTES + 1)
        except FileNotFoundError:
            return [], b""
        if len(raw) > _MAX_FILE_BYTES:
            raise ValueError(f"resource catalog exceeds {_MAX_FILE_BYTES} bytes")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("invalid resource catalog format")
        items: list[dict[str, Any]] = []
        for row in data["items"]:
            if not isinstance(row, dict):
                continue
            raw_path = row.get("path")
            raw_purpose = row.get("purpose")
            if not isinstance(raw_path, str) or not isinstance(raw_purpose, str):
                continue
            entry: dict[str, Any] = {
                "path": raw_path,
                "purpose": raw_purpose.strip(),
            }
            raw_classes = row.get("classes")
            if isinstance(raw_classes, list) and raw_classes:
                entry["classes"] = [str(c) for c in raw_classes if str(c) in _VALID_CLASSES]
            items.append(entry)
        return items, raw

    def _write_locked(self, items: list[dict[str, Any]], *, original: bytes) -> None:
        payload = json.dumps({"version": 1, "items": items}, ensure_ascii=False, indent=2) + "\n"
        if len(payload.encode("utf-8")) > _MAX_FILE_BYTES:
            raise ValueError(f"resource catalog exceeds {_MAX_FILE_BYTES} bytes")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.path, payload, original=original)

    def resolve_entry(self, entry: dict[str, Any]) -> tuple[bool, str, str]:
        """Validate path containment and existence without reading file contents.

        Returns ``(valid, kind_or_reason, normalized_rel_path)``.
        """
        try:
            rel = _normalize_rel_path(entry.get("path", ""))
        except ValueError:
            return False, "invalid_path", str(entry.get("path") or "")
        try:
            target = contained(self.layout.workspace, self.layout.workspace / rel)
        except ValueError:
            return False, "escaped", rel
        try:
            if target.is_file():
                return True, "file", rel
            if target.is_dir():
                return True, "dir", rel
        except OSError:
            return False, "unreadable", rel
        return False, "missing", rel

    def list(self, *, activity_class: str | None = None) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        items, _raw = self._read_locked()
        result: list[dict[str, Any]] = []
        for entry in items:
            classes = entry.get("classes") or []
            visible = activity_class is None or not classes or activity_class in classes
            valid, detail, rel = self.resolve_entry(entry)
            result.append({
                "path": rel or entry["path"],
                "purpose": entry["purpose"],
                "classes": classes,
                "visible": visible,
                "valid": valid,
                "kind": detail if valid else "",
                **({"reason": detail} if not valid else {}),
            })
        return result

    def upsert(self, *, path: str, purpose: str, classes: Sequence[str] | None = None) -> dict[str, Any]:
        rel = _normalize_rel_path(path)
        clean_purpose = _clean_purpose(purpose)
        clean_classes = _clean_classes(classes)
        # Validate containment (never allow registering escaped paths)
        contained(self.layout.workspace, self.layout.workspace / rel)
        entry: dict[str, Any] = {"path": rel, "purpose": clean_purpose}
        if clean_classes:
            entry["classes"] = clean_classes
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("resource catalog is busy")
            items, raw = self._read_locked()
            for idx, existing in enumerate(items):
                if existing.get("path") == rel:
                    items[idx] = entry
                    self._write_locked(items, original=raw)
                    return entry
            items.append(entry)
            self._write_locked(items, original=raw)
            return entry

    def remove(self, *, path: str) -> bool:
        rel = _normalize_rel_path(path)
        if not self.path.is_file():
            return False
        with file_lock(self._lock_path) as locked:
            if not locked:
                raise BlockingIOError("resource catalog is busy")
            items, raw = self._read_locked()
            filtered = [item for item in items if item.get("path") != rel]
            if len(filtered) == len(items):
                return False
            self._write_locked(filtered, original=raw)
            return True


def resource_catalog_step(
    layout: WorkspaceLayout,
    activity_class: str,
    *,
    manifest: list[dict] | None = None,
) -> str:
    """Render valid, visible workspace-relative pointers for ``activity_class``.

    Never reads target file contents, never recommends missing/escaped paths, and
    emits nothing (0 tokens) when the catalog is absent or has no valid entries.
    """
    from .situation import _failure, record

    store = ResourceCatalogStore(layout)
    if not store.path.is_file():
        return record(manifest, "resource_catalog", status="missing")
    try:
        entries = store.list(activity_class=activity_class)
    except (OSError, ValueError, RuntimeError) as exc:
        status = "budget" if "exceed" in str(exc) else _failure(exc)
        return record(manifest, "resource_catalog", status=status)
    if not entries:
        return record(manifest, "resource_catalog", status="empty")
    valid_visible = [e for e in entries if e["visible"] and e["valid"]]
    if not valid_visible:
        return record(manifest, "resource_catalog", status="filtered", omitted=len(entries))
    shown = valid_visible[:_MAX_CATALOG_ITEMS]
    omitted = max(0, len(valid_visible) - len(shown))
    lines = []
    for item in shown:
        suffix = " [dir]" if item["kind"] == "dir" else ""
        lines.append(f"- `{item['path']}`{suffix}: {item['purpose']}")
    block = (
        '<pa_interface kind="catalog" source="pa/interface/resources.json">\n'
        "以下为当前工作区有效且可见的常用资料目录（仅路径与用途，不含正文，不扩大访问权限）：\n"
        + "\n".join(lines)
        + "\n</pa_interface>"
    )
    return record(manifest, "resource_catalog", block, omitted=omitted)
