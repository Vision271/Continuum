"""Workspace setup, diagnostics, and memory maintenance for the CLI."""

import json
import os
from pathlib import Path

from pa.core.paths import WorkspaceLayout, contained
from pa.core.profile import RetrievalConfig, WorkspaceProfile, load_profile
from pa.core.providers import OpenAIEmbedder
from pa.harnesses.dsh.attach import DshHarness
from pa.harnesses.ownership import read_host_marker
from pa.memory import index
from pa.memory.store import MemoryStore, RetrieveOptions, retrieval_store
from pa.persona.assets import read_asset_bytes

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PROFILE_EXAMPLE = _REPO_ROOT / "workspace-example" / "pa" / "profile.json.example"


def init_workspace(workspace: Path) -> Path:
    root = workspace.resolve() / "pa"
    root.mkdir(parents=True)
    for relative in ("situation", "guidance", "interface", "memory", "runtime"):
        (root / relative).mkdir(parents=True, exist_ok=True)
    try:
        profile = _PROFILE_EXAMPLE.read_bytes()
    except FileNotFoundError:
        default = {
            "memory_enabled": False,
            "memory_namespace": "advisor",
            "recall_enabled": False,
            "extract": {"enabled": False, "provider": "harness"},
        }
        profile = (json.dumps(default, indent=2) + "\n").encode("utf-8")
    with (root / "profile.json").open("xb") as stream:
        stream.write(profile)
    return root


def _plugin_status(workspace: Path) -> str:
    layout = WorkspaceLayout(workspace)
    host = read_host_marker(layout)
    if host == "dsh":
        try:
            DshHarness().verify(workspace)
        except (OSError, ValueError, RuntimeError) as exc:
            return f"dsh:invalid: {exc}"
        return "dsh:ok"
    return f"other:{host}" if host else "missing"


def _asset_status(layout: WorkspaceLayout, path: Path | None) -> dict:
    if path is None:
        return {"status": "unset", "bytes": 0}
    try:
        size = len(read_asset_bytes(contained(layout.pa_dir, path)))
    except FileNotFoundError:
        return {"status": "missing", "bytes": 0}
    except (OSError, ValueError, RuntimeError):
        return {"status": "error", "bytes": 0}
    return {"status": "ok", "bytes": size}


def _embedding_status(config: RetrievalConfig | None, timeout: float) -> str:
    if config is None:
        return "unconfigured"
    key = os.environ.get(config.api_key_env) if config.api_key_env else None
    if config.api_key_env and not key:
        return "unreachable"
    try:
        OpenAIEmbedder(config.base_url, config.model, key, timeout=timeout).embed(["PA doctor"])
    except (OSError, ValueError, KeyError, TypeError):
        return "unreachable"
    return "ok"


def doctor(workspace: Path, *, probe_timeout: float = 1.5) -> dict:
    workspace = workspace.resolve()
    layout = WorkspaceLayout(workspace)
    errors = {}
    profile_status, profile = "ok", None
    try:
        profile = load_profile(workspace)
        if not layout.profile_path.exists():
            profile_status = "missing"
    except (OSError, ValueError, RuntimeError) as exc:
        profile_status = f"invalid: {exc}"

    count = 0
    if profile and profile.memory_enabled:
        try:
            sources = index.sources(layout.memory_dir, profile.memory_namespace)
            count = sum(block.entry.status == "active" for source in sources.values() for block in source.parse())
        except (OSError, ValueError, RuntimeError) as exc:
            errors["memory"] = str(exc)

    occupied = False
    try:
        occupied = layout.handoff_slot_path.exists()
    except (OSError, ValueError, RuntimeError) as exc:
        errors["handoff_slot"] = str(exc)

    report = {
        "workspace": str(workspace),
        "plugin": _plugin_status(workspace),
        "profile": profile_status,
        "memory_enabled": profile.memory_enabled if profile else None,
        "memory_namespace": profile.memory_namespace if profile else None,
        "recall_enabled": profile.recall_enabled if profile else None,
        "extract_enabled": profile.extract.enabled if profile else None,
        "handoff_auto": profile.handoff.auto if profile else None,
        "zone_a": {
            "self": _asset_status(layout, layout.self_path if profile else None),
            "situation_chat": _asset_status(layout, layout.situation_chat_path if profile else None),
        },
        "memory": {"entry_count": count},
        "embedding": _embedding_status(profile.embedding if profile else None, probe_timeout),
        "handoff_slot": "occupied" if occupied else "empty",
    }
    if errors:
        report["errors"] = errors
    return report


def format_doctor(report: dict) -> str:
    lines = [
        f"Workspace: {report['workspace']}",
        f"Plugin: {report['plugin']}",
        f"Profile: {report['profile']}",
        f"Memory: enabled={report['memory_enabled']}, namespace={report['memory_namespace']}, "
        f"active entries={report['memory']['entry_count']}",
        f"Recall: {report['recall_enabled']}; Extract: {report['extract_enabled']}; "
        f"Automatic handoff: {report['handoff_auto']}",
        "Zone A: " + ", ".join(f"{kind}={asset['status']} ({asset['bytes']} bytes)"
                              for kind, asset in report["zone_a"].items()),
        f"Embedding: {report['embedding']}",
        f"Handoff slot: {report['handoff_slot']}",
    ]
    lines.extend(f"{check}: {error}" for check, error in report.get("errors", {}).items())
    return "\n".join(lines)


def _memory_profile(workspace: Path) -> WorkspaceProfile:
    profile = load_profile(workspace.resolve())
    if not (profile.memory_enabled and profile.memory_namespace):
        raise ValueError("workspace memory must be enabled with a namespace")
    return profile


def memory_search(workspace: Path, query: str, *, top_k: int = 8, side: str = "all") -> list[dict]:
    from pa.memory.markdown import entry_side

    profile = _memory_profile(workspace)
    hits = retrieval_store(profile).retrieve(RetrieveOptions(profile.memory_namespace, query, top_k=top_k, side=side))
    return [{"id": hit.entry.id, "side": entry_side(hit.entry.file_path, profile.memory_namespace),
             "occurred_at": hit.entry.occurred_at, "title": hit.entry.title,
             "score": hit.score, "match_sources": list(hit.match_sources), "content": hit.entry.content}
            for hit in hits]


def memory_rebuild_index(workspace: Path) -> dict:
    profile = _memory_profile(workspace)
    return MemoryStore(profile.layout).rebuild_index(profile.memory_namespace)


def memory_warm_vectors(workspace: Path, *, max_batches: int = 16) -> dict[str, int]:
    """Embed every chunk still missing a cached vector, in bounded rounds."""
    if type(max_batches) is not int or not 1 <= max_batches <= 64:
        raise ValueError("max_batches must be an integer between 1 and 64")
    profile = _memory_profile(workspace)
    store = retrieval_store(profile)
    written: dict[str, int] = {}
    for _ in range(1000):
        filled = store.warm_vectors(profile.memory_namespace, max_batches=max_batches)
        if not any(filled.values()):
            return written
        for space, count in filled.items():
            written[space] = written.get(space, 0) + count
    return written
