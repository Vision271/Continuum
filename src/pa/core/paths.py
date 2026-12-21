"""Canonical locations for a PA workspace."""

from dataclasses import dataclass
from pathlib import Path


def contained(root: Path, path: Path) -> Path:
    """Reject paths outside root and paths redirected by symlinks or junctions."""
    if not path.is_relative_to(root) or path.resolve() != path:
        raise ValueError(f"path escapes its root or is redirected: {path}")
    return path


@dataclass(frozen=True)
class WorkspaceLayout:
    workspace: Path

    def __post_init__(self) -> None:
        contained(self.workspace, self.workspace)

    @property
    def pa_dir(self) -> Path:
        return contained(self.workspace, self.workspace / "pa")

    @property
    def profile_path(self) -> Path:
        root = self.pa_dir
        return contained(root, root / "profile.json")

    @property
    def self_path(self) -> Path:
        root = self.pa_dir
        return contained(root, root / "self.md")

    @property
    def situation_dir(self) -> Path:
        root = self.pa_dir
        return contained(root, root / "situation")

    @property
    def situation_chat_path(self) -> Path:
        root = self.situation_dir
        return contained(root, root / "chat.md")

    @property
    def guidance_dir(self) -> Path:
        root = self.pa_dir
        return contained(root, root / "guidance")

    @property
    def interface_dir(self) -> Path:
        root = self.pa_dir
        return contained(root, root / "interface")

    @property
    def interface_agents_path(self) -> Path:
        root = self.interface_dir
        return contained(root, root / "AGENTS.md")

    @property
    def interface_resources_path(self) -> Path:
        root = self.interface_dir
        return contained(root, root / "resources.json")

    @property
    def persona_dir(self) -> Path:
        root = self.pa_dir
        return contained(root, root / "persona")

    @property
    def memory_dir(self) -> Path:
        root = self.pa_dir
        return contained(root, root / "memory")

    @property
    def continuity_dir(self) -> Path:
        root = self.pa_dir
        return contained(root, root / "continuity")

    @property
    def runtime_dir(self) -> Path:
        root = self.pa_dir
        return contained(root, root / "runtime")

    @property
    def recall_state_path(self) -> Path:
        root = self.runtime_dir
        return contained(root, root / "recall-state.sqlite")

    @property
    def active_session_path(self) -> Path:
        root = self.runtime_dir
        return contained(root, root / "active-session.json")

    @property
    def handoff_slot_path(self) -> Path:
        root = self.runtime_dir
        return contained(root, root / "handoff.json")

    @property
    def activities_dir(self) -> Path:
        root = self.runtime_dir
        return contained(root, root / "activities")

    @property
    def recent_activity_path(self) -> Path:
        root = self.runtime_dir
        return contained(root, root / "recent_activity.json")

    @property
    def artifacts_path(self) -> Path:
        root = self.runtime_dir
        return contained(root, root / "artifacts.json")

    @property
    def schedules_path(self) -> Path:
        root = self.runtime_dir
        return contained(root, root / "schedules.json")

    @property
    def runs_path(self) -> Path:
        root = self.runtime_dir
        return contained(root, root / "runs.jsonl")

    @property
    def pending_sessions_path(self) -> Path:
        root = self.runtime_dir
        return contained(root, root / "pending-sessions.json")

    @property
    def pending_renames_path(self) -> Path:
        root = self.runtime_dir
        return contained(root, root / "pending-renames.json")

    @property
    def worker_log_path(self) -> Path:
        root = self.runtime_dir
        return contained(root, root / "worker.log")
