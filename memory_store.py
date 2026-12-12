"""
Hierarchical Topic-Wise Multi-Agent Memory Engine.

Backed by SQLite (WAL mode + FTS5) with pluggable embeddings:
  - provider="ollama" : Ollama /api/embed (default, e.g. qwen3-embedding:0.6b)
  - provider="openai" : Any OpenAI-compatible /v1/embeddings endpoint (Ollama /v1, LM Studio, vLLM, OpenAI)
  - provider="none"   : Pure FTS5 keyword search (no embedding model required)

Zero external Python dependencies — uses only the Python 3 standard library.
"""

from __future__ import annotations

import array
import json
import math
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gdrive_sync import (
    DEFAULT_GDRIVE_CREDENTIALS_PATH,
    DEFAULT_GDRIVE_DEBOUNCE_SECONDS,
    DEFAULT_GDRIVE_FILE_NAME,
    DEFAULT_GDRIVE_FOLDER_NAME,
    DEFAULT_GDRIVE_TIMEOUT,
    DEFAULT_GDRIVE_TOKEN_PATH,
    GDriveSyncConfig,
    GoogleDriveSyncManager,
)

DEFAULT_CONFIG_PATH = os.path.expanduser("~/.config/arbormem/config.json")
DEFAULT_DB_PATH = os.path.expanduser("~/.local/share/arbormem/memory.db")
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434/api/embed"
DEFAULT_OPENAI_URL = "http://127.0.0.1:11434/v1/embeddings"
DEFAULT_EMBED_MODEL = "qwen3-embedding:0.6b"
DEFAULT_EMBED_TIMEOUT = 45.0

VALID_PROVIDERS = {"ollama", "openai", "none"}

VALID_KINDS = {
    "decision",
    "fact",
    "architecture",
    "bug",
    "todo",
    "preference",
    "note",
}

VALID_RELATIONS = {
    "relates_to",
    "depends_on",
    "contradicts",
    "implements",
    "caused_by",
}


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


@dataclass
class MemoryConfig:
    """Resolved runtime configuration (CLI/args > env vars > config.json > defaults)."""

    db_path: str = DEFAULT_DB_PATH
    embed_provider: str = "ollama"
    embed_url: str = DEFAULT_OLLAMA_URL
    embed_model: str = DEFAULT_EMBED_MODEL
    embed_api_key: str = ""
    embed_timeout: float = DEFAULT_EMBED_TIMEOUT
    default_agent_id: str = "agent"
    gdrive_sync_enabled: bool = False
    gdrive_credentials_path: str = DEFAULT_GDRIVE_CREDENTIALS_PATH
    gdrive_token_path: str = DEFAULT_GDRIVE_TOKEN_PATH
    gdrive_folder_name: str = DEFAULT_GDRIVE_FOLDER_NAME
    gdrive_file_name: str = DEFAULT_GDRIVE_FILE_NAME
    gdrive_debounce_seconds: float = DEFAULT_GDRIVE_DEBOUNCE_SECONDS
    gdrive_sync_on_startup: bool = True
    gdrive_timeout: float = DEFAULT_GDRIVE_TIMEOUT

    @classmethod
    def load(
        cls,
        config_path: str | None = None,
        db_path: str | None = None,
        embed_provider: str | None = None,
        embed_url: str | None = None,
        embed_model: str | None = None,
        embed_api_key: str | None = None,
        embed_timeout: float | None = None,
        default_agent_id: str | None = None,
        gdrive_sync_enabled: bool | None = None,
        gdrive_credentials_path: str | None = None,
        gdrive_token_path: str | None = None,
        gdrive_folder_name: str | None = None,
        gdrive_file_name: str | None = None,
        gdrive_debounce_seconds: float | None = None,
        gdrive_sync_on_startup: bool | None = None,
        gdrive_timeout: float | None = None,
    ) -> "MemoryConfig":
        file_data: dict[str, Any] = {}
        cfg_file = config_path or os.environ.get("MEMORY_CONFIG_PATH") or DEFAULT_CONFIG_PATH
        cfg_p = Path(os.path.expanduser(cfg_file))
        if cfg_p.is_file():
            try:
                loaded = json.loads(cfg_p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    file_data = loaded
            except (OSError, json.JSONDecodeError) as exc:
                print(f"[topic-memory] config warning ({cfg_p}): {exc}", file=sys.stderr)

        provider = (
            embed_provider
            or os.environ.get("EMBED_PROVIDER")
            or file_data.get("embed_provider")
            or "ollama"
        ).strip().lower()
        if provider not in VALID_PROVIDERS:
            raise ValueError(
                f"Invalid embed_provider '{provider}'. Must be one of: {sorted(VALID_PROVIDERS)}"
            )

        default_url = DEFAULT_OPENAI_URL if provider == "openai" else DEFAULT_OLLAMA_URL
        resolved_url = (
            embed_url
            or os.environ.get("EMBED_URL")
            or os.environ.get("OLLAMA_EMBED_URL")
            or file_data.get("embed_url")
            or default_url
        )

        resolved_model = (
            embed_model
            or os.environ.get("EMBED_MODEL")
            or os.environ.get("OLLAMA_EMBED_MODEL")
            or file_data.get("embed_model")
            or DEFAULT_EMBED_MODEL
        )

        resolved_db = os.path.expanduser(
            db_path
            or os.environ.get("MEMORY_DB_PATH")
            or file_data.get("db_path")
            or DEFAULT_DB_PATH
        )

        resolved_api_key = (
            embed_api_key
            if embed_api_key is not None
            else os.environ.get("EMBED_API_KEY")
            or file_data.get("embed_api_key")
            or ""
        )

        raw_timeout = (
            embed_timeout
            if embed_timeout is not None
            else os.environ.get("EMBED_TIMEOUT")
            or file_data.get("embed_timeout")
            or DEFAULT_EMBED_TIMEOUT
        )
        resolved_timeout = float(raw_timeout)

        resolved_agent = (
            default_agent_id
            or os.environ.get("MEMORY_DEFAULT_AGENT")
            or file_data.get("default_agent_id")
            or "agent"
        )

        raw_gdrive_enabled = (
            gdrive_sync_enabled
            if gdrive_sync_enabled is not None
            else os.environ.get("GDRIVE_SYNC_ENABLED")
            if os.environ.get("GDRIVE_SYNC_ENABLED") is not None
            else file_data.get("gdrive_sync_enabled")
        )
        resolved_gdrive_enabled = _parse_bool(raw_gdrive_enabled, default=False)

        resolved_gdrive_creds = os.path.expanduser(
            gdrive_credentials_path
            or os.environ.get("GDRIVE_CREDENTIALS_PATH")
            or file_data.get("gdrive_credentials_path")
            or DEFAULT_GDRIVE_CREDENTIALS_PATH
        )

        resolved_gdrive_token = os.path.expanduser(
            gdrive_token_path
            or os.environ.get("GDRIVE_TOKEN_PATH")
            or file_data.get("gdrive_token_path")
            or DEFAULT_GDRIVE_TOKEN_PATH
        )

        resolved_gdrive_folder = (
            gdrive_folder_name
            or os.environ.get("GDRIVE_FOLDER_NAME")
            or file_data.get("gdrive_folder_name")
            or DEFAULT_GDRIVE_FOLDER_NAME
        )

        resolved_gdrive_file = (
            gdrive_file_name
            or os.environ.get("GDRIVE_FILE_NAME")
            or file_data.get("gdrive_file_name")
            or DEFAULT_GDRIVE_FILE_NAME
        )

        raw_gdrive_debounce = (
            gdrive_debounce_seconds
            if gdrive_debounce_seconds is not None
            else os.environ.get("GDRIVE_DEBOUNCE_SECONDS")
            or file_data.get("gdrive_debounce_seconds")
            or DEFAULT_GDRIVE_DEBOUNCE_SECONDS
        )
        resolved_gdrive_debounce = float(raw_gdrive_debounce)

        raw_gdrive_startup = (
            gdrive_sync_on_startup
            if gdrive_sync_on_startup is not None
            else os.environ.get("GDRIVE_SYNC_ON_STARTUP")
            if os.environ.get("GDRIVE_SYNC_ON_STARTUP") is not None
            else file_data.get("gdrive_sync_on_startup")
        )
        resolved_gdrive_startup = _parse_bool(raw_gdrive_startup, default=True)

        raw_gdrive_timeout = (
            gdrive_timeout
            if gdrive_timeout is not None
            else os.environ.get("GDRIVE_TIMEOUT")
            or file_data.get("gdrive_timeout")
            or DEFAULT_GDRIVE_TIMEOUT
        )
        resolved_gdrive_timeout = float(raw_gdrive_timeout)

        return cls(
            db_path=resolved_db,
            embed_provider=provider,
            embed_url=resolved_url,
            embed_model=resolved_model,
            embed_api_key=resolved_api_key,
            embed_timeout=resolved_timeout,
            default_agent_id=resolved_agent,
            gdrive_sync_enabled=resolved_gdrive_enabled,
            gdrive_credentials_path=resolved_gdrive_creds,
            gdrive_token_path=resolved_gdrive_token,
            gdrive_folder_name=resolved_gdrive_folder,
            gdrive_file_name=resolved_gdrive_file,
            gdrive_debounce_seconds=resolved_gdrive_debounce,
            gdrive_sync_on_startup=resolved_gdrive_startup,
            gdrive_timeout=resolved_gdrive_timeout,
        )


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_path(raw_path: str) -> str:
    """Normalize a topic path into canonical lowercase kebab-case starting with '/'."""
    if not raw_path or not raw_path.strip():
        return "/"
    parts = [p.strip() for p in raw_path.strip().split("/") if p.strip()]
    cleaned: list[str] = []
    for part in parts:
        slug = part.lower()
        slug = re.sub(r"[\s_]+", "-", slug)
        slug = re.sub(r"[^a-z0-9.-]", "", slug)
        slug = re.sub(r"-{2,}", "-", slug).strip("-")
        if slug:
            cleaned.append(slug)
    return "/" + "/".join(cleaned) if cleaned else "/"


def parent_of(path: str) -> str | None:
    if path == "/":
        return None
    idx = path.rfind("/")
    return "/" if idx == 0 else path[:idx]


def depth_of(path: str) -> int:
    if path == "/":
        return 0
    return path.count("/")


def name_of(path: str) -> str:
    if path == "/":
        return "root"
    return path.rsplit("/", 1)[-1]


def _pack_normalized_vector(vec: list[float]) -> bytes | None:
    if not vec:
        return None
    norm = math.sqrt(math.fsum(x * x for x in vec))
    if norm == 0.0:
        return None
    inv = 1.0 / norm
    arr = array.array("f", (x * inv for x in vec))
    return arr.tobytes()


def _dot_product(blob_a: bytes, vec_b: array.array) -> float:
    arr_a = array.array("f")
    arr_a.frombytes(blob_a)
    if len(arr_a) != len(vec_b):
        return 0.0
    return math.fsum(a * b for a, b in zip(arr_a, vec_b))


class EmbeddingClient:
    """Zero-dependency HTTP client supporting Ollama, OpenAI-compatible, or disabled embeddings."""

    def __init__(
        self,
        provider: str = "ollama",
        url: str = DEFAULT_OLLAMA_URL,
        model: str = DEFAULT_EMBED_MODEL,
        api_key: str = "",
        timeout: float = DEFAULT_EMBED_TIMEOUT,
    ) -> None:
        self.provider = provider
        self.url = url
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        is_local = any(h in url for h in ("127.0.0.1", "localhost", "::1"))
        self._opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if is_local
            else urllib.request.build_opener()
        )

    def embed(self, text: str) -> bytes | None:
        """Return L2-normalized float32 bytes, or None if disabled or unreachable."""
        if self.provider == "none":
            return None

        payload = json.dumps({"model": self.model, "input": text}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.provider == "openai":
            token = self.api_key or "ollama"
            headers["Authorization"] = f"Bearer {token}"

        req = urllib.request.Request(
            self.url,
            data=payload,
            headers=headers,
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            if self.provider == "ollama":
                embeddings = data.get("embeddings")
                if embeddings and isinstance(embeddings, list) and embeddings[0]:
                    return _pack_normalized_vector(embeddings[0])
            elif self.provider == "openai":
                items = data.get("data")
                if items and isinstance(items, list) and items[0].get("embedding"):
                    return _pack_normalized_vector(items[0]["embedding"])
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            print(f"[topic-memory] embedding warning: {exc}", file=sys.stderr)
        return None


class TopicMemoryStore:
    """SQLite WAL + FTS5 + Embedding hierarchical memory store."""

    def __init__(
        self,
        config: MemoryConfig | None = None,
        db_path: str | None = None,
        ollama_url: str | None = None,
        embed_model: str | None = None,
        embed_provider: str | None = None,
        sync_manager: GoogleDriveSyncManager | None = None,
    ) -> None:
        self.config = config or MemoryConfig.load(
            db_path=db_path,
            embed_provider=embed_provider,
            embed_url=ollama_url,
            embed_model=embed_model,
        )
        self.db_path = self.config.db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.embedder = EmbeddingClient(
            provider=self.config.embed_provider,
            url=self.config.embed_url,
            model=self.config.embed_model,
            api_key=self.config.embed_api_key,
            timeout=self.config.embed_timeout,
        )
        self.sync_manager = sync_manager or GoogleDriveSyncManager(
            db_path=self.db_path,
            config=GDriveSyncConfig(
                enabled=self.config.gdrive_sync_enabled,
                credentials_path=self.config.gdrive_credentials_path,
                token_path=self.config.gdrive_token_path,
                folder_name=self.config.gdrive_folder_name,
                file_name=self.config.gdrive_file_name,
                debounce_seconds=self.config.gdrive_debounce_seconds,
                sync_on_startup=self.config.gdrive_sync_on_startup,
                timeout=self.config.gdrive_timeout,
            ),
        )
        self.sync_manager.sync_on_startup()
        self._init_db()

    def _notify_write(self) -> None:
        if self.sync_manager is not None:
            self.sync_manager.schedule_push()

    def close(self) -> None:
        if self.sync_manager is not None:
            self.sync_manager.close()

    def sync_gdrive(self, action: str = "status", force: bool = False) -> dict[str, Any]:
        act = action.strip().lower()
        if act == "status":
            return self.sync_manager.status()
        if not self.sync_manager.config.enabled and act in {"push", "pull", "sync"}:
            # Allow explicit manual sync even if background auto-sync is disabled,
            # as long as credentials/token are authenticated.
            pass
        if act == "push":
            return self.sync_manager.push(force=force)
        if act == "pull":
            res = self.sync_manager.pull(force=force)
            if res.get("status") == "pulled":
                self._init_db()
            return res
        if act == "sync":
            res = self.sync_manager.sync(force=force)
            if res.get("status") == "pulled":
                self._init_db()
            return res
        raise ValueError(f"Invalid sync action '{action}'. Must be one of: ['pull', 'push', 'status', 'sync']")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS topics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    parent_path TEXT,
                    name TEXT NOT NULL,
                    depth INTEGER NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_topics_parent ON topics(parent_path);
                CREATE INDEX IF NOT EXISTS idx_topics_depth ON topics(depth);

                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic_path TEXT NOT NULL REFERENCES topics(path)
                        ON UPDATE CASCADE ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '[]',
                    agent_id TEXT NOT NULL DEFAULT 'agent',
                    confidence REAL NOT NULL DEFAULT 1.0,
                    superseded_by INTEGER REFERENCES memories(id) ON DELETE SET NULL,
                    embedding BLOB,
                    embedding_model TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_memories_topic ON memories(topic_path);
                CREATE INDEX IF NOT EXISTS idx_memories_kind ON memories(kind);
                CREATE INDEX IF NOT EXISTS idx_memories_superseded ON memories(superseded_by);

                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    title,
                    content,
                    tags,
                    topic_path,
                    content='memories',
                    content_rowid='id',
                    tokenize='porter unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                    INSERT INTO memories_fts(rowid, title, content, tags, topic_path)
                    VALUES (new.id, new.title, new.content, new.tags, new.topic_path);
                END;

                CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                    INSERT INTO memories_fts(memories_fts, rowid, title, content, tags, topic_path)
                    VALUES ('delete', old.id, old.title, old.content, old.tags, old.topic_path);
                END;

                CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF title, content, tags, topic_path ON memories BEGIN
                    INSERT INTO memories_fts(memories_fts, rowid, title, content, tags, topic_path)
                    VALUES ('delete', old.id, old.title, old.content, old.tags, old.topic_path);
                    INSERT INTO memories_fts(rowid, title, content, tags, topic_path)
                    VALUES (new.id, new.title, new.content, new.tags, new.topic_path);
                END;

                CREATE TABLE IF NOT EXISTS links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    from_id INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                    to_id INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                    relation TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(from_id, to_id, relation)
                );

                CREATE INDEX IF NOT EXISTS idx_links_from ON links(from_id);
                CREATE INDEX IF NOT EXISTS idx_links_to ON links(to_id);
                """
            )
            now = utc_now()
            conn.execute(
                """
                INSERT OR IGNORE INTO topics (path, parent_path, name, depth, summary, created_at, updated_at)
                VALUES ('/', NULL, 'root', 0, 'Root of all agent topic memories.', ?, ?)
                """,
                (now, now),
            )

    def _ensure_topic_chain(self, conn: sqlite3.Connection, raw_path: str) -> str:
        path = normalize_path(raw_path)
        now = utc_now()
        chain = ["/"]
        if path != "/":
            parts = path.strip("/").split("/")
            acc = ""
            for p in parts:
                acc += "/" + p
                chain.append(acc)
        for p in chain:
            conn.execute(
                """
                INSERT OR IGNORE INTO topics (path, parent_path, name, depth, summary, created_at, updated_at)
                VALUES (?, ?, ?, ?, '', ?, ?)
                """,
                (p, parent_of(p), name_of(p), depth_of(p), now, now),
            )
        return path

    def store_memory(
        self,
        topic_path: str,
        kind: str,
        title: str,
        content: str,
        agent_id: str | None = None,
        tags: list[str] | None = None,
        confidence: float = 1.0,
        supersedes_id: int | None = None,
    ) -> dict[str, Any]:
        kind_clean = kind.strip().lower()
        if kind_clean not in VALID_KINDS:
            raise ValueError(f"Invalid kind '{kind}'. Must be one of: {sorted(VALID_KINDS)}")

        title_clean = title.strip()
        content_clean = content.strip()
        if not title_clean or not content_clean:
            raise ValueError("Both 'title' and 'content' must be non-empty.")

        resolved_agent = (agent_id or self.config.default_agent_id).strip() or "agent"
        norm_tags = sorted({t.strip().lower() for t in (tags or []) if t and t.strip()})
        tags_json = json.dumps(norm_tags)
        norm_path = normalize_path(topic_path)

        embed_text = (
            f"Topic: {norm_path}\nKind: {kind_clean}\nTitle: {title_clean}\n"
            f"Tags: {', '.join(norm_tags)}\n{content_clean}"
        )
        embedding_blob = self.embedder.embed(embed_text)
        embed_model = self.embedder.model if embedding_blob is not None else None
        now = utc_now()

        with self._connect() as conn:
            self._ensure_topic_chain(conn, norm_path)
            cur = conn.execute(
                """
                INSERT INTO memories
                    (topic_path, kind, title, content, tags, agent_id, confidence,
                     superseded_by, embedding, embedding_model, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    norm_path,
                    kind_clean,
                    title_clean,
                    content_clean,
                    tags_json,
                    resolved_agent,
                    float(confidence),
                    embedding_blob,
                    embed_model,
                    now,
                    now,
                ),
            )
            new_id = int(cur.lastrowid)

            superseded_ok = False
            if supersedes_id is not None:
                res = conn.execute(
                    "UPDATE memories SET superseded_by = ?, updated_at = ? WHERE id = ?",
                    (new_id, now, int(supersedes_id)),
                )
                superseded_ok = res.rowcount > 0

            conn.execute(
                "UPDATE topics SET updated_at = ? WHERE path = ?",
                (now, norm_path),
            )

        self._notify_write()

        return {
            "id": new_id,
            "topic_path": norm_path,
            "kind": kind_clean,
            "title": title_clean,
            "tags": norm_tags,
            "agent_id": resolved_agent,
            "embedded": embedding_blob is not None,
            "superseded_id": supersedes_id if superseded_ok else None,
            "created_at": now,
        }

    def summarize_topic(self, topic_path: str, summary: str) -> dict[str, Any]:
        norm_path = normalize_path(topic_path)
        now = utc_now()
        with self._connect() as conn:
            self._ensure_topic_chain(conn, norm_path)
            conn.execute(
                "UPDATE topics SET summary = ?, updated_at = ? WHERE path = ?",
                (summary.strip(), now, norm_path),
            )
        self._notify_write()
        return {"topic_path": norm_path, "summary": summary.strip(), "updated_at": now}

    def list_tree(self, path: str = "/", max_depth: int = 3) -> dict[str, Any]:
        root_path = normalize_path(path)
        base_depth = depth_of(root_path)
        max_abs_depth = base_depth + max(0, int(max_depth))

        with self._connect() as conn:
            if root_path == "/":
                topic_rows = conn.execute(
                    "SELECT path, parent_path, name, depth, summary, updated_at FROM topics WHERE depth <= ? ORDER BY path",
                    (max_abs_depth,),
                ).fetchall()
                all_counts = conn.execute(
                    "SELECT topic_path, COUNT(*) AS cnt FROM memories WHERE superseded_by IS NULL GROUP BY topic_path"
                ).fetchall()
            else:
                prefix = root_path + "/%"
                topic_rows = conn.execute(
                    """
                    SELECT path, parent_path, name, depth, summary, updated_at
                    FROM topics
                    WHERE (path = ? OR path LIKE ?) AND depth <= ?
                    ORDER BY path
                    """,
                    (root_path, prefix, max_abs_depth),
                ).fetchall()
                all_counts = conn.execute(
                    """
                    SELECT topic_path, COUNT(*) AS cnt
                    FROM memories
                    WHERE superseded_by IS NULL AND (topic_path = ? OR topic_path LIKE ?)
                    GROUP BY topic_path
                    """,
                    (root_path, prefix),
                ).fetchall()

        if not topic_rows:
            return {"error": f"Topic '{root_path}' not found.", "path": root_path}

        direct_counts: dict[str, int] = {r["topic_path"]: int(r["cnt"]) for r in all_counts}

        def subtree_count(p: str) -> int:
            if p == "/":
                return sum(direct_counts.values())
            pref = p + "/"
            return sum(c for tp, c in direct_counts.items() if tp == p or tp.startswith(pref))

        nodes: dict[str, dict[str, Any]] = {}
        for r in topic_rows:
            p = r["path"]
            nodes[p] = {
                "path": p,
                "name": r["name"],
                "summary": r["summary"],
                "direct_memories": direct_counts.get(p, 0),
                "total_memories": subtree_count(p),
                "updated_at": r["updated_at"],
                "children": [],
            }

        for r in topic_rows:
            p = r["path"]
            parent = r["parent_path"]
            if p != root_path and parent in nodes:
                nodes[parent]["children"].append(nodes[p])

        return nodes[root_path]

    def get_topic(
        self,
        topic_path: str,
        include_subtopics: bool = False,
        include_superseded: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        norm_path = normalize_path(topic_path)
        with self._connect() as conn:
            topic = conn.execute(
                "SELECT path, name, summary, created_at, updated_at FROM topics WHERE path = ?",
                (norm_path,),
            ).fetchone()
            if not topic:
                return {"error": f"Topic '{norm_path}' not found.", "topic_path": norm_path}

            where_clauses = []
            params: list[Any] = []
            if include_subtopics:
                if norm_path != "/":
                    where_clauses.append("(topic_path = ? OR topic_path LIKE ?)")
                    params.extend([norm_path, norm_path + "/%"])
            else:
                where_clauses.append("topic_path = ?")
                params.append(norm_path)

            if not include_superseded:
                where_clauses.append("superseded_by IS NULL")

            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
            params.append(int(limit))

            rows = conn.execute(
                f"""
                SELECT id, topic_path, kind, title, content, tags, agent_id,
                       confidence, superseded_by, created_at, updated_at
                FROM memories
                {where_sql}
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()

            mem_ids = [r["id"] for r in rows]
            links_by_id: dict[int, list[dict[str, Any]]] = {mid: [] for mid in mem_ids}
            if mem_ids:
                placeholders = ",".join("?" for _ in mem_ids)
                link_rows = conn.execute(
                    f"""
                    SELECT from_id, to_id, relation FROM links
                    WHERE from_id IN ({placeholders}) OR to_id IN ({placeholders})
                    """,
                    mem_ids + mem_ids,
                ).fetchall()
                for lr in link_rows:
                    if lr["from_id"] in links_by_id:
                        links_by_id[lr["from_id"]].append(
                            {"direction": "out", "target_id": lr["to_id"], "relation": lr["relation"]}
                        )
                    if lr["to_id"] in links_by_id:
                        links_by_id[lr["to_id"]].append(
                            {"direction": "in", "source_id": lr["from_id"], "relation": lr["relation"]}
                        )

            children = conn.execute(
                "SELECT path, summary FROM topics WHERE parent_path = ? ORDER BY path",
                (norm_path,),
            ).fetchall()

        return {
            "topic": {
                "path": topic["path"],
                "name": topic["name"],
                "summary": topic["summary"],
                "updated_at": topic["updated_at"],
                "subtopics": [{"path": c["path"], "summary": c["summary"]} for c in children],
            },
            "memories": [
                {
                    "id": r["id"],
                    "topic_path": r["topic_path"],
                    "kind": r["kind"],
                    "title": r["title"],
                    "content": r["content"],
                    "tags": json.loads(r["tags"]),
                    "agent_id": r["agent_id"],
                    "confidence": r["confidence"],
                    "superseded_by": r["superseded_by"],
                    "links": links_by_id.get(r["id"], []),
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ],
        }

    def search_memory(
        self,
        query: str,
        scope: str = "/",
        kind: str | None = None,
        top_k: int = 8,
        include_superseded: bool = False,
    ) -> dict[str, Any]:
        query_clean = query.strip()
        if not query_clean:
            raise ValueError("Query must be non-empty.")

        norm_scope = normalize_path(scope)
        top_k = max(1, min(50, int(top_k)))

        query_blob = self.embedder.embed(query_clean)
        query_vec: array.array | None = None
        if query_blob is not None:
            query_vec = array.array("f")
            query_vec.frombytes(query_blob)

        with self._connect() as conn:
            where_clauses: list[str] = []
            params: list[Any] = []
            if norm_scope != "/":
                where_clauses.append("(m.topic_path = ? OR m.topic_path LIKE ?)")
                params.extend([norm_scope, norm_scope + "/%"])
            if kind:
                where_clauses.append("m.kind = ?")
                params.append(kind.strip().lower())
            if not include_superseded:
                where_clauses.append("m.superseded_by IS NULL")

            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

            fts_ranks: dict[int, int] = {}
            tokens = re.findall(r"[A-Za-z0-9_]+", query_clean)
            if tokens:
                fts_query = " OR ".join(f'"{t}"' for t in tokens[:12])
                fts_where = " AND " + " AND ".join(where_clauses) if where_clauses else ""
                try:
                    fts_rows = conn.execute(
                        f"""
                        SELECT m.id, bm25(memories_fts) AS rank_score
                        FROM memories_fts
                        JOIN memories m ON m.id = memories_fts.rowid
                        WHERE memories_fts MATCH ?{fts_where}
                        ORDER BY rank_score ASC
                        LIMIT 50
                        """,
                        [fts_query] + params,
                    ).fetchall()
                    for idx, r in enumerate(fts_rows, start=1):
                        fts_ranks[int(r["id"])] = idx
                except sqlite3.OperationalError:
                    pass

            cand_rows = conn.execute(
                f"""
                SELECT m.id, m.topic_path, m.kind, m.title, m.content, m.tags,
                       m.agent_id, m.confidence, m.superseded_by, m.embedding,
                       m.created_at, m.updated_at
                FROM memories m
                {where_sql}
                """,
                params,
            ).fetchall()

        sem_scores: dict[int, float] = {}
        if query_vec is not None:
            for r in cand_rows:
                if r["embedding"]:
                    sem_scores[int(r["id"])] = _dot_product(r["embedding"], query_vec)

        sem_sorted = sorted(sem_scores.items(), key=lambda x: x[1], reverse=True)
        sem_ranks: dict[int, int] = {mid: idx for idx, (mid, _) in enumerate(sem_sorted, start=1)}

        rrf_k = 60.0
        scored: list[tuple[float, float | None, bool, sqlite3.Row]] = []
        for r in cand_rows:
            mid = int(r["id"])
            fts_r = fts_ranks.get(mid)
            sem_r = sem_ranks.get(mid)
            sim = sem_scores.get(mid)
            if fts_r is None and sim is None:
                continue
            score = 0.0
            if fts_r is not None:
                score += 1.0 / (rrf_k + fts_r)
            if sem_r is not None and sim is not None:
                score += (1.2 / (rrf_k + sem_r)) + max(0.0, sim) * 0.05
            scored.append((score, sim, fts_r is not None, r))

        scored.sort(key=lambda x: x[0], reverse=True)
        top_items = scored[:top_k]

        return {
            "query": query_clean,
            "scope": norm_scope,
            "used_embeddings": query_vec is not None,
            "total_candidates": len(cand_rows),
            "results": [
                {
                    "id": r["id"],
                    "topic_path": r["topic_path"],
                    "kind": r["kind"],
                    "title": r["title"],
                    "content": r["content"],
                    "tags": json.loads(r["tags"]),
                    "agent_id": r["agent_id"],
                    "confidence": r["confidence"],
                    "superseded_by": r["superseded_by"],
                    "semantic_similarity": round(sim, 4) if sim is not None else None,
                    "keyword_match": kw_match,
                    "score": round(score, 5),
                    "updated_at": r["updated_at"],
                }
                for score, sim, kw_match, r in top_items
            ],
        }

    def link_memories(self, from_id: int, to_id: int, relation: str = "relates_to") -> dict[str, Any]:
        rel = relation.strip().lower()
        if rel not in VALID_RELATIONS:
            raise ValueError(f"Invalid relation '{relation}'. Must be one of: {sorted(VALID_RELATIONS)}")
        if int(from_id) == int(to_id):
            raise ValueError("Cannot link a memory to itself.")
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO links (from_id, to_id, relation, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (int(from_id), int(to_id), rel, now),
            )
        self._notify_write()
        return {"from_id": int(from_id), "to_id": int(to_id), "relation": rel, "created_at": now}

    def move_topic(self, old_path: str, new_path: str) -> dict[str, Any]:
        src = normalize_path(old_path)
        dst = normalize_path(new_path)
        if src == "/" or dst == "/":
            raise ValueError("Cannot move the root topic '/'.")
        if src == dst or dst.startswith(src + "/"):
            raise ValueError("Destination cannot be the same as or inside the source topic.")

        now = utc_now()
        with self._connect() as conn:
            exists = conn.execute("SELECT 1 FROM topics WHERE path = ?", (src,)).fetchone()
            if not exists:
                raise ValueError(f"Source topic '{src}' does not exist.")

            parent_dst = parent_of(dst)
            if parent_dst:
                self._ensure_topic_chain(conn, parent_dst)

            rows = conn.execute(
                "SELECT path FROM topics WHERE path = ? OR path LIKE ? ORDER BY depth ASC",
                (src, src + "/%"),
            ).fetchall()

            moved = 0
            for r in rows:
                old_p = r["path"]
                suffix = old_p[len(src):]
                new_p = dst + suffix
                conn.execute(
                    """
                    UPDATE topics
                    SET path = ?, parent_path = ?, name = ?, depth = ?, updated_at = ?
                    WHERE path = ?
                    """,
                    (new_p, parent_of(new_p), name_of(new_p), depth_of(new_p), now, old_p),
                )
                moved += 1

        self._notify_write()
        return {"old_path": src, "new_path": dst, "topics_moved": moved}

    def delete_memory(self, memory_id: int) -> dict[str, Any]:
        with self._connect() as conn:
            res = conn.execute("DELETE FROM memories WHERE id = ?", (int(memory_id),))
            deleted = res.rowcount > 0
        if deleted:
            self._notify_write()
        return {"id": int(memory_id), "deleted": deleted}

    def reindex_embeddings(self) -> dict[str, Any]:
        if self.embedder.provider == "none":
            return {"provider": "none", "checked": 0, "updated": 0, "failed": 0}

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, topic_path, kind, title, content, tags
                FROM memories
                WHERE embedding IS NULL OR embedding_model != ?
                """,
                (self.embedder.model,),
            ).fetchall()

            updated = 0
            failed = 0
            for r in rows:
                tags_list = json.loads(r["tags"])
                text = (
                    f"Topic: {r['topic_path']}\nKind: {r['kind']}\nTitle: {r['title']}\n"
                    f"Tags: {', '.join(tags_list)}\n{r['content']}"
                )
                blob = self.embedder.embed(text)
                if blob is not None:
                    conn.execute(
                        "UPDATE memories SET embedding = ?, embedding_model = ? WHERE id = ?",
                        (blob, self.embedder.model, r["id"]),
                    )
                    updated += 1
                else:
                    failed += 1

        if updated > 0:
            self._notify_write()

        return {
            "provider": self.embedder.provider,
            "model": self.embedder.model,
            "checked": len(rows),
            "updated": updated,
            "failed": failed,
        }
