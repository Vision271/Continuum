"""Read and validate the on-disk Markdown format, preserving unrelated bytes."""

from dataclasses import dataclass
from datetime import date
import re


ID = re.compile(r"mem_[0-9]{8}_[0-9a-f]{6}")
NAMESPACE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
HEADER = re.compile(r"^### \[(mem_[^\]\r\n]*)\][ \t]+([^\r\n]+)\r?$", re.M)
MARKER = re.compile(r"^### \[mem_", re.M)
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
TYPES = {"fact", "preference", "event", "relation", "commitment"}
DECAYS = {"none", "normal", "fast"}
STATUSES = {"active", "superseded"}
SIDES = ("person", "self", "knowledge")


def entry_side(file_path: str | None, namespace: str) -> str:
    path = file_path or ""
    if path.startswith(f"{namespace}/self/"):
        return "self"
    if path.startswith(f"{namespace}/knowledge/"):
        return "knowledge"
    return "person"


@dataclass(frozen=True)
class MemoryEntry:
    id: str
    namespace: str
    title: str
    content: str
    type: str
    decay_policy: str
    status: str
    occurred_at: str
    updated_at: str
    source_session: str = "manual"
    entities: tuple[str, ...] = ()
    file_path: str | None = None


@dataclass(frozen=True)
class Block:
    entry: MemoryEntry
    start: int
    end: int
    snapshot: str


def validate_namespace(value: str) -> None:
    if not NAMESPACE.fullmatch(value) or re.fullmatch(r"con|prn|aux|nul|com[0-9]|lpt[0-9]", value):
        raise ValueError(f"invalid namespace: {value!r}")


def parse_date(value: str) -> date:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError(f"invalid ISO date: {value!r}")
    return date.fromisoformat(value)


def _headers(raw: str):
    fence = None
    offset = 0
    for line in raw.splitlines(keepends=True):
        line_text = line.rstrip("\r\n")
        match = FENCE.match(line_text)
        if match:
            marker, tail = match.groups()
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not tail.strip():
                fence = None
        if fence is None:
            # A BOM is allowed only at the start and stays outside the block.
            prefix = 1 if offset == 0 and line_text.startswith("\ufeff") else 0
            line_text = line_text[prefix:]
            if MARKER.match(line_text):
                match = HEADER.fullmatch(line_text)
                if not match or not ID.fullmatch(match[1]):
                    raise ValueError(f"invalid memory heading: {line_text!r}")
                yield offset + prefix, match[1], match[2].strip()
        offset += len(line)
    if fence is not None:
        raise ValueError("unclosed Markdown code fence")


def _fields(line: str, names: tuple[str, ...]) -> tuple[str, ...]:
    pattern = r"\s*\|\s*".join(rf"\*\*{name}\*\*:\s*([^|\r\n]+?)\s*" for name in names)
    match = re.fullmatch(r"-\s+" + pattern, line)
    if not match or any(not value.strip() for value in match.groups()):
        raise ValueError(f"expected metadata fields {', '.join(names)}")
    return tuple(value.strip() for value in match.groups())


def parse_document(raw: str, namespace: str, file_path: str | None = None) -> list[Block]:
    validate_namespace(namespace)
    headers = list(_headers(raw))
    blocks = []
    for i, (start, entry_id, title) in enumerate(headers):
        boundary = headers[i + 1][0] if i + 1 < len(headers) else len(raw)
        snapshot = raw[start:boundary].rstrip(" \t\r\n")
        lines = snapshot.splitlines(keepends=True)
        if len(lines) < 5 or not title:
            raise ValueError(f"incomplete memory block: {entry_id}")
        kind, decay, status = _fields(lines[1].rstrip("\r\n"), ("type", "decay", "status"))
        occurred, updated, source = _fields(lines[2].rstrip("\r\n"), ("occurred", "updated", "source"))
        parse_date(occurred)
        parse_date(updated)
        if kind not in TYPES or decay not in DECAYS or status not in STATUSES:
            raise ValueError(f"invalid metadata enum: {entry_id}")
        body_index = 3
        entities = ()
        if lines[3].startswith("- **entities**:"):
            entities = tuple(x.strip() for x in _fields(lines[3].rstrip("\r\n"), ("entities",))[0].split(","))
            if not all(entities):
                raise ValueError(f"empty entity: {entry_id}")
            body_index += 1
        if body_index >= len(lines) or lines[body_index].strip():
            raise ValueError(f"missing blank line before body: {entry_id}")
        content = "".join(lines[body_index + 1:]).strip().replace("\r\n", "\n")
        if not content:
            raise ValueError(f"empty memory body: {entry_id}")
        entry = MemoryEntry(entry_id, namespace, title, content, kind, decay, status,
                            occurred, updated, source, entities, file_path)
        blocks.append(Block(entry, start, start + len(snapshot), snapshot))
    return blocks


def parse_single(raw: str, namespace: str) -> Block:
    blocks = parse_document(raw, namespace)
    if len(blocks) != 1 or raw[:blocks[0].start].strip():
        raise ValueError("expected exactly one memory block without a preamble")
    return blocks[0]


def render(entry: MemoryEntry) -> str:
    if any(not isinstance(v, str) or len(v.splitlines()) != 1 or "|" in v
           for v in (entry.title, entry.type, entry.decay_policy, entry.status,
                     entry.occurred_at, entry.updated_at, entry.source_session, *entry.entities)):
        raise ValueError("metadata must be single-line values without pipes")
    if any("," in item for item in entry.entities):
        raise ValueError("entity names cannot contain commas")
    lines = [f"### [{entry.id}] {entry.title.strip()}",
             f"- **type**: {entry.type} | **decay**: {entry.decay_policy} | **status**: {entry.status}",
             f"- **occurred**: {entry.occurred_at} | **updated**: {entry.updated_at} | **source**: {entry.source_session}"]
    if entry.entities:
        lines.append(f"- **entities**: {', '.join(entry.entities)}")
    raw = "\n".join([*lines, "", entry.content.strip().replace("\r\n", "\n")])
    parse_single(raw, entry.namespace)
    return raw


def paragraphs(body: str, threshold: int = 600) -> list[str]:
    if len(body) <= threshold:
        return [body]
    return [part.strip() for part in re.split(r"\n[ \t]*\n", body) if part.strip()]
