"""Workspace ownership shared by PA host adapters."""

import json
import os
from pathlib import Path
import tempfile

from pa.core.fsio import replace_with_retry
from pa.core.paths import WorkspaceLayout, contained

_SINGLE_SLOT_RUNTIME_FILES = (
    "active-session.json",
    "handoff.json",
    "pending-sessions.json",
    "pending-renames.json",
    "dsh-sessions.json",
)


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_", suffix=".json")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        replace_with_retry(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def host_marker_path(layout: WorkspaceLayout) -> Path:
    return contained(layout.runtime_dir, layout.runtime_dir / "host.json")


def read_host_marker(layout: WorkspaceLayout) -> str | None:
    marker = host_marker_path(layout)
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    harness = data.get("harness")
    return harness if isinstance(harness, str) and harness else None


def clear_single_slot_runtime(layout: WorkspaceLayout) -> None:
    if not layout.runtime_dir.is_dir():
        return
    for name in _SINGLE_SLOT_RUNTIME_FILES:
        target = contained(layout.runtime_dir, layout.runtime_dir / name)
        if target.is_file():
            target.unlink()


def claim_workspace(layout: WorkspaceLayout, harness: str, *, takeover: bool) -> None:
    """Only commit ownership after the host installation succeeds."""
    if takeover and read_host_marker(layout) != harness:
        clear_single_slot_runtime(layout)
    write_json_atomic(host_marker_path(layout), {"harness": harness})
