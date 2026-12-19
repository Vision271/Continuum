"""Inference, transcript, and harness contracts."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Sequence


class LLMBackend(Protocol):
    def complete(self, prompt: str, *, model: str, effort: str | None = None,
                 timeout: float = 60.0) -> str: ...


@dataclass(frozen=True)
class TranscriptMessage:
    seq: int
    role: str
    date: str
    text: str


@dataclass(frozen=True)
class SessionRef:
    session_id: str
    transcript_path: Path


class TranscriptSource(Protocol):
    def resolve_session(self, workspace: Path, session_ref: str) -> SessionRef | None: ...

    def read_messages(self, session: SessionRef) -> Sequence[TranscriptMessage]: ...


class HarnessAdapter(Protocol):
    name: str

    def attach(self, workspace: Path) -> Path: ...

    def detach(self, workspace: Path) -> None: ...

    def verify(self, workspace: Path) -> None: ...
