"""Host-neutral memory storage, hybrid recall, and direct edits."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone, tzinfo
from hashlib import sha256
from pathlib import Path
import math
import os
import re
import secrets
import sqlite3
import tempfile
from typing import Sequence

from . import index
from .markdown import ID, SIDES, Block, MemoryEntry, parse_date, parse_single, render, validate_namespace
from queue import Empty, Queue
import struct
from threading import Lock, Thread
from time import monotonic
from typing import Callable, Protocol

from pa.core.fsio import replace_with_retry
from pa.core.paths import WorkspaceLayout
from pa.core.profile import today_in
from pa.core.providers import HTTPReranker, OpenAIEmbedder


MAX_CHANGELOG_ENTRIES = 50
MAX_USER_PROFILE_BYTES = 4096
_PROFILE_TAG = re.compile(r"<\s*/?\s*(?:pa_memory|pa_handoff|pa_zone_a|pa_user_profile|pa_time|self_context)\b", re.IGNORECASE)


class Embedder(Protocol):
    @property
    def space(self) -> str: ...

    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]: ...


class Reranker(Protocol):
    def score(self, query: str, documents: Sequence[str]) -> Sequence[float]:
        """Return one score in [0, 1] per document, in input order."""
        ...


class DeadlineRunner:
    """Return by the deadline; do not start another call while one is stuck."""

    def __init__(self, deadline: float, label: str):
        if not math.isfinite(deadline) or deadline <= 0:
            raise ValueError("positive finite inference deadline required")
        self.deadline = deadline
        self.label = label
        self._available = Lock()

    def run(self, operation: Callable):
        if not self._available.acquire(blocking=False):
            return None
        result = Queue(maxsize=1)

        def invoke():
            value = None
            try:
                value = operation()
            except Exception:
                # Do not log exception messages: provider errors can contain private data.
                pass
            finally:
                self._available.release()
                result.put(value)

        try:
            Thread(target=invoke, daemon=True, name=f"pa-{self.label}").start()
        except RuntimeError:
            self._available.release()
            return None
        try:
            return result.get(timeout=self.deadline)
        except Empty:

            return None


class EmbeddingRoute:
    """Per-model circuit breaker: after 3 failures, wait 5 minutes before probing again."""

    def __init__(self, embedder: Embedder, deadline: float):
        self.embedder = embedder
        self.space = embedder.space
        if not isinstance(self.space, str) or not self.space.strip():
            raise ValueError("embedding provider requires a nonempty cache space")
        self.runner = DeadlineRunner(deadline, "embedding")
        self.failures = 0
        self.retry_at = 0.0
        self._call = Lock()

    def embed(self, texts: Sequence[str]):
        if not self._call.acquire(blocking=False):
            return None
        try:
            if monotonic() < self.retry_at:
                return None

            def operation():
                output = tuple(_unit(row) for row in self.embedder.embed(texts))
                if len(output) != len(texts) or any(len(row) != len(output[0]) for row in output):
                    raise ValueError("inconsistent embedding response")
                return output

            values = self.runner.run(operation)
            if values is None:
                self.failures += 1
                if self.failures >= 3:
                    self.retry_at = monotonic() + 300
            else:
                self.failures = 0
                self.retry_at = 0.0
            return values
        finally:
            self._call.release()


def _unit(values) -> tuple[float, ...]:
    row = tuple(float(x) for x in values)
    if not 0 < len(row) <= 8192 or not all(math.isfinite(x) for x in row):
        raise ValueError("invalid embedding vector")
    norm = math.hypot(*row)
    if not norm or not math.isfinite(norm):
        raise ValueError("invalid embedding norm")
    return tuple(x / norm for x in row)


def pack(vector: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def cosine_scores(query: Sequence[float], blobs: dict[bytes, bytes]) -> dict[bytes, float]:
    size = len(query)
    usable = [(key, blob) for key, blob in blobs.items() if len(blob) == size * 4]
    if len(usable) >= 5000:
        try:
            import numpy as np
        except ImportError:
            pass
        else:
            result = {}
            for i in range(0, len(usable), 4096):
                batch = usable[i:i + 4096]
                matrix = np.frombuffer(b"".join(blob for _, blob in batch), dtype="<f4").reshape(-1, size)
                scores = matrix @ np.asarray(query, dtype="<f4")
                result.update((key, float(score)) for (key, _), score in zip(batch, scores))
            return result
    return {key: sum(x * y for x, y in zip(query, struct.unpack(f"<{size}f", blob))) for key, blob in usable}


@dataclass(frozen=True)
class RetrieveOptions:
    namespace: str
    query: str
    top_k: int = 8
    max_tokens: int = 800
    include_superseded: bool = False
    time_range: dict[str, str] | None = None
    side: str = "all"


@dataclass(frozen=True)
class RetrieveResult:
    entry: MemoryEntry
    score: float
    match_sources: tuple[str, ...]


class StaleProposalError(ValueError):
    """The on-disk memory changed during a write."""


def _atomic_write(path: Path, raw: str, *, original: bytes | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".pa-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        if original is not None and (path.read_bytes() if path.exists() else b"") != original:
            raise StaleProposalError(f"memory file changed during write: {path.name}")
        replace_with_retry(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _validate_channel(channel: str) -> None:
    if channel not in ("agent", "auto"):
        raise ValueError(f"unknown changelog channel: {channel!r}")


def _stage_file(db, files: dict[str, index.Source], root: Path, path: Path, namespace: str, raw: str) -> index.Source:
    rel = path.relative_to(root).as_posix()
    scoped = {key: src for key, src in files.items() if src.namespace == namespace}
    scoped[rel] = index.Source(namespace, path, rel, raw, sha256(raw.encode("utf-8")).hexdigest())
    index.sync(db, scoped, namespace)
    return scoped[rel]


def _recency(entry: MemoryEntry, today: date) -> float:
    if entry.decay_policy == "none":
        return 1.0
    half_life, alpha = (90, 0.2) if entry.decay_policy == "normal" else (14, 0.3)
    age = max(0, (today - parse_date(entry.occurred_at)).days)
    return 1 + alpha * (math.exp(-math.log(2) * age / half_life) - 0.5)


def _estimated_tokens(entry: MemoryEntry) -> int:
    # Tokenizers differ across hosts; keep a conservative allowance for CJK and markup.
    text = f"{entry.id}\n{entry.title}\n{entry.content}"
    ascii_count = sum(c.isascii() for c in text)
    return (ascii_count + 2) // 3 + (len(text) - ascii_count) * 2 + 16


def _vector_queries(query: str) -> list[str]:
    if len(query) <= 120:
        return [query]
    segments = [seg.strip() for seg in re.split(r"[\n。！？!?]+", query) if len(seg.strip()) >= 12]
    if len(segments) <= 1:
        return [query]
    return [query, *segments[:3]]


class MemoryStore:
    """Use one memory directory (the directory containing namespaces and _state)."""

    def __init__(self, root: WorkspaceLayout | str | Path, *, min_score: float = 0.35, min_cosine: float = 0.58,
                 embedders: Sequence[Embedder] = (), reranker: Reranker | None = None,
                 embedding_deadline: float = 1.5, rerank_deadline: float = 0.8, embedding_batch: int = 16,
                 rerank_top_n: int = 8, tz: tzinfo | None = None):
        if not 0 <= min_score <= 1 or not 0 <= min_cosine <= 1:
            raise ValueError("min_score and min_cosine must be between 0 and 1")
        if type(embedding_batch) is not int or not 1 <= embedding_batch <= 128:
            raise ValueError("embedding_batch must be an integer between 1 and 128")
        if not 0 < rerank_deadline <= 0.8:
            raise ValueError("rerank_deadline must be in (0, 0.8] seconds")
        if type(rerank_top_n) is not int or not 1 <= rerank_top_n <= 30:
            raise ValueError("rerank_top_n must be an integer between 1 and 30")
        self.root = root.memory_dir if isinstance(root, WorkspaceLayout) else Path(root).absolute()
        self.tz = tz
        self.min_score = min_score
        self.min_cosine = min_cosine
        self._routes = tuple(EmbeddingRoute(provider, embedding_deadline) for provider in embedders)
        if len(self._routes) > 2 or len(set(route.space for route in self._routes)) != len(self._routes):
            raise ValueError("configure at most two distinct embedding spaces")
        self._embedding_batch = embedding_batch
        self._rerank_top_n = rerank_top_n
        self._reranker = reranker
        self._rerank_runner = DeadlineRunner(rerank_deadline, "rerank")

    @property
    def state_dir(self) -> Path:
        return index.contained(self.root, self.root / "_state")

    @contextmanager
    def _transaction(self):
        index.contained(self.root, self.root).mkdir(parents=True, exist_ok=True)
        state = self.state_dir
        state.mkdir(exist_ok=True)
        path = index.contained(self.root, state / "index.sqlite")
        for suffix in ("-journal", "-wal", "-shm"):
            index.contained(state, state / (path.name + suffix))
        db = index.connect(path)
        try:
            with db:
                # Serialize cooperating writers (including index sync) across processes.
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def user_profile_path(self, namespace: str, profile_id: str = "default") -> Path:
        validate_namespace(namespace)
        pid = (profile_id or "default").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", pid) or re.fullmatch(r"con|prn|aux|nul|com[0-9]|lpt[0-9]", pid):
            raise ValueError(f"invalid profile_id: {profile_id!r}")
        named = index.contained(self.root, self.root / namespace / "profiles" / f"{pid}.md")
        if pid == "default" and not named.exists():
            legacy = index.contained(self.root, self.root / namespace / "profile.md")
            if legacy.exists():
                return legacy
        return named

    def read_user_profile(self, namespace: str, profile_id: str = "default") -> str:
        path = self.user_profile_path(namespace, profile_id)
        if not path.exists():
            return ""
        if not path.is_file():
            raise ValueError("user profile must be a regular file")
        with path.open("rb") as handle:
            raw = handle.read(MAX_USER_PROFILE_BYTES + 1)
        if len(raw) > MAX_USER_PROFILE_BYTES:
            raise ValueError("user profile exceeds 4096 bytes")
        text = raw.decode("utf-8-sig")
        if "\x00" in text:
            raise ValueError("user profile contains a NUL character")
        return text.strip()

    def write_user_profile(self, namespace: str, content: str, *, profile_id: str = "default",
                           reason: str = "", channel: str = "agent") -> str:
        _validate_channel(channel)
        if not isinstance(content, str) or "\x00" in content or _PROFILE_TAG.search(content):
            raise ValueError("invalid user profile content")
        normalized = content.replace("\r\n", "\n").strip()
        text = normalized + "\n" if normalized else ""
        if len(text.encode("utf-8")) > MAX_USER_PROFILE_BYTES:
            raise ValueError("user profile exceeds 4096 bytes")
        pid = (profile_id or "default").strip()
        path = self.user_profile_path(namespace, pid)
        with self._transaction():
            try:
                original = path.read_bytes()
            except FileNotFoundError:
                original = b""
            before = original.decode("utf-8-sig").strip()
            if text:
                path.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write(path, text, original=original)
            elif path.exists():
                if path.read_bytes() != original:
                    raise StaleProposalError(f"memory file changed during write: {path.name}")
                path.unlink()
            entry_id = "profile" if pid == "default" else f"profile:{pid}"
            self._record_change(channel, action="profile_update", namespace=namespace, entry_id=entry_id,
                                title=f"user_profile({pid})" if pid != "default" else "user_profile",
                                reason=reason, before=before, after=normalized)
        return normalized

    def add(self, *, namespace: str, title: str, content: str, type: str | None = None,
            decay_policy: str | None = None, occurred_at: str, source_session: str = "manual",
            entities: tuple[str, ...] = (), status: str = "active", channel: str = "agent",
            side: str = "person", profile_id: str = "default") -> MemoryEntry:
        validate_namespace(namespace)
        parse_date(occurred_at)
        if status != "active":
            raise ValueError("append-only writes create active entries only")
        if side not in SIDES:
            raise ValueError("side must be 'person', 'self', or 'knowledge'")
        if side == "knowledge":
            if decay_policy is None:
                decay_policy = "none"
            elif decay_policy != "none":
                raise ValueError("knowledge entries must use decay_policy='none'")
            if type is None:
                type = "fact"
        elif type is None or decay_policy is None:
            raise ValueError("type and decay_policy are required")
        updated = today_in(self.tz).isoformat()
        if side == "self":
            rel = f"{namespace}/self/self.md"
        elif side == "knowledge":
            rel = f"{namespace}/knowledge/knowledge.md"
        elif decay_policy == "none":
            pid = (profile_id or "default").strip()
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", pid) or re.fullmatch(r"con|prn|aux|nul|com[0-9]|lpt[0-9]", pid):
                raise ValueError(f"invalid profile_id: {profile_id!r}")
            rel = f"{namespace}/people/{pid}.md"
        else:
            rel = f"{namespace}/events/{occurred_at[:7]}.md"
        dest = index.contained(self.root, self.root / rel)
        with self._transaction() as db:
            files = index.sources(self.root)
            index.sync(db, files, None)
            entry = MemoryEntry(self._new_id(db, updated), namespace, title, content, type, decay_policy, status,
                                occurred_at, updated, source_session, tuple(entities), rel)
            return self._append_new(db, files, dest, entry, channel=channel)

    @staticmethod
    def _new_id(db, updated: str, reserved=()) -> str:
        while True:
            entry_id = f"mem_{updated.replace('-', '')}_{secrets.token_hex(3)}"
            if entry_id not in reserved and db.execute("SELECT 1 FROM entries WHERE id=?", (entry_id,)).fetchone() is None:
                return entry_id

    def _record_change(self, channel: str, *, action: str, namespace: str, entry_id: str, title: str,
                       reason: str = "", before: str | None = None, after: str | None = None) -> None:
        path = index.contained(self.root, self.root / "_changelog" / f"{channel}.md")
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = [f"### [{stamp}] {action} {entry_id} ({namespace})"]
        for label, value in (("title", title), ("reason", reason), ("before", before), ("after", after)):
            if value and (flat := " ".join(value.splitlines()).strip()):
                lines.append(f"- {label}: {flat}")
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        separator = "\n### ["
        entries = ("\n" + old + "\n" + "\n".join(lines)).rsplit(separator, MAX_CHANGELOG_ENTRIES)[1:]
        _atomic_write(path, "### [" + separator.join(entries) + "\n")

    def _append_new(self, db, files, dest: Path, entry: MemoryEntry, *, channel: str) -> MemoryEntry:
        """Internal append under the writer transaction; the caller owns ID allocation."""
        _validate_channel(channel)
        rel = dest.relative_to(self.root).as_posix()
        block = render(entry)
        old = files[rel].raw if rel in files else ""
        newline = "\r\n" if "\r\n" in old else "\n"
        suffix = "" if not old or old.endswith(newline * 2) else newline if old.endswith(newline) else newline * 2
        canonical = parse_single(block, entry.namespace).entry
        next_raw = old + suffix + block.replace("\n", newline) + newline
        staged = _stage_file(db, files, self.root, dest, entry.namespace, next_raw)
        _atomic_write(dest, next_raw, original=old.encode("utf-8"))
        files[rel] = staged
        self._record_change(channel, action="add", namespace=entry.namespace, entry_id=entry.id,
                            title=canonical.title, after=canonical.content)
        return replace(canonical, file_path=rel)

    def rebuild_index(self, namespace: str | None = None) -> dict[str, int]:
        with self._transaction() as db:
            files = index.sources(self.root, namespace)
            index.sync(db, files, namespace, force=True)
            return {"indexed_count": sum(len(src.parse()) for src in files.values())}

    @staticmethod
    def _get_entries(files: dict[str, index.Source]):
        by_path = {}

        def get(entry_id: str, path: str) -> MemoryEntry:
            if path not in by_path:
                by_path[path] = {b.entry.id: b.entry for b in files[path].parse()}
            return by_path[path][entry_id]

        return get

    def _cache(self, space: str, values: dict[bytes, bytes]) -> int:
        if not values:
            return 0
        try:
            with self._transaction() as db:
                return index.cache_vectors(db, space, values)
        except sqlite3.OperationalError as exc:
            # Python 3.10 does not expose sqlite_errorcode/SQLITE_BUSY.
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            return 0

    @staticmethod
    def _missing(rows):
        return {key: (entry_id, path) for entry_id, path, key, blob in rows if blob is None}

    @staticmethod
    def _payloads(missing, get_entry):
        parts = {}
        for key, (entry_id, path) in missing:
            if entry_id not in parts:
                parts[entry_id] = dict(index.chunk_parts(get_entry(entry_id, path)))
            yield parts[entry_id][key]

    def warm_vectors(self, namespace: str, *, max_batches: int = 16,
                     include_superseded: bool = False) -> dict[str, int]:
        """Warm bounded batches per configured model outside the synchronous read path."""
        validate_namespace(namespace)
        if type(max_batches) is not int or max_batches < 1:
            raise ValueError("max_batches must be a positive integer")
        scope = index.eligibility(namespace, include_superseded, None, None)
        filled = {}
        for route in self._routes:
            with self._transaction() as db:
                files = index.sources(self.root, namespace)
                index.sync(db, files, namespace)
                missing = list(self._missing(index.vector_rows(db, route.space, scope, missing_only=True)).items())
            get_entry = self._get_entries(files)
            count = 0
            for pos in range(0, min(len(missing), max_batches * self._embedding_batch), self._embedding_batch):
                batch = missing[pos:pos + self._embedding_batch]
                result = route.embed(list(self._payloads(batch, get_entry)))
                if result is None:
                    break
                count += self._cache(route.space, {key: pack(value) for (key, _), value in zip(batch, result)})
            filled[route.space] = count
        return filled

    def _vector_leg(self, rows, query, get_entry, priorities):
        q_texts = _vector_queries(query)
        active = False
        for route, candidates in rows:
            if not candidates:
                continue
            missing = self._missing(candidates)
            batch = sorted(missing.items(), key=lambda pair: priorities.get(pair[1][0], len(priorities)))[
                :self._embedding_batch]
            values = route.embed([*q_texts, *self._payloads(batch, get_entry)])
            cached = {key: blob for _, _, key, blob in candidates if blob is not None}
            if values is None and batch and cached:
                # A malformed or oversized document batch should not disable already cached vectors.
                values = route.embed(q_texts)
                batch = []
            if values is None:
                continue
            q_vecs = values[:len(q_texts)]
            generated = {key: pack(value) for (key, _), value in zip(batch, values[len(q_texts):])}
            cached.update(generated)
            self._cache(route.space, generated)
            scores: dict[bytes, float] = {}
            for q_vec in q_vecs:
                for key, score in cosine_scores(q_vec, cached).items():
                    if score > scores.get(key, -1.0):
                        scores[key] = score
            if not scores:
                continue
            active = True
            best = {}
            for entry_id, path, key, _ in candidates:
                score = scores.get(key, -1.0)
                if math.isfinite(score) and score > 0 and score >= self.min_cosine:
                    previous = best.get(entry_id)
                    if previous is None or score > previous[1]:
                        best[entry_id] = (path, min(1.0, score))
            ranked = sorted(best.items(), key=lambda pair: (-pair[1][1], pair[0]))[:15]
            return [(get_entry(entry_id, path), score) for entry_id, (path, score) in ranked], True
        return [], active

    def filter_duplicates(self, namespace: str, entries: Sequence[MemoryEntry], *,
                          threshold: float = 0.88) -> list[MemoryEntry]:
        """Drop draft entries whose embedding cosine similarity to an active memory (or earlier draft) >= threshold.

        Fail-open: if no embedder is configured or inference fails, return entries unchanged.
        """
        validate_namespace(namespace)
        if not entries or not self._routes or not math.isfinite(threshold):
            return list(entries)
        scope = index.eligibility(namespace, False, None, None)
        with self._transaction() as db:
            files = index.sources(self.root, namespace)
            index.sync(db, files, namespace)
            get_entry = self._get_entries(files)
            rows = [(route, list(index.vector_rows(db, route.space, scope))) for route in self._routes]
        draft_texts = [f"{entry.title}\n\n{entry.content}" for entry in entries]
        for route, candidates in rows:
            cached = {key: blob for _, _, key, blob in candidates if blob is not None}
            missing = list(self._missing(candidates).items())
            for pos in range(0, len(missing), self._embedding_batch):
                batch = missing[pos:pos + self._embedding_batch]
                values = route.embed(list(self._payloads(batch, get_entry)))
                if values is None:
                    break
                generated = {key: pack(value) for (key, _), value in zip(batch, values)}
                cached.update(generated)
                self._cache(route.space, generated)
            draft_vecs = route.embed(draft_texts)
            if draft_vecs is None or len(draft_vecs) != len(entries):
                continue
            kept = []
            for idx, (entry, vec) in enumerate(zip(entries, draft_vecs)):
                scores = cosine_scores(vec, cached) if cached else {}
                if any(math.isfinite(score) and score >= threshold for score in scores.values()):
                    continue
                kept.append(entry)
                cached[f"draft:{idx}".encode("ascii")] = pack(vec)
            return kept
        return list(entries)

    def _rerank(self, query: str, coarse: list[RetrieveResult]) -> list[RetrieveResult]:
        if not self._reranker or not coarse:
            return coarse

        def operation():
            docs = [f"{hit.entry.title}\n\n{hit.entry.content}" for hit in coarse]
            scores = tuple(float(x) for x in self._reranker.score(query, docs))
            if len(scores) != len(docs) or any(not 0 <= x <= 1 for x in scores):
                raise ValueError("invalid rerank scores")
            return scores

        scores = self._rerank_runner.run(operation)
        if scores is None:
            return coarse
        return [RetrieveResult(hit.entry, score, (*hit.match_sources, "rerank"))
                for hit, score in zip(coarse, scores) if score >= self.min_score]

    def retrieve(self, opts: RetrieveOptions) -> list[RetrieveResult]:
        validate_namespace(opts.namespace)
        if opts.top_k < 0 or opts.max_tokens < 0:
            raise ValueError("top_k and max_tokens cannot be negative")
        bounds = opts.time_range or {}
        start, end = bounds.get("start"), bounds.get("end")
        for value in (start, end):
            if value is not None:
                parse_date(value)
        if start is not None and end is not None and end < start:
            raise ValueError("time_range end precedes start")
        terms = list(dict.fromkeys(index.tokens(opts.query)))[:64]
        if not terms or not opts.top_k or not opts.max_tokens:
            return []
        scope = index.eligibility(opts.namespace, opts.include_superseded, start, end, side=opts.side)
        lexical = []
        proper_nouns = {t for t in terms if len(t) >= 2 and t.isascii() and t.isalnum()}
        matched_proper: set[str] = set()
        with self._transaction() as db:
            files = index.sources(self.root, opts.namespace)
            index.sync(db, files, opts.namespace)
            get_entry = self._get_entries(files)
            total_entries = index.entry_count(db, scope)
            doc_freqs = index.term_doc_freqs(db, terms, scope) if total_entries >= 5 else {}
            if total_entries >= 5:
                present = {
                    t: (math.log((total_entries + 1) / (df + 1)) + 1.0) * (1.3 if t in proper_nouns else 1.0)
                    for t in terms if (df := doc_freqs.get(t, 0)) > 0
                }
                if present:
                    sorted_present = sorted(present.values())
                    absent_base = min(sorted_present[len(sorted_present) // 2], 2.5)
                    weights = {
                        t: present[t] if t in present else absent_base * (1.3 if t in proper_nouns else 1.0)
                        for t in terms
                    }
                else:
                    weights = {t: 1.0 for t in terms}
            else:
                weights = {t: 1.3 if t in proper_nouns else 1.0 for t in terms}
            top_count = min(len(terms), max(4, math.ceil(len(terms) * 0.35)))
            denom = sum(sorted(weights.values(), reverse=True)[:top_count])
            min_matched_weight = 2.0 if total_entries >= 5 and len(terms) > 2 else 0.0
            seen = set()
            query_terms = set(terms)
            lexical_raw: list[tuple[MemoryEntry, float, float]] = []
            for entry_id, path, raw_bm25 in index.candidates(db, terms, scope):
                if entry_id in seen:
                    continue
                seen.add(entry_id)
                entry = get_entry(entry_id, path)
                entity_hits = query_terms.intersection(index.tokens(" ".join((entry.title, *entry.entities))))
                body_hits = query_terms.intersection(index.tokens(entry.content))
                title_weight = sum(weights[t] for t in entity_hits)
                body_weight = sum(weights[t] for t in body_hits - entity_hits)
                matched = entity_hits | body_hits
                matched_weight = 3.0 * title_weight + body_weight
                adjusted_denom = denom + 2.0 * title_weight
                relevance = min(1.0, matched_weight / adjusted_denom) if adjusted_denom > 0 else 0.0
                if matched_weight >= min_matched_weight and relevance >= self.min_score:
                    lexical_raw.append((entry, relevance, max(0.0, -float(raw_bm25))))
                    if matched & proper_nouns:
                        matched_proper.add(entry.id)
                    if len(lexical_raw) == 15:
                        break
            max_bm25 = max((pos for _, _, pos in lexical_raw), default=0.0)
            lexical = [
                (entry, relevance * (0.7 + 0.3 * (pos / max_bm25)) if max_bm25 > 0 else relevance)
                for entry, relevance, pos in lexical_raw
            ]
            lexical_rel = {entry.id: relevance for entry, relevance, _ in lexical_raw}
            rows = [(route, list(index.vector_rows(db, route.space, scope))) for route in self._routes]

        # All inference happens after releasing the SQLite lock, including the optional rerank.
        priorities = {entry.id: rank for rank, (entry, _) in enumerate(lexical)}
        semantic, vector_active = self._vector_leg(rows, opts.query, get_entry, priorities)
        semantic_ids = {entry.id for entry, _ in semantic}
        cos_denom = max(1e-6, 1.0 - self.min_cosine)
        fused: dict[str, RetrieveResult] = {}
        for source, hits in (("bm25", lexical), ("vector", semantic)):
            for entry, raw_score in hits:
                if source == "bm25":
                    if vector_active and entry.id not in semantic_ids:
                        if entry.id not in matched_proper and lexical_rel.get(entry.id, 0.0) < 0.75:
                            continue
                        weight = 0.175
                    elif vector_active:
                        weight = 0.35
                    else:
                        weight = 1.0
                    contrib = weight * raw_score
                else:
                    vec_norm = min(1.0, max(0.0, (raw_score - self.min_cosine) / cos_denom))
                    contrib = vec_norm
                prior = fused.get(entry.id)
                fused[entry.id] = RetrieveResult(entry, contrib + (prior.score if prior else 0),
                                                  (*(prior.match_sources if prior else ()), source))
        today = today_in(self.tz)

        def factor(hit):
            status = 0.5 if hit.entry.status == "superseded" else 1.0
            return _recency(hit.entry, today) * status

        # Score-based fusion keeps relevance gaps intact; damping breaks close ties and historical candidates stay separate.
        coarse_limit = max(opts.top_k, self._rerank_top_n)
        coarse = sorted(fused.values(), key=lambda h: (-h.score, h.entry.id))[:coarse_limit]
        scored = [replace(hit, score=hit.score * factor(hit)) for hit in self._rerank(opts.query, coarse)]
        remaining = opts.max_tokens
        packed = []
        for hit in sorted(scored, key=lambda hit: (-hit.score, hit.entry.id)):
            cost = _estimated_tokens(hit.entry)
            if cost <= remaining:
                packed.append(hit)
                remaining -= cost
                if len(packed) == opts.top_k:
                    break
        return packed

    @staticmethod
    def _find(db, files: dict[str, index.Source], target_id: str) -> tuple[index.Source, Block]:
        if not ID.fullmatch(target_id):
            raise ValueError("invalid target ID")
        row = db.execute("SELECT path FROM entries WHERE id=?", (target_id,)).fetchone()
        if row is not None and row[0] in files:
            source = files[row[0]]
            return source, next(block for block in source.parse() if block.entry.id == target_id)
        raise KeyError(target_id)

    def update(self, target_id: str, replacement_content: str, *, namespace: str | None = None,
               reason: str = "", action: str = "update", channel: str = "agent") -> MemoryEntry:
        _validate_channel(channel)
        if action not in ("update", "supersede"):
            raise ValueError(f"unknown update action: {action!r}")
        with self._transaction() as db:
            files = index.sources(self.root, namespace)
            index.sync(db, files, namespace)
            return self._update_in_tx(db, files, target_id, replacement_content,
                                      reason=reason, action=action, channel=channel)

    def _update_in_tx(self, db, files, target_id: str, replacement_content: str, *, reason: str = "",
                      action: str = "update", channel: str = "agent") -> MemoryEntry:
        source, block = self._find(db, files, target_id)
        before = block.entry
        content = replacement_content.strip().replace("\r\n", "\n")
        if action == "supersede" and before.status == "superseded":
            raise ValueError("entry is already superseded")
        if action == "update" and content == before.content:
            raise ValueError("replacement content is unchanged")
        entry = replace(before, content=content, updated_at=today_in(self.tz).isoformat(),
                        status="superseded" if action == "supersede" else before.status)
        self._write_change(db, files, source, block, render(entry), action=action, channel=channel,
                           reason=reason, after=entry.content)
        return entry

    def delete(self, target_id: str, *, namespace: str | None = None, reason: str = "",
               channel: str = "agent") -> MemoryEntry:
        _validate_channel(channel)
        with self._transaction() as db:
            files = index.sources(self.root, namespace)
            index.sync(db, files, namespace)
            source, block = self._find(db, files, target_id)
            self._write_change(db, files, source, block, "", action="delete", channel=channel, reason=reason)
            return block.entry

    def _write_change(self, db, files, source: index.Source, block: Block, replacement: str, *,
                      action: str, channel: str, reason: str, after: str | None = None) -> None:
        newline = "\r\n" if "\r\n" in block.snapshot else "\n"
        next_raw = source.raw[:block.start] + replacement.replace("\n", newline) + source.raw[block.end:]
        staged = _stage_file(db, files, self.root, source.path, source.namespace, next_raw)
        _atomic_write(source.path, next_raw, original=source.raw.encode("utf-8"))
        files[source.relative] = staged
        self._record_change(channel, action=action, namespace=source.namespace, entry_id=block.entry.id,
                            title=block.entry.title, reason=reason, before=block.entry.content, after=after)


def _key(variable: str | None) -> str | None:
    if variable is None:
        return None
    if value := os.environ.get(variable):
        return value
    raise ValueError(f"missing configured credential environment variable: {variable}")


def retrieval_store(profile, *, min_score: float = 0.35, min_cosine: float = 0.55) -> MemoryStore:
    """Build a MemoryStore wired with any configured embedding/rerank providers whose credentials exist."""
    embedding, rerank = profile.embedding, profile.rerank
    # An unavailable optional credential leaves lexical retrieval available.
    embedders = ()
    if embedding and (embedding.api_key_env is None or os.environ.get(embedding.api_key_env)):
        embedders = (OpenAIEmbedder(embedding.base_url, embedding.model, _key(embedding.api_key_env)),)
    reranker = None
    if rerank and (rerank.api_key_env is None or os.environ.get(rerank.api_key_env)):
        reranker = HTTPReranker(rerank.base_url, rerank.model, _key(rerank.api_key_env))
    recall_cfg = profile.recall
    return MemoryStore(
        profile.layout,
        min_score=min_score,
        min_cosine=min_cosine,
        rerank_top_n=recall_cfg.rerank_top_n,
        embedders=embedders,
        reranker=reranker,
        tz=profile.tz,
    )
