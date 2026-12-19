"""Bounded persona reads and byte-exact protection of locked Markdown blocks."""

import os
from pathlib import Path
import re
import tempfile

from pa.core.fsio import replace_with_retry
from pa.core.paths import WorkspaceLayout, contained

MAX_ASSET_BYTES = 32_768
MAX_CHARACTER_BYTES = 2048
_START = b"<!-- PA:LOCKED:START -->"
_END = b"<!-- PA:LOCKED:END -->"
_MARKER = re.compile(rb"<!--\s*PA:LOCKED[^\r\n]*?-->|<!--\s*PA:LOCKED", re.I)


class AssetTooLarge(ValueError):
    """An asset exceeded its read budget."""


def read_asset_bytes(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(MAX_ASSET_BYTES + 1)
    if len(data) > MAX_ASSET_BYTES:
        raise AssetTooLarge("persona asset exceeds 32,768 bytes")
    data.decode("utf-8")
    return data


def read_asset(layout: WorkspaceLayout, path: Path) -> str:
    path = contained(layout.pa_dir, path)
    if (path.suffix.lower() != ".md" or path.parts[len(layout.pa_dir.parts)].casefold() in
            {"memory", "runtime"} or not path.is_file()):
        raise ValueError("expected a persona Markdown file within the workspace")
    return read_asset_bytes(path).decode("utf-8-sig")


def locked_blocks(data: bytes) -> tuple[bytes, ...]:
    blocks, start = [], None
    for match in _MARKER.finditer(data):
        marker = match.group()
        if marker == _START and start is None:
            start = match.start()
        elif marker == _END and start is not None:
            blocks.append(data[start:match.end()])
            start = None
        else:
            raise ValueError("invalid or unbalanced PA:LOCKED markers")
    if start is not None:
        raise ValueError("unterminated PA:LOCKED block")
    return tuple(blocks)


def validate_draft(draft: bytes, baseline: bytes | None) -> None:
    if len(draft) > MAX_ASSET_BYTES:
        raise ValueError("persona draft exceeds 32,768 bytes")
    draft.decode("utf-8")
    if locked_blocks(baseline or b"") != locked_blocks(draft):
        raise ValueError("draft modifies PA:LOCKED blocks")


def write_character(layout: WorkspaceLayout, path: Path, content: str) -> tuple[str, str]:
    """Update a character asset within a tight byte budget while preserving PA:LOCKED blocks."""
    path = contained(layout.pa_dir, path)
    if path.suffix.lower() != ".md" or path.parts[len(layout.pa_dir.parts)].casefold() in {"memory", "runtime"}:
        raise ValueError("expected a persona Markdown file within the workspace")
    if not isinstance(content, str) or "\x00" in content:
        raise ValueError("invalid character content")
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    draft = normalized.encode("utf-8")
    if len(draft) > MAX_CHARACTER_BYTES:
        raise ValueError(f"character content exceeds {MAX_CHARACTER_BYTES} bytes")
    baseline = read_asset_bytes(path) if path.exists() else None
    norm_baseline = baseline.replace(b"\r\n", b"\n").replace(b"\r", b"\n") if baseline is not None else None
    validate_draft(draft, norm_baseline)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(draft)
            stream.flush()
            os.fsync(stream.fileno())
        replace_with_retry(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    before = baseline.decode("utf-8-sig").strip() if baseline is not None else ""
    return before, normalized.strip()


# Allowlisted customizable prompt assets under pa/.
# Maps logical key -> (relative path under pa/, max_bytes, description).
PROMPT_ASSETS: dict[str, tuple[str, int, str]] = {
    "self": ("self.md", MAX_CHARACTER_BYTES, "自我设定（常驻 <pa_self>）"),
    "situation/chat": ("situation/chat.md", MAX_ASSET_BYTES, "chat 活动情境（常驻 <pa_situation class=\"chat\" part=\"fixed\">）"),
    "situation/autonomous": ("situation/autonomous.md", MAX_ASSET_BYTES, "autonomous 活动情境（含 roam，常驻 <pa_situation class=\"autonomous\" part=\"fixed\">）"),
    "situation/router": ("situation/router.md", MAX_ASSET_BYTES, "router 临时路由情境（常驻 <pa_situation class=\"router\" part=\"fixed\">）"),
    "situation/roam": ("situation/roam.md", MAX_ASSET_BYTES, "roam 自由漫游情境（叠加于 autonomous）"),
    "guidance/wake": ("guidance/wake.md", MAX_ASSET_BYTES, "自主唤醒开始时的行为引导"),
    "guidance/wake_tick": ("guidance/wake_tick.md", MAX_ASSET_BYTES, "自主活动续轮时的行为引导"),
    "guidance/handoff": ("guidance/handoff.md", MAX_ASSET_BYTES, "生成活动交接（handoff）时的引导"),
    "guidance/brief": ("guidance/brief.md", MAX_ASSET_BYTES, "生成跨活动近况（brief）时的引导（随 wake 与 handoff 注入）"),
    "guidance/memory": ("guidance/memory.md", MAX_ASSET_BYTES, "handoff / flush 记忆整理阶段的引导"),
    "interface/AGENTS": ("interface/AGENTS.md", MAX_ASSET_BYTES, "个性化的环境使用习惯与操作约定（<pa_interface kind=\"preferences\">）"),
}

_PROMPT_ASSET_ALIASES = {
    "interface/AGENTS.md": "interface/AGENTS",
}


def normalize_prompt_asset_key(key: str) -> str:
    if not isinstance(key, str):
        raise ValueError("prompt asset key must be a string")
    raw = key.strip().replace("\\", "/")
    if raw.startswith("pa/"):
        raw = raw[3:]
    if raw in _PROMPT_ASSET_ALIASES:
        raw = _PROMPT_ASSET_ALIASES[raw]
    elif raw.endswith(".md") and raw[:-3] in PROMPT_ASSETS:
        raw = raw[:-3]
    if raw not in PROMPT_ASSETS:
        raise ValueError(f"prompt asset key is not allowlisted: {key!r}")
    return raw


def prompt_asset_path(layout: WorkspaceLayout, key: str) -> Path:
    canonical = normalize_prompt_asset_key(key)
    rel, _limit, _desc = PROMPT_ASSETS[canonical]
    return contained(layout.pa_dir, layout.pa_dir / rel)


def read_prompt_asset(layout: WorkspaceLayout, key: str, *, strict: bool = False) -> str:
    """Read an optional allowlisted asset; strict callers classify failures themselves."""
    path = prompt_asset_path(layout, key)
    if not path.is_file():
        if strict:
            raise FileNotFoundError
        return ""
    try:
        return read_asset(layout, path).strip()
    except (OSError, ValueError, RuntimeError):
        if strict:
            raise
        return ""


def list_prompt_assets(layout: WorkspaceLayout) -> list[dict]:
    """List all allowlisted prompt assets with existence and byte size."""
    items: list[dict] = []
    for key, (rel, max_bytes, desc) in PROMPT_ASSETS.items():
        path = contained(layout.pa_dir, layout.pa_dir / rel)
        exists = False
        size = 0
        try:
            if path.is_file():
                exists = True
                size = path.stat().st_size
        except OSError:
            pass
        items.append({
            "key": key,
            "path": f"pa/{rel}",
            "exists": exists,
            "bytes": size,
            "max_bytes": max_bytes,
            "description": desc,
        })
    return items


def write_prompt_asset(layout: WorkspaceLayout, key: str, content: str) -> tuple[str, str, str]:
    """Atomically write an allowlisted prompt asset while preserving PA:LOCKED blocks."""
    canonical = normalize_prompt_asset_key(key)
    rel, max_bytes, _desc = PROMPT_ASSETS[canonical]
    path = contained(layout.pa_dir, layout.pa_dir / rel)
    if not isinstance(content, str) or "\x00" in content:
        raise ValueError("invalid prompt asset content")
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    draft = normalized.encode("utf-8")
    if len(draft) > max_bytes:
        raise ValueError(f"prompt asset {canonical!r} exceeds {max_bytes} bytes")
    baseline = read_asset_bytes(path) if path.exists() else None
    norm_baseline = baseline.replace(b"\r\n", b"\n").replace(b"\r", b"\n") if baseline is not None else None
    validate_draft(draft, norm_baseline)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(draft)
            stream.flush()
            os.fsync(stream.fileno())
        replace_with_retry(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    before = baseline.decode("utf-8-sig").strip() if baseline is not None else ""
    return f"pa/{rel}", before, normalized.strip()
