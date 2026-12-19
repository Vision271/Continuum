"""Disposable SQLite FTS5 index; Markdown remains the source of truth."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
import sqlite3

from pa.core.paths import contained

from .markdown import Block, MemoryEntry, paragraphs, parse_document, validate_namespace


WORD = re.compile(r"[^\W_]+")
HAN = re.compile(r"([\u3400-\u9fff\U00020000-\U000323af]+)")
HAN_SPLIT = re.compile(r"[的得着过了吗呢吧啊呀哦哇嘛把被让给就都也很太这那哪我你他她它们]+")
MONTH = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])\.md")
_ZH_STOPWORDS = frozenset({
    "出来", "问题", "本来", "可以", "应该", "其实", "已经", "觉得", "知道", "什么", "怎么",
    "这里", "那里", "时候", "东西", "事情", "可能", "因为", "所以", "如果", "虽然", "但是",
    "不过", "而且", "或者", "还是", "然后", "现在", "这样", "那样", "一些", "一点", "非常",
    "比较", "很多", "许多", "没有", "不是", "就是", "只是", "只要", "只有", "即使", "既然",
    "关于", "对于", "通过", "为了", "按照", "根据", "之间", "之后", "之前", "以上", "以下",
    "方面", "情况", "方式", "过程", "结果",
})


def tokens(text: str) -> list[str]:
    result = []
    # Split Han runs away from adjacent Latin words (e.g. 支持SQLite索引), then split on high-frequency particles.
    for i, part in enumerate(HAN.split(text.casefold())):
        if i % 2:
            for seg in HAN_SPLIT.split(part):
                if not seg:
                    continue
                if len(seg) == 1:
                    result.append(seg)
                else:
                    result.extend(bg for j in range(len(seg) - 1) if (bg := seg[j:j + 2]) not in _ZH_STOPWORDS)
        else:
            result.extend(WORD.findall(part))
    return result


@dataclass
class Source:
    namespace: str
    path: Path
    relative: str
    raw: str
    digest: str
    blocks: list[Block] | None = None

    def parse(self) -> list[Block]:
        if self.blocks is None:
            self.blocks = parse_document(self.raw, self.namespace, self.relative)
        return self.blocks


def sources(root: Path, namespace: str | None = None) -> dict[str, Source]:
    if namespace is None:
        directories = []
        for path in sorted(root.iterdir()):
            try:
                validate_namespace(path.name)
            except ValueError:
                continue
            if path.is_dir():
                directories.append(path)
    else:
        validate_namespace(namespace)
        directories = [root / namespace]
    result = {}
    for directory in directories:
        contained(root, directory)
        events = contained(root, directory / "events")
        people_dir = contained(root, directory / "people")
        self_dir = contained(root, directory / "self")
        knowledge_dir = contained(root, directory / "knowledge")
        paths = [directory / "user.md"]
        if people_dir.is_dir():
            paths.extend(path for path in sorted(people_dir.iterdir()) if path.suffix.lower() == ".md" and path.is_file())
        if self_dir.is_dir():
            paths.extend(path for path in sorted(self_dir.iterdir()) if path.suffix.lower() == ".md" and path.is_file())
        if knowledge_dir.is_dir():
            paths.extend(path for path in sorted(knowledge_dir.iterdir()) if path.suffix.lower() == ".md" and path.is_file())
        if events.is_dir():
            paths.extend(path for path in sorted(events.iterdir()) if MONTH.fullmatch(path.name))
        for path in paths:
            contained(root, path)
            if not path.exists():
                continue
            raw = path.read_bytes()
            relative = path.relative_to(root).as_posix()
            result[relative] = Source(directory.name, path, relative, raw.decode("utf-8"), sha256(raw).hexdigest())
    return result


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=0.6)
    try:
        db.execute("PRAGMA secure_delete = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 3:
            return db
        if version in (1, 2):
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone()[0] in (1, 2):
                    db.execute("DROP TABLE IF EXISTS lexical")
                    db.execute("DELETE FROM chunks")
                    db.execute("DELETE FROM entries")
                    db.execute("DELETE FROM files")
                    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS lexical USING fts5(entity_terms, body_terms, "
                               "tokenize='unicode61 remove_diacritics 0')")
                    db.execute("PRAGMA user_version=3")
            return db
        if version != 0:
            raise ValueError(f"unsupported PA index version: {version}")
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] == 3:
                return db
            db.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, namespace TEXT NOT NULL, digest TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS entries (id TEXT PRIMARY KEY, path TEXT NOT NULL, "
                       "namespace TEXT NOT NULL, occurred TEXT NOT NULL, status TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS entries_path ON entries(path)")
            db.execute("CREATE INDEX IF NOT EXISTS entries_scope ON entries(namespace, occurred)")
            db.execute("CREATE TABLE IF NOT EXISTS chunks (rowid INTEGER PRIMARY KEY, id TEXT NOT NULL, "
                       "chunk_key BLOB NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS chunks_entry ON chunks(id)")
            db.execute("CREATE INDEX IF NOT EXISTS chunks_key ON chunks(chunk_key)")
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS lexical USING fts5(entity_terms, body_terms, "
                       "tokenize='unicode61 remove_diacritics 0')")
            db.execute("CREATE TABLE IF NOT EXISTS vectors (chunk_key BLOB NOT NULL, space TEXT NOT NULL, "
                       "value BLOB NOT NULL, PRIMARY KEY(chunk_key, space)) WITHOUT ROWID")
            db.execute("PRAGMA user_version=3")
    except BaseException:
        db.close()
        raise
    return db


def chunk_fields(entry: MemoryEntry):
    metadata = "\n".join((entry.title, *entry.entities))
    for part in paragraphs(entry.content):
        text = f"{metadata}\n\n{part}"
        key = sha256(f"{entry.namespace}\0{text}".encode("utf-8")).digest()
        yield key, metadata, part


def chunk_parts(entry: MemoryEntry):
    for key, metadata, part in chunk_fields(entry):
        yield key, f"{metadata}\n\n{part}"


def sync(db: sqlite3.Connection, current: dict[str, Source], namespace: str | None, force: bool = False) -> None:
    sql, params = "SELECT path, digest FROM files", ()
    if namespace is not None:
        sql, params = sql + " WHERE namespace = ?", (namespace,)
    previous = dict(db.execute(sql, params))
    changed = [source for path, source in current.items() if force or previous.get(path) != source.digest]
    removed = (previous.keys() - current.keys()) | {source.relative for source in changed}
    affected_keys = set()
    for path in sorted(removed):
        affected_keys.update(key for (key,) in db.execute(
            "SELECT chunks.chunk_key FROM chunks JOIN entries ON entries.id = chunks.id WHERE entries.path = ?", (path,)))
        db.execute("DELETE FROM lexical WHERE rowid IN (SELECT chunks.rowid FROM chunks JOIN entries "
                   "ON entries.id = chunks.id WHERE entries.path = ?)", (path,))
        db.execute("DELETE FROM chunks WHERE id IN (SELECT id FROM entries WHERE path = ?)", (path,))
        db.execute("DELETE FROM entries WHERE path = ?", (path,))
        db.execute("DELETE FROM files WHERE path = ?", (path,))
    for source in changed:
        for block in source.parse():
            entry = block.entry
            try:
                db.execute("INSERT INTO entries VALUES (?, ?, ?, ?, ?)", (entry.id, source.relative,
                           source.namespace, entry.occurred_at, entry.status))
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"duplicate memory ID: {entry.id}") from exc
            for key, metadata, part in chunk_fields(entry):
                rowid = db.execute("INSERT INTO chunks (id, chunk_key) VALUES (?, ?)", (entry.id, key)).lastrowid
                db.execute("INSERT INTO lexical (rowid, entity_terms, body_terms) VALUES (?, ?, ?)",
                           (rowid, " ".join(tokens(metadata)), " ".join(tokens(part))))
        db.execute("INSERT INTO files VALUES (?, ?, ?)", (source.relative, source.namespace, source.digest))
    db.executemany("DELETE FROM vectors WHERE chunk_key = ? AND "
                   "NOT EXISTS (SELECT 1 FROM chunks WHERE chunk_key = ?)", ((key, key) for key in affected_keys))


def eligibility(namespace: str, include_superseded: bool, start: str | None, end: str | None, *, side: str = "all"):
    if side not in ("all", "person", "self", "knowledge"):
        raise ValueError("side must be 'all', 'person', 'self', or 'knowledge'")
    clauses = ["entries.namespace = ?"]
    params: list = [namespace]
    if not include_superseded:
        clauses.append("entries.status = 'active'")
    if side == "self":
        prefix = f"{namespace}/self/"
        clauses.append("substr(entries.path, 1, ?) = ?")
        params.extend((len(prefix), prefix))
    elif side == "knowledge":
        prefix = f"{namespace}/knowledge/"
        clauses.append("substr(entries.path, 1, ?) = ?")
        params.extend((len(prefix), prefix))
    elif side == "person":
        people_prefix = f"{namespace}/people/"
        events_prefix = f"{namespace}/events/"
        clauses.append("(substr(entries.path, 1, ?) = ? OR entries.path = ? OR substr(entries.path, 1, ?) = ?)")
        params.extend((len(people_prefix), people_prefix, f"{namespace}/user.md", len(events_prefix), events_prefix))
    if start is not None:
        clauses.append("entries.occurred >= ?")
        params.append(start)
    if end is not None:
        clauses.append("entries.occurred <= ?")
        params.append(end)
    return " AND ".join(clauses), params


def candidates(db: sqlite3.Connection, query: list[str], scope):
    if not query:
        return []
    where, args = scope
    terms = " OR ".join(f'"{word}"' for word in query)
    return db.execute("SELECT entries.id, entries.path, bm25(lexical, 3.0, 1.0) "
                      "FROM lexical JOIN chunks ON lexical.rowid = chunks.rowid "
                      "JOIN entries ON chunks.id = entries.id "
                      f"WHERE lexical MATCH ? AND {where} ORDER BY bm25(lexical, 3.0, 1.0), entries.id", (terms, *args))


def entry_count(db: sqlite3.Connection, scope) -> int:
    where, args = scope
    row = db.execute(f"SELECT COUNT(*) FROM entries WHERE {where}", args).fetchone()
    return row[0] if row else 0


def term_doc_freqs(db: sqlite3.Connection, query: list[str], scope) -> dict[str, int]:
    if not query:
        return {}
    where, args = scope
    sql = ("SELECT COUNT(DISTINCT chunks.id) FROM lexical JOIN chunks ON lexical.rowid = chunks.rowid "
           f"JOIN entries ON chunks.id = entries.id WHERE lexical MATCH ? AND {where}")
    return {word: db.execute(sql, (f'"{word}"', *args)).fetchone()[0] for word in query}


def vector_rows(db: sqlite3.Connection, space: str, scope, *, missing_only: bool = False):
    where, args = scope
    if missing_only:
        where += " AND vectors.chunk_key IS NULL"
    return db.execute("SELECT entries.id, entries.path, chunks.chunk_key, vectors.value FROM entries "
                      "JOIN chunks ON chunks.id = entries.id LEFT JOIN vectors "
                      "ON chunks.chunk_key = vectors.chunk_key AND vectors.space = ? "
                      f"WHERE {where} ORDER BY entries.id, chunks.rowid", (space, *args))


def cache_vectors(db: sqlite3.Connection, space: str, values: dict[bytes, bytes]) -> int:
    return db.executemany("INSERT OR REPLACE INTO vectors (chunk_key, space, value) "
                   "SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM chunks WHERE chunk_key = ?)",
                          ((key, space, value, key) for key, value in values.items())).rowcount
