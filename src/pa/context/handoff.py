"""In-session handoff prompts, output sanitization, and the one-use handoff slot."""

from datetime import datetime, timezone, tzinfo
import json
from pathlib import Path
import re

from pa.core.paths import WorkspaceLayout, contained
from pa.core.profile import now_in
from pa.core.fsio import file_lock
from pa.memory.markdown import validate_namespace
from pa.memory.store import _atomic_write


class CompletionFailure(RuntimeError):
    """Safe diagnostic for a remote completion; never forward provider text."""

    def __init__(self, info: dict) -> None:
        def tag(key: str) -> str:
            value = info.get(key)
            return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,48}", value) else ""

        status = info.get("status")
        self.info = {"name": tag("name") or "Error", "code": tag("code"), "cause": tag("cause"),
                     "status": status if isinstance(status, int) and 100 <= status <= 599 else 0}
        detail = " ".join(f"{k}={v}" for k, v in self.info.items() if v)
        super().__init__(f"handoff completion failed ({detail})")


_IN_SESSION_PROMPT_PATH = Path(__file__).with_name("prompts") / "handoff_in_session.md"
_IN_SESSION_FLUSH_PROMPT_PATH = Path(__file__).with_name("prompts") / "handoff_flush.md"
_MAX_BODY = 4000
_MAX_TITLE = 80
_MAX_BRIEF = 240
_MAX_FILE_BYTES = 32768
def _injection_pattern(tags: tuple[str, ...]) -> re.Pattern[str]:
    joined = "|".join(tags)
    return re.compile(
        r"^[ \t]*# PA (?:style|agency|character)[ \t]*\r?$"
        rf"|<\s*(/?)\s*({joined})\b[^>]*(?:>|\Z)",
        re.IGNORECASE | re.MULTILINE,
    )


_STRIPPED_TAGS = (
    "pa_memory", "pa_zone_a", "pa_self", "pa_life", "pa_user_profile", "pa_life_anchors", "pa_material",
    "pa_situation", "pa_guidance", "pa_interface", "pa_time", "pa_pending_rename", "self_context",
)
_INJECTION = _injection_pattern(("pa_handoff", *_STRIPPED_TAGS))
_CODE_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*)\r?\n```", re.IGNORECASE | re.DOTALL)


def _body_parts(text, pattern: re.Pattern[str] = _INJECTION):
    parts, stack, start = [], [], 0
    for match in pattern.finditer(text):
        closing, name = match.groups()
        if name is None:
            if not stack:
                # Legacy Zone A headings have no end marker. Discard the rest
                # of this step rather than guess where the asset ends.
                parts.append(text[start:match.start()])
                break
        elif closing:
            if not stack or stack.pop() != name.lower():
                return ()
            if not stack:
                start = match.end()
        else:
            if not stack:
                parts.append(text[start:match.start()])
            stack.append(name.lower())
    else:
        if not stack:
            parts.append(text[start:])
    return tuple(part.strip() for part in parts if part.strip())


def _clip(text, limit):
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _clean_title(value: object) -> str:
    if not isinstance(value, str) or "\x00" in value:
        return ""
    cleaned = " ".join(" ".join(_body_parts(value)).split())
    cleaned = cleaned.strip(' "\'\u201c\u201d\u300c\u300d')
    return _clip(cleaned, _MAX_TITLE) if cleaned else ""


def in_session_prompt(layout: WorkspaceLayout | None = None, *, manifest: list[dict] | None = None) -> str:
    """Return the prompt used to consolidate memory, handoff, brief, and title in the original session."""
    base = _IN_SESSION_PROMPT_PATH.read_text(encoding="utf-8").strip()
    if layout is None:
        return base
    from .situation import guidance_steps
    extra = guidance_steps(layout, "handoff", manifest=manifest)
    return "\n\n".join((base, *extra)) if extra else base


def in_session_flush_prompt(layout: WorkspaceLayout | None = None, *, manifest: list[dict] | None = None) -> str:
    """Return the prompt used to flush memory and rename the session without generating a handoff."""
    base = _IN_SESSION_FLUSH_PROMPT_PATH.read_text(encoding="utf-8").strip()
    if layout is None:
        return base
    from .situation import guidance_steps
    extra = guidance_steps(layout, "flush", manifest=manifest)
    return "\n\n".join((base, *extra)) if extra else base


def _parse_json_object(raw: str) -> dict:
    if not isinstance(raw, str):
        raise ValueError("handoff completion must be text")
    text = raw.lstrip("\ufeff").strip()
    fence = _CODE_FENCE.fullmatch(text)
    if fence:
        text = fence[1].strip()
    try:
        result = json.loads(text)
    except ValueError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise
        result = json.loads(text[start:end + 1])
    if not isinstance(result, dict):
        raise ValueError("handoff completion must be a JSON object")
    return result


def _clean_brief(value: object) -> str:
    if not isinstance(value, str) or "\x00" in value:
        return ""
    cleaned = " ".join(" ".join(_body_parts(value)).split())
    return _clip(cleaned, _MAX_BRIEF) if cleaned else ""


def parse_handoff_json(raw: str) -> tuple[str, str, str]:
    """Parse and sanitize a JSON handoff reply into (summary_body, title, brief)."""
    result = _parse_json_object(raw)
    body = result.get("summary")
    if not isinstance(body, str) or "\x00" in body:
        raise ValueError("handoff completion must contain a text summary")
    body = "\n".join(_body_parts(body))
    if not body:
        raise ValueError("handoff completion has no dialogue summary")
    title = _clean_title(result.get("title"))
    brief = _clean_brief(result.get("brief"))
    return _clip(body, _MAX_BODY), title, brief


def parse_summary_json(raw: str) -> tuple[str, str]:
    """Parse and sanitize a JSON handoff reply into (summary_body, title)."""
    body, title, _brief = parse_handoff_json(raw)
    return body, title


def parse_title_json(raw: str) -> str:
    """Parse and sanitize a JSON flush reply into a cleaned session title (may be empty)."""
    result = _parse_json_object(raw)
    return _clean_title(result.get("title"))


def format_handoff(body: str, *, previous_active: datetime | None = None,
                   now: datetime | None = None, tz: tzinfo | None = None,
                   activity_class: str = "chat") -> str:
    if previous_active is not None:
        previous_active = previous_active.astimezone(tz)
        current = now.astimezone(tz) if now is not None else now_in(tz)
        elapsed = current.astimezone(timezone.utc) - previous_active.astimezone(timezone.utc)
        delta = max(0, int(elapsed.total_seconds()))
        if delta < 60:
            gap = "不足 1 分钟"
        elif delta < 3600:
            gap = f"{delta // 60} 分钟"
        elif delta < 86400:
            hours, minutes = divmod(delta // 60, 60)
            gap = f"{hours} 小时" + (f" {minutes} 分钟" if minutes else "")
        else:
            days, hours = divmod(delta // 3600, 24)
            gap = f"{days} 天" + (f" {hours} 小时" if hours else "")
        body = (f"[接力时间] 上一会话最后活跃：{previous_active:%Y-%m-%d %H:%M}"
                f" | 当前会话开启：{current:%Y-%m-%d %H:%M}"
                f"（间隔约 {gap}；若间隔较久，以下仅作背景参考，勿强行续接旧话题）\n{body}")
    return f'<pa_situation class="{activity_class}" part="handoff">\n{body}\n</pa_situation>'


def publish(layout: WorkspaceLayout, namespace: str, body: str, *,
            previous_active: datetime | None = None, overwrite: bool = False) -> Path:
    """Publish a complete summary; validates before atomic write so failures never clobber an existing slot."""
    validate_namespace(namespace)
    if (not isinstance(body, str) or not body.strip() or len(body) > _MAX_BODY
            or "\x00" in body or _INJECTION.search(body)):
        raise ValueError("invalid handoff summary body")
    packet = {"namespace": namespace, "body": body}
    if previous_active is not None:
        packet["previous_active"] = previous_active.isoformat()
    payload = json.dumps(packet, ensure_ascii=False)
    if len(payload.encode("utf-8")) > _MAX_FILE_BYTES:
        raise ValueError("handoff slot exceeds size limit")
    path = layout.handoff_slot_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(contained(layout.runtime_dir, path.with_suffix(".lock"))) as locked:
        if not locked:
            raise BlockingIOError("handoff slot is busy")
        original = b""
        if path.exists():
            if not overwrite:
                raise FileExistsError("handoff slot already occupied")
            original = path.read_bytes()
        _atomic_write(path, payload, original=original)
    return path


def consume(layout: WorkspaceLayout, namespace: str) -> str:
    return consume_with_time(layout, namespace)[0]


def consume_with_time(layout: WorkspaceLayout, namespace: str) -> tuple[str, datetime | None]:
    """Return the body and optional timestamp once, only to the matching namespace."""
    validate_namespace(namespace)
    path = layout.handoff_slot_path
    with file_lock(contained(layout.runtime_dir, path.with_suffix(".lock"))) as locked:
        if not locked:
            return "", None
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_FILE_BYTES + 1)
        except FileNotFoundError:
            return "", None
        if len(raw) > _MAX_FILE_BYTES:
            raise ValueError("handoff slot exceeds size limit")
        packet = json.loads(raw.decode("utf-8"))
        if not isinstance(packet, dict) or packet.get("namespace") != namespace:
            return "", None
        body = packet.get("body")
        if (not isinstance(body, str) or not body.strip() or len(body) > _MAX_BODY
                or "\x00" in body or _INJECTION.search(body)):
            raise ValueError("invalid handoff summary body")
        try:
            previous_active = datetime.fromisoformat(packet.get("previous_active"))
        except (TypeError, ValueError):
            previous_active = None
        path.unlink()
        return body, previous_active
