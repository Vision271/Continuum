"""Load and validate the workspace profile without resolving credentials."""

from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta, timezone, tzinfo
import json
import math
from pathlib import Path, PureWindowsPath
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .paths import WorkspaceLayout, contained
from .providers import validate_url

_PROFILE_LIMIT = 16_384
# Legacy profile fields; in-session maintenance uses the active session's model.
_DEFAULT_MODEL = "default"
_EFFORTS = (None, "low", "medium", "high", "xhigh", "max")


def resolve_timezone(spec: str | None) -> tzinfo | None:
    if spec is None:
        return None
    if not isinstance(spec, str) or not 1 <= len(key := spec.strip()) <= 64:
        raise ValueError("timezone must be a nonempty string of at most 64 characters")
    if key.upper() in ("Z", "UTC"):
        return timezone.utc
    if match := re.fullmatch(r"(?:UTC)?([+-])(?:([0-9]{1,2})(?::([0-9]{2}))?|([0-9]{4}))", key, re.IGNORECASE):
        sign, hour, minute, compact = match.groups()
        hours, minutes = (int(compact[:2]), int(compact[2:])) if compact else (int(hour), int(minute or 0))
        if hours <= 23 and minutes <= 59:
            offset = timedelta(hours=hours, minutes=minutes)
            return timezone(-offset if sign == "-" else offset)
    else:
        try:
            return ZoneInfo(key)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            pass
    raise ValueError(f"invalid or unavailable timezone: {spec!r}; use a fixed offset like +08:00 or install tzdata")


def now_in(tz: tzinfo | None = None) -> datetime:
    return datetime.now(tz) if tz is not None else datetime.now().astimezone()


def today_in(tz: tzinfo | None = None) -> date:
    return now_in(tz).date()


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key in workspace profile")
        result[key] = value
    return result


def _read_text(path: Path, limit: int) -> str:
    if not path.is_file():
        if not path.exists():
            raise FileNotFoundError(path)
        raise ValueError(f"expected a regular file: {path}")
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"file exceeds {limit} bytes: {path}")
    return raw.decode("utf-8-sig")


def _object(value: object, name: str, keys: set[str]) -> dict:
    if not isinstance(value, dict) or value.keys() - keys:
        raise ValueError(f"invalid {name} settings; use api_key_env for credentials")
    return value


def _model_and_effort(model: str, effort: str | None) -> None:
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model must be a nonempty string")
    if effort not in _EFFORTS:
        raise ValueError("invalid reasoning effort")


def _credential_env(value: str | None) -> None:
    if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value)):
        raise ValueError("api_key_env must name an environment variable")


@dataclass(frozen=True)
class ExtractConfig:
    enabled: bool = False
    provider: str = "harness"
    model: str = _DEFAULT_MODEL
    effort: str | None = None
    min_turns: int = 4
    base_url: str | None = None
    api_key_env: str | None = None

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or type(self.min_turns) is not int or self.min_turns < 1:
            raise ValueError("extract.enabled must be boolean and extract.min_turns a positive integer")
        if self.provider not in ("harness", "openai"):
            raise ValueError("extract.provider must be harness or openai")
        _model_and_effort(self.model, self.effort)
        _credential_env(self.api_key_env)
        if self.base_url is not None or self.provider == "openai":
            if not isinstance(self.base_url, str):
                raise ValueError("extract requires a URL for the selected provider")
            validate_url(self.base_url)


@dataclass(frozen=True)
class RetrievalConfig:
    base_url: str
    model: str
    api_key_env: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.base_url, str):
            raise ValueError("retrieval.base_url must be a URL string")
        validate_url(self.base_url)
        _model_and_effort(self.model, None)
        _credential_env(self.api_key_env)


@dataclass(frozen=True)
class RecallConfig:
    min_score: float = 0.65
    min_cosine: float = 0.62
    rerank_top_n: int = 8

    def __post_init__(self) -> None:
        if (type(self.min_score) not in (int, float) or type(self.min_cosine) not in (int, float)
                or not math.isfinite(self.min_score) or not math.isfinite(self.min_cosine)
                or not 0 <= self.min_score <= 1 or not 0 <= self.min_cosine <= 1):
            raise ValueError("recall.min_score and recall.min_cosine must be between 0 and 1")
        if type(self.rerank_top_n) is not int or not 1 <= self.rerank_top_n <= 30:
            raise ValueError("recall.rerank_top_n must be an integer between 1 and 30")
        object.__setattr__(self, "min_score", float(self.min_score))
        object.__setattr__(self, "min_cosine", float(self.min_cosine))


@dataclass(frozen=True)
class HandoffConfig:
    model: str = _DEFAULT_MODEL
    effort: str | None = None
    auto: bool = True
    rename: bool = True

    def __post_init__(self) -> None:
        if type(self.auto) is not bool:
            raise ValueError("handoff.auto must be boolean")
        if type(self.rename) is not bool:
            raise ValueError("handoff.rename must be boolean")
        _model_and_effort(self.model, self.effort)
        object.__setattr__(self, "model", self.model.strip())


@dataclass(frozen=True)
class DailyConfig:
    keep_days: int = 7

    def __post_init__(self) -> None:
        if type(self.keep_days) is not int or not 1 <= self.keep_days <= 30:
            raise ValueError("daily.keep_days must be an integer between 1 and 30")


def _namespace(value: object) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value)
            or re.fullmatch(r"con|prn|aux|nul|com[0-9]|lpt[0-9]", value)):
        raise ValueError("invalid memory_namespace")
    return value


@dataclass(frozen=True)
class WorkspaceProfile:
    layout: WorkspaceLayout
    memory_enabled: bool = False
    memory_namespace: str | None = None
    recall_enabled: bool = False
    extract: ExtractConfig = ExtractConfig()
    embedding: RetrievalConfig | None = None
    rerank: RetrievalConfig | None = None
    recall: RecallConfig = RecallConfig()
    handoff: HandoffConfig = HandoffConfig()
    daily: DailyConfig = DailyConfig()
    timezone: str | None = None
    user_call: str | None = None

    @property
    def tz(self) -> tzinfo | None:
        return resolve_timezone(self.timezone)


def load_profile(workspace: Path) -> WorkspaceProfile:
    layout = WorkspaceLayout(workspace)
    if not workspace.is_dir():
        raise ValueError("expected a canonical workspace directory")
    try:
        text = _read_text(layout.profile_path, _PROFILE_LIMIT)
    except FileNotFoundError:
        return WorkspaceProfile(layout)

    obj = _object(json.loads(text, object_pairs_hook=_unique_object), "profile", {
        "memory_enabled", "memory_namespace", "recall_enabled", "extract", "embedding", "rerank", "recall", "handoff",
        "daily", "timezone", "user_call",
    })
    memory, recall = obj.get("memory_enabled"), obj.get("recall_enabled", False)
    if type(memory) is not bool or type(recall) is not bool:
        raise ValueError("memory_enabled is required; it and recall_enabled must be booleans")
    namespace = None
    if memory or "memory_namespace" in obj:
        namespace = _namespace(obj.get("memory_namespace"))
        root = layout.memory_dir
        contained(root, root / namespace)

    timezone_spec = obj.get("timezone")
    if timezone_spec is not None:
        resolve_timezone(timezone_spec)
        timezone_spec = timezone_spec.strip()

    user_call = obj.get("user_call")
    if user_call is not None:
        if (not isinstance(user_call, str) or any(ch in user_call for ch in "\r\n\0<>")
                or not 1 <= len(user_call := user_call.strip()) <= 64):
            raise ValueError("user_call must be a single-line nonempty string of at most 64 characters without < or >")

    def retrieval(name: str) -> RetrievalConfig | None:
        if name not in obj:
            return None
        settings = _object(obj[name], name, {"base_url", "model", "api_key_env"})
        if not {"base_url", "model"} <= settings.keys():
            raise ValueError(f"{name} requires base_url and model")
        return RetrievalConfig(**settings)

    return WorkspaceProfile(
        layout=layout, memory_enabled=memory, memory_namespace=namespace, recall_enabled=recall,
        extract=ExtractConfig(**_object(obj.get("extract", {}), "extract", {f.name for f in fields(ExtractConfig)})),
        embedding=retrieval("embedding"), rerank=retrieval("rerank"), timezone=timezone_spec, user_call=user_call,
        recall=RecallConfig(**_object(obj.get("recall", {}), "recall", {"min_score", "min_cosine", "rerank_top_n"})),
        handoff=HandoffConfig(**_object(obj.get("handoff", {}), "handoff", {"model", "effort", "auto", "rename"})),
        daily=DailyConfig(**_object(obj.get("daily", {}), "daily", {"keep_days"})),
    )
