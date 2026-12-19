"""One-off offline curation migration tool for isolated PA memory copies.

Applies a many-to-many curated mapping (entries[] + sources[]) strictly onto an
isolated restored workspace copy without touching any source workspace:
- Preserves original source text and metadata when marking sources `superseded`.
- Distinguishes `archived` (moved to `<ns>/archive/<side>-archive.md`, outside
  `index.sources()`) from `superseded` (status='superseded') without hard deletion.
- Preserves already-superseded entries and post-snapshot unmapped entries.
- Detects same-ID modifications against `base_source_digests` before writing.
- Enforces a bipartite DAG (gen-0 sources -> gen-1 curated entries) to prevent
  supersession cycles, and allocates deterministic IDs for idempotent re-runs.
- Writes full lineage metadata to `<ns>/_curation/manifest.json` (outside index).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys
from typing import Any

if __name__ == "__main__":
    _SRC = Path(__file__).resolve().parents[2]
    if str(_SRC) not in sys.path:
        sys.path.insert(0, str(_SRC))

from pa.core.paths import WorkspaceLayout, contained
from pa.core.profile import today_in
from pa.memory import index
from pa.memory.maintenance import _corpus_version, _entry_side, require_memory_profile
from pa.memory.markdown import DECAYS, ID, MemoryEntry, TYPES, parse_document, render
from pa.memory.store import _atomic_write

VALID_SIDES = ("person", "self", "knowledge")
VALID_SECTIONS = ("life", "self", "interface", "archive", "history")
VALID_SOURCE_STATUSES = ("superseded", "replaced", "archived", "archive", "already_superseded", "keep", "active")


class CurationConflictError(ValueError):
    """Raised when target entries conflict with the curation base or mapping invariants."""


@dataclass(frozen=True)
class CuratedEntrySpec:
    key: str
    source_ids: tuple[str, ...]
    side: str
    section: str
    title: str
    content: str
    entry_type: str | None = None
    decay_policy: str | None = None
    occurred_at: str | None = None
    entities: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SourceDispositionSpec:
    id: str
    side: str
    status: str  # normalized: superseded | archived | already_superseded | keep
    targets: tuple[str, ...]


def _normalize_source_status(raw: str) -> str:
    if raw in ("superseded", "replaced"):
        return "superseded"
    if raw in ("archived", "archive"):
        return "archived"
    if raw == "already_superseded":
        return "already_superseded"
    if raw in ("keep", "active"):
        return "keep"
    raise ValueError(f"invalid source status: {raw!r}")


def _block_digest(snapshot: str) -> str:
    return sha256(snapshot.encode("utf-8")).hexdigest()


def _parse_mapping(data: dict[str, Any]) -> tuple[
    str,
    str | None,
    dict[str, str],
    list[CuratedEntrySpec],
    list[SourceDispositionSpec],
]:
    if not isinstance(data, dict):
        raise ValueError("curation mapping must be a JSON object")
    batch_id = str(data.get("batch_id") or "curation-v1").strip()
    if not batch_id or any(ch in batch_id for ch in "|\r\n\0"):
        raise ValueError("invalid batch_id")
    base_version = data.get("base_corpus_version")
    if base_version is not None and not isinstance(base_version, str):
        raise ValueError("base_corpus_version must be a string")
    raw_digests = data.get("base_source_digests") or {}
    if not isinstance(raw_digests, dict):
        raise ValueError("base_source_digests must be an object")
    base_digests = {str(k): str(v) for k, v in raw_digests.items()}

    raw_entries = data.get("entries")
    raw_sources = data.get("sources")
    if not isinstance(raw_entries, list) or not isinstance(raw_sources, list):
        raise ValueError("mapping must contain 'entries' and 'sources' lists")

    entries: list[CuratedEntrySpec] = []
    seen_keys: set[str] = set()
    for item in raw_entries:
        if not isinstance(item, dict):
            raise ValueError("each entry must be an object")
        key = str(item.get("key", "")).strip()
        if not key or key in seen_keys:
            raise ValueError(f"invalid or duplicate entry key: {key!r}")
        seen_keys.add(key)
        side = str(item.get("side", ""))
        section = str(item.get("section", ""))
        if side not in VALID_SIDES:
            raise ValueError(f"invalid entry side for {key!r}: {side!r}")
        if section not in VALID_SECTIONS:
            raise ValueError(f"invalid entry section for {key!r}: {section!r}")
        src_ids = item.get("source_ids")
        if not isinstance(src_ids, list) or not all(isinstance(s, str) and ID.fullmatch(s) for s in src_ids):
            raise ValueError(f"invalid source_ids for {key!r}")
        title = str(item.get("title", "")).strip()
        content = str(item.get("content", "")).strip()
        if not title or not content:
            raise ValueError(f"entry {key!r} requires non-empty title and content")
        etype = item.get("type")
        if etype is not None and etype not in TYPES:
            raise ValueError(f"invalid entry type for {key!r}: {etype!r}")
        decay = item.get("decay_policy")
        if decay is not None and decay not in DECAYS:
            raise ValueError(f"invalid entry decay_policy for {key!r}: {decay!r}")
        occurred = item.get("occurred_at")
        raw_ent = item.get("entities")
        entities = tuple(str(x).strip() for x in raw_ent) if isinstance(raw_ent, list) else None
        entries.append(CuratedEntrySpec(
            key=key,
            source_ids=tuple(dict.fromkeys(src_ids)),
            side=side,
            section=section,
            title=title,
            content=content,
            entry_type=etype,
            decay_policy=decay,
            occurred_at=str(occurred) if occurred is not None else None,
            entities=entities,
        ))

    sources: list[SourceDispositionSpec] = []
    seen_sids: set[str] = set()
    for item in raw_sources:
        if not isinstance(item, dict):
            raise ValueError("each source must be an object")
        sid = str(item.get("id", ""))
        if not ID.fullmatch(sid) or sid in seen_sids:
            raise ValueError(f"invalid or duplicate source id: {sid!r}")
        seen_sids.add(sid)
        side = str(item.get("side", ""))
        if side not in VALID_SIDES:
            raise ValueError(f"invalid source side for {sid!r}: {side!r}")
        status = _normalize_source_status(str(item.get("status", "")))
        targets = item.get("targets") or []
        if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
            raise ValueError(f"invalid targets for source {sid!r}")
        for t in targets:
            if t not in seen_keys:
                raise ValueError(f"source {sid!r} references unknown target key {t!r}")
        sources.append(SourceDispositionSpec(
            id=sid,
            side=side,
            status=status,
            targets=tuple(dict.fromkeys(targets)),
        ))

    # Validate bipartite cross-references: every entry.source_ids must appear in sources[]
    for ent in entries:
        for sid in ent.source_ids:
            if sid not in seen_sids:
                raise ValueError(f"entry {ent.key!r} references source {sid!r} not declared in sources[]")

    return batch_id, base_version, base_digests, entries, sources


def _mapping_digest(data: dict[str, Any]) -> str:
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


def _deterministic_id(namespace: str, key: str, occurred_at: str, reserved: set[str]) -> str:
    compact = occurred_at.replace("-", "")
    salt = 0
    while True:
        seed = f"curation-v1:{namespace}:{key}" if salt == 0 else f"curation-v1:{namespace}:{key}#{salt}"
        suffix = sha256(seed.encode("utf-8")).hexdigest()[:6]
        candidate = f"mem_{compact}_{suffix}"
        if candidate not in reserved:
            reserved.add(candidate)
            return candidate
        salt += 1


def _target_rel_path(namespace: str, side: str, section: str, decay_policy: str, occurred_at: str) -> str:
    if section == "archive":
        return f"{namespace}/archive/{side}-archive.md"
    if side == "self":
        return f"{namespace}/self/{section}.md"
    if side == "knowledge":
        return f"{namespace}/knowledge/knowledge.md"
    if decay_policy == "none":
        return f"{namespace}/people/default.md"
    return f"{namespace}/events/{occurred_at[:7]}.md"


def _append_block_text(existing_raw: str, block_text: str) -> str:
    newline = "\r\n" if "\r\n" in existing_raw else "\n"
    suffix = "" if not existing_raw or existing_raw.endswith(newline * 2) else (
        newline if existing_raw.endswith(newline) else newline * 2
    )
    return existing_raw + suffix + block_text.replace("\n", newline) + newline


def _assert_not_overlapping(target_ws: Path, forbid_source: Path | None) -> None:
    if forbid_source is None:
        return
    t = target_ws.resolve()
    s = forbid_source.resolve()
    if t == s or t.is_relative_to(s) or s.is_relative_to(t):
        raise ValueError(f"refusing to run curation on source workspace or overlapping path: {t}")


def run_curation(
    workspace: Path,
    mapping: dict[str, Any],
    *,
    apply: bool = False,
    forbid_source: Path | None = None,
    allow_modified: bool = False,
) -> dict[str, Any]:
    """Preview or apply a many-to-many curated memory mapping onto an isolated workspace copy."""
    target_ws = Path(workspace).resolve()
    _assert_not_overlapping(target_ws, forbid_source)
    profile, namespace = require_memory_profile(target_ws)
    layout: WorkspaceLayout = profile.layout

    batch_id, base_version, base_digests, entries, sources = _parse_mapping(mapping)
    m_digest = _mapping_digest(mapping)

    manifest_path = contained(layout.memory_dir, layout.memory_dir / namespace / "_curation" / "manifest.json")
    prior_manifest: dict[str, Any] | None = None
    if manifest_path.is_file():
        prior_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if prior_manifest.get("mapping_digest") == m_digest and prior_manifest.get("namespace") == namespace:
            return {
                "status": "noop",
                "idempotent": True,
                "applied": False,
                "namespace": namespace,
                "batch_id": batch_id,
                "mapping_digest": m_digest,
                "assigned_ids": dict(prior_manifest.get("key_to_id") or {}),
                "message": "identical curation mapping already applied to this copy; zero writes performed",
            }
        raise CurationConflictError(
            "this copy already has a different curation manifest applied; restore a fresh snapshot copy before re-applying"
        )

    files = index.sources(layout.memory_dir, namespace)
    current_version = _corpus_version(files)
    by_id: dict[str, tuple[str, Any]] = {}
    for rel, src in sorted(files.items()):
        for block in src.parse():
            if block.entry.id in by_id:
                raise ValueError(f"duplicate memory ID in corpus: {block.entry.id}")
            by_id[block.entry.id] = (rel, block)

    missing_sources: list[str] = []
    modified_conflicts: list[dict[str, str]] = []
    status_conflicts: list[dict[str, str]] = []
    source_digests_before: dict[str, str] = {}

    for sp in sources:
        found = by_id.get(sp.id)
        if found is None:
            missing_sources.append(sp.id)
            continue
        _rel, block = found
        actual_digest = _block_digest(block.snapshot)
        source_digests_before[sp.id] = actual_digest
        if sp.id in base_digests and base_digests[sp.id] != actual_digest:
            modified_conflicts.append({
                "id": sp.id,
                "expected_digest": base_digests[sp.id],
                "actual_digest": actual_digest,
            })
        if sp.status == "already_superseded" and block.entry.status != "superseded":
            status_conflicts.append({
                "id": sp.id,
                "expected_status": "superseded",
                "actual_status": block.entry.status,
            })
        if sp.status == "superseded" and block.entry.status == "superseded":
            status_conflicts.append({
                "id": sp.id,
                "expected_status": "active",
                "actual_status": "superseded",
            })

    if missing_sources:
        raise CurationConflictError(f"mapped source IDs not found in target copy: {missing_sources}")
    if status_conflicts:
        raise CurationConflictError(f"source status mismatch: {status_conflicts}")
    if modified_conflicts and not allow_modified:
        raise CurationConflictError(
            f"same-ID modification detected since snapshot base for {[c['id'] for c in modified_conflicts]}"
        )

    mapped_source_ids = {sp.id for sp in sources}
    unmapped_preserved = sorted(eid for eid in by_id if eid not in mapped_source_ids)

    # Allocate deterministic IDs strictly disjoint from all existing IDs (bipartite DAG).
    reserved_ids = set(by_id.keys())
    today = today_in(profile.tz).isoformat()
    key_to_id: dict[str, str] = {}
    planned_new: list[dict[str, Any]] = []
    new_entries: list[tuple[str, MemoryEntry, CuratedEntrySpec]] = []

    for spec in entries:
        src_entries = [by_id[sid][1].entry for sid in spec.source_ids]
        occurred = spec.occurred_at or (
            min(e.occurred_at for e in src_entries) if src_entries else today
        )
        etype = spec.entry_type or (src_entries[0].type if src_entries else "fact")
        decay = spec.decay_policy or "none"
        if spec.entities is not None:
            entities = spec.entities
        else:
            merged_ent: list[str] = []
            for e in src_entries:
                for item in e.entities:
                    if item not in merged_ent:
                        merged_ent.append(item)
            entities = tuple(merged_ent)
        new_id = _deterministic_id(namespace, spec.key, occurred, reserved_ids)
        key_to_id[spec.key] = new_id
        rel = _target_rel_path(namespace, spec.side, spec.section, decay, occurred)
        entry = MemoryEntry(
            id=new_id,
            namespace=namespace,
            title=spec.title,
            content=spec.content,
            type=etype,
            decay_policy=decay,
            status="active",
            occurred_at=occurred,
            updated_at=today,
            source_session=batch_id,
            entities=entities,
            file_path=rel,
        )
        # Validate renderable before touching disk
        render(entry)
        new_entries.append((rel, entry, spec))
        planned_new.append({
            "key": spec.key,
            "id": new_id,
            "side": spec.side,
            "section": spec.section,
            "target_path": rel,
            "occurred_at": occurred,
            "type": etype,
            "decay_policy": decay,
            "source_ids": list(spec.source_ids),
            "source_occurred_dates": [e.occurred_at for e in src_entries],
            "source_sessions": list(dict.fromkeys(e.source_session for e in src_entries)),
        })

    # Verify strict bipartite DAG (no overlap between generation-0 sources and generation-1 new IDs).
    assert not (mapped_source_ids & set(key_to_id.values())), "cycle/overlap between source IDs and curated IDs"

    superseded_ids = [sp.id for sp in sources if sp.status == "superseded"]
    archived_specs = [sp for sp in sources if sp.status == "archived"]
    already_superseded_ids = [sp.id for sp in sources if sp.status == "already_superseded"]
    kept_ids = [sp.id for sp in sources if sp.status == "keep"]

    source_lineage = []
    for sp in sources:
        rel, block = by_id[sp.id]
        source_lineage.append({
            "id": sp.id,
            "original_path": rel,
            "original_side": _entry_side(block.entry, namespace),
            "declared_side": sp.side,
            "disposition": sp.status,
            "occurred_at": block.entry.occurred_at,
            "source_session": block.entry.source_session,
            "decay_policy": block.entry.decay_policy,
            "target_keys": list(sp.targets),
            "target_ids": [key_to_id[k] for k in sp.targets],
            "digest_before": source_digests_before[sp.id],
        })

    report: dict[str, Any] = {
        "status": "applied" if apply else "preview",
        "idempotent": False,
        "applied": apply,
        "namespace": namespace,
        "batch_id": batch_id,
        "corpus_version_before": current_version,
        "base_corpus_version_matches": (base_version == current_version) if base_version is not None else None,
        "mapping_digest": m_digest,
        "counts": {
            "new_entries": len(planned_new),
            "superseded_sources": len(superseded_ids),
            "archived_sources": len(archived_specs),
            "already_superseded_sources": len(already_superseded_ids),
            "kept_sources": len(kept_ids),
            "unmapped_preserved": len(unmapped_preserved),
            "modified_conflicts": len(modified_conflicts),
        },
        "assigned_ids": key_to_id,
        "superseded_ids": superseded_ids,
        "archived_ids": [sp.id for sp in archived_specs],
        "already_superseded_ids": already_superseded_ids,
        "unmapped_preserved_ids": unmapped_preserved,
        "modified_conflicts": modified_conflicts,
        "planned_entries": planned_new,
    }
    if not apply:
        return report

    # Stage in-memory edits per file so all validations complete before writing.
    file_texts: dict[str, str] = {rel: src.raw for rel, src in files.items()}
    edits_by_file: dict[str, list[tuple[int, int, str]]] = {}
    archived_blocks: list[tuple[str, str]] = []  # (archive_rel, block_snapshot)

    for sp in sources:
        rel, block = by_id[sp.id]
        if sp.status == "superseded":
            # Preserve original content, occurred_at, source_session, entities, type, decay_policy.
            updated_entry = replace(block.entry, status="superseded", updated_at=today)
            rendered = render(updated_entry)
            newline = "\r\n" if "\r\n" in block.snapshot else "\n"
            edits_by_file.setdefault(rel, []).append((block.start, block.end, rendered.replace("\n", newline)))
        elif sp.status == "archived":
            # Move intact block into non-indexed <ns>/archive/<side>-archive.md (not deleted, not superseded).
            edits_by_file.setdefault(rel, []).append((block.start, block.end, ""))
            archive_rel = f"{namespace}/archive/{sp.side}-archive.md"
            archived_blocks.append((archive_rel, block.snapshot))

    for rel, spans in edits_by_file.items():
        raw = file_texts[rel]
        for start, end, repl in sorted(spans, key=lambda s: s[0], reverse=True):
            raw = raw[:start] + repl + raw[end:]
        # Validate modified source document still parses cleanly
        parse_document(raw, namespace, rel)
        file_texts[rel] = raw

    for archive_rel, snap in archived_blocks:
        dest = contained(layout.memory_dir, layout.memory_dir / archive_rel)
        existing = file_texts.get(archive_rel)
        if existing is None:
            existing = dest.read_text(encoding="utf-8") if dest.is_file() else ""
        file_texts[archive_rel] = _append_block_text(existing, snap)

    for rel, entry, _spec in new_entries:
        dest = contained(layout.memory_dir, layout.memory_dir / rel)
        existing = file_texts.get(rel)
        if existing is None:
            existing = dest.read_text(encoding="utf-8") if dest.is_file() else ""
        block_text = render(entry)
        next_raw = _append_block_text(existing, block_text)
        parse_document(next_raw, namespace, rel)
        file_texts[rel] = next_raw

    # Persist all changed Markdown files atomically
    written_files: list[str] = []
    for rel, next_raw in sorted(file_texts.items()):
        if rel in files and files[rel].raw == next_raw:
            continue
        dest = contained(layout.memory_dir, layout.memory_dir / rel)
        _atomic_write(dest, next_raw)
        written_files.append(rel)

    # Compute post-apply corpus version and write full lineage manifest
    post_files = index.sources(layout.memory_dir, namespace)
    post_version = _corpus_version(post_files)
    manifest = {
        "schema_version": 1,
        "applied_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "namespace": namespace,
        "batch_id": batch_id,
        "mapping_digest": m_digest,
        "corpus_version_before": current_version,
        "corpus_version_after": post_version,
        "key_to_id": key_to_id,
        "entries": planned_new,
        "sources": source_lineage,
        "unmapped_preserved_ids": unmapped_preserved,
        "written_files": written_files,
    }
    _atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    report["corpus_version_after"] = post_version
    report["written_files"] = written_files
    report["manifest_path"] = str(manifest_path)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True, help="Isolated restored target workspace copy")
    parser.add_argument("--mapping", type=Path, required=True, help="Path to curation mapping JSON")
    parser.add_argument("--forbid-source", type=Path, help="Optional source workspace path to guard against overlap")
    parser.add_argument("--allow-modified", action="store_true", help="Proceed even if base_source_digests differ")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preview", action="store_true", help="Read-only preview of planned changes")
    mode.add_argument("--apply", action="store_true", help="Apply migration to isolated target copy")
    args = parser.parse_args(argv)
    try:
        mapping = json.loads(args.mapping.read_text(encoding="utf-8"))
        result = run_curation(
            args.workspace,
            mapping,
            apply=args.apply,
            forbid_source=args.forbid_source,
            allow_modified=args.allow_modified,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        parser.exit(1, f"curation_apply: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
