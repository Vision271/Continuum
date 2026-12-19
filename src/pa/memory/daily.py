"""Short-term daily working memory logs (unindexed plain Markdown)."""

from datetime import date, datetime, tzinfo
from pathlib import Path
import re

from pa.core.paths import contained
from pa.core.profile import now_in, today_in

from .markdown import validate_namespace
from .store import StaleProposalError, _atomic_write

_DAILY_FILE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\.md")
_MAX_NOTE_CHARS = 400
_MAX_DAILY_FILE_BYTES = 65_536
_DEFAULT_KEEP_DAYS = 7


def daily_dir(root: Path, namespace: str) -> Path:
    validate_namespace(namespace)
    return contained(root, root / namespace / "daily")


def _parse_daily_date(name: str) -> date | None:
    match = _DAILY_FILE.fullmatch(name)
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def append_daily(root: Path, namespace: str, note: str, *, tz: tzinfo | None = None,
                 now: datetime | None = None, occurred_date: str | None = None) -> Path | None:
    """Append a single concise note to the daily log for occurred_date (or today)."""
    if not isinstance(note, str) or "\x00" in note:
        raise ValueError("invalid daily note")
    cleaned = " ".join(note.split()).strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_NOTE_CHARS:
        cleaned = cleaned[:_MAX_NOTE_CHARS].rstrip()
    stamp = now_in(tz) if now is None else now
    if occurred_date is not None:
        date.fromisoformat(occurred_date)
        day_str = occurred_date
    else:
        day_str = stamp.date().isoformat()
    directory = daily_dir(root, namespace)
    path = contained(directory, directory / f"{day_str}.md")
    line = f"- [{stamp.strftime('%H:%M')}] {cleaned}\n" if day_str == stamp.date().isoformat() else f"- {cleaned}\n"

    for _ in range(3):
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raw = b""
        if len(raw) > _MAX_DAILY_FILE_BYTES:
            return path
        existing = raw.decode("utf-8-sig") if raw else f"# {day_str}\n\n"
        if existing and not existing.endswith("\n"):
            existing += "\n"
        try:
            _atomic_write(path, existing + line, original=raw)
            return path
        except StaleProposalError:
            continue
    return path


def prune_daily(root: Path, namespace: str, *, keep_days: int = _DEFAULT_KEEP_DAYS,
                tz: tzinfo | None = None, today: date | None = None) -> tuple[str, ...]:
    """Delete daily logs older than keep_days."""
    if type(keep_days) is not int or keep_days < 1:
        raise ValueError("keep_days must be a positive integer")
    directory = daily_dir(root, namespace)
    if not directory.is_dir():
        return ()
    ref = today_in(tz) if today is None else today
    removed = []
    for path in sorted(directory.iterdir()):
        contained(directory, path)
        file_date = _parse_daily_date(path.name)
        if file_date is not None and (ref - file_date).days >= keep_days and path.is_file():
            path.unlink()
            removed.append(path.name)
    return tuple(removed)


def search_daily(root: Path, namespace: str, *, query: str = "", days: int = _DEFAULT_KEEP_DAYS,
                 tz: tzinfo | None = None, today: date | None = None) -> list[dict]:
    """Search or list recent daily logs by literal substring (newest first)."""
    if not isinstance(query, str) or "\x00" in query or len(query) > 200:
        raise ValueError("invalid daily query")
    if type(days) is not int or not 1 <= days <= 30:
        raise ValueError("days must be an integer between 1 and 30")
    directory = daily_dir(root, namespace)
    if not directory.is_dir():
        return []
    ref = today_in(tz) if today is None else today
    needle = " ".join(query.split()).casefold()

    candidates: list[tuple[date, Path]] = []
    for path in directory.iterdir():
        contained(directory, path)
        file_date = _parse_daily_date(path.name)
        if file_date is None or not path.is_file():
            continue
        age = (ref - file_date).days
        if 0 <= age < days:
            candidates.append((file_date, path))
    candidates.sort(key=lambda item: item[0], reverse=True)

    results = []
    total_chars = 0
    for file_date, path in candidates:
        raw = path.read_bytes()
        if len(raw) > _MAX_DAILY_FILE_BYTES:
            continue
        lines = []
        for raw_line in raw.decode("utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("# "):
                continue
            if needle and needle not in line.casefold():
                continue
            if total_chars + len(line) > 4000:
                break
            lines.append(line)
            total_chars += len(line)
        if lines:
            results.append({"date": file_date.isoformat(), "entries": lines})
        if total_chars >= 4000:
            break
    return results
