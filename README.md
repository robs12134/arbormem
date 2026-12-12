<p align="center">
  <img src="assets/banner.jpg" alt="ArborMem — Hierarchical Multi-Agent Memory for MCP" width="100%" />
</p>

<p align="center">
  <strong>Hierarchical, topic-wise shared memory for multi-agent workflows — powered by SQLite (WAL + FTS5) and pluggable local embeddings.</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/Dependencies-Zero-10b981?style=flat-square" alt="Zero Dependencies" />
  <img src="https://img.shields.io/badge/Storage-SQLite%20WAL%20%2B%20FTS5-003B57?style=flat-square&logo=sqlite&logoColor=white" alt="SQLite WAL + FTS5" />
  <img src="https://img.shields.io/badge/Protocol-MCP%20Stdio-6366f1?style=flat-square" alt="MCP Stdio" />
  <img src="https://img.shields.io/badge/License-MIT-f59e0b?style=flat-square" alt="MIT License" />
</p>

---

## Why ArborMem?

Most agent memory setups fall into two extremes: **flat JSON/Markdown files** that break under concurrent multi-agent writes and bloat context windows, or **heavy sidecar-LLM frameworks** that require Docker, graph databases, and extra LLM calls on every turn.

**ArborMem** hits the sweet spot for local multi-agent work:

| Capability | Flat JSON / MD | Sidecar-LLM Memory | **ArborMem** |
| :--- | :---: | :---: | :---: |
| Hierarchical topic tree (`/domain/project/subtopic`) | — | Partial | **Native** |
| Concurrent multi-agent writes (no file corruption) | — | Yes | **SQLite WAL** |
| Zero extra / parallel LLM calls | Yes | — | **Yes (Agent-driven)** |
| Rolling topic summaries for low-token browsing | — | Varies | **Built-in** |
| Hybrid semantic + keyword search (subtree-scoped) | — | Yes | **FTS5 + Embeddings (RRF)** |
| Versioned updates without losing history | — | Varies | **`supersedes_id`** |
| Cross-topic links (Tree + DAG) | — | Graph DB | **Built-in** |
| Zero external dependencies / no Docker | Yes | — | **Python stdlib only** |

---

## Architecture

<p align="center">
  <img src="assets/architecture.jpg" alt="ArborMem Architecture" width="100%" />
</p>

### How the Topic Tree Works

Every topic lives at a normalized lowercase kebab-case path with a rolling summary, so agents browse **top-down** before drilling into leaf memories:

```text
/
├── work
│   ├── payments-api           [summary: "Go + Postgres service; JWT auth + Stripe webhooks"]
│   │   ├── auth               [3 memories · links -> /work/mobile-app/login]
│   │   └── database           [4 memories · schema & migration decisions]
│   └── mobile-app
│       └── login              [2 memories · token refresh & biometric flow]
└── shared
    └── conventions            [5 memories · coding style, git workflow, testing rules]
```

---

## Quickstart

### 1. Clone & Install

```bash
git clone https://github.com/robs12134/arbormem.git
cd arbormem

# Default: local Ollama (qwen3-embedding:0.6b) + Antigravity MCP & Skill
python3 install.py
```

Or pick a different embedding backend:

```bash
# Any OpenAI-compatible /v1/embeddings endpoint (Ollama /v1, LM Studio, vLLM, OpenAI)
python3 install.py \
  --embed-provider openai \
  --embed-url http://127.0.0.1:11434/v1/embeddings \
  --embed-model qwen3-embedding:0.6b

# Pure SQLite FTS5 keyword search (no embedding model required)
python3 install.py --embed-provider none
```

### 2. Manual MCP Client Configuration

Works with any MCP-compatible client (Antigravity, Claude Desktop, Cursor, Windsurf, etc.):

```json
{
  "mcpServers": {
    "arbormem": {
      "command": "python3",
      "args": ["/path/to/arbormem/server.py"],
      "env": {
        "MEMORY_DB_PATH": "~/.local/share/arbormem/memory.db",
        "EMBED_PROVIDER": "ollama",
        "EMBED_URL": "http://127.0.0.1:11434/api/embed",
        "EMBED_MODEL": "qwen3-embedding:0.6b"
      }
    }
  }
}
```

---

## Configuration

Settings are resolved in priority order: **CLI flags > Environment variables > `config.json` > Defaults**.

Copy [`config.example.json`](config.example.json) to `~/.config/arbormem/config.json` (or pass `--config /path/to/config.json`):

| `config.json` key | Environment Variable | CLI Flag | Default |
| :--- | :--- | :--- | :--- |
| `db_path` | `MEMORY_DB_PATH` | `--db` | `~/.local/share/arbormem/memory.db` |
| `embed_provider` | `EMBED_PROVIDER` | `--embed-provider` | `ollama` (`ollama` \| `openai` \| `none`) |
| `embed_url` | `EMBED_URL` | `--embed-url` | `http://127.0.0.1:11434/api/embed` |
| `embed_model` | `EMBED_MODEL` | `--embed-model` | `qwen3-embedding:0.6b` |
| `embed_api_key` | `EMBED_API_KEY` | — | `""` |
| `embed_timeout` | `EMBED_TIMEOUT` | `--embed-timeout` | `45.0` |
| `default_agent_id` | `MEMORY_DEFAULT_AGENT` | — | `agent` |
| `gdrive_sync_enabled` | `GDRIVE_SYNC_ENABLED` | `--gdrive-sync` | `false` |
| `gdrive_credentials_path` | `GDRIVE_CREDENTIALS_PATH` | `--gdrive-credentials` | `~/.config/arbormem/gdrive_credentials.json` |
| `gdrive_token_path` | `GDRIVE_TOKEN_PATH` | `--gdrive-token` | `~/.config/arbormem/gdrive_token.json` |
| `gdrive_folder_name` | `GDRIVE_FOLDER_NAME` | `--gdrive-folder` | `ArborMem` |
| `gdrive_file_name` | `GDRIVE_FILE_NAME` | `--gdrive-file-name` | `memory.db` |
| `gdrive_debounce_seconds` | `GDRIVE_DEBOUNCE_SECONDS` | `--gdrive-debounce` | `5.0` |
| `gdrive_sync_on_startup` | `GDRIVE_SYNC_ON_STARTUP` | — | `true` |
| `gdrive_timeout` | `GDRIVE_TIMEOUT` | — | `30.0` |

> **Graceful Degradation:** If your local embedding server is temporarily offline, ArborMem still stores memories and serves FTS5 keyword search automatically. Run `memory_reindex` later to backfill embeddings. Likewise, if Google Drive is unreachable, ArborMem continues working locally and syncs once connectivity returns.

---

## Automatic Google Drive Sync

ArborMem includes built-in, **zero-dependency** two-way sync via the Google Drive API v3 (`drive.file` scope) using Python's standard library:

- **Safe WAL snapshots:** Uses `sqlite3.Connection.backup()` to produce consistent single-file snapshots before uploading and to restore downloaded snapshots safely (saving a `.pre-pull.bak` backup before overwriting).
- **Startup pull:** On startup, pulls a newer snapshot from Google Drive if another machine updated it.
- **Debounced auto-push:** Every write (`memory_store`, `memory_summarize_topic`, `memory_link`, `memory_move_topic`, `memory_delete`, `memory_reindex`) schedules a debounced background upload (default 5s) and flushes cleanly on server shutdown.

### Setup

1. In [Google Cloud Console](https://console.cloud.google.com/), enable the **Google Drive API** and create an **OAuth 2.0 Client ID** (Application type: **Desktop app**).
2. Download the client JSON and save it to `~/.config/arbormem/gdrive_credentials.json`.
3. Authenticate once (opens browser for OAuth 2.0 + PKCE):
   ```bash
   python3 gdrive_sync.py auth
   ```
4. Enable auto-sync via `install.py --gdrive-sync`, `GDRIVE_SYNC_ENABLED=true`, or `"gdrive_sync_enabled": true` in `~/.config/arbormem/config.json`:
   ```bash
   python3 install.py --gdrive-sync
   ```

You can also trigger manual operations from the CLI (`python3 gdrive_sync.py status|push|pull|sync`) or from any agent via the `memory_sync` MCP tool.

---

## MCP Tools

| Tool | Description |
| :--- | :--- |
| `memory_tree` | Browse the hierarchical topic tree with rolling summaries and direct/subtree counts |
| `memory_get_topic` | Read a topic's summary, subtopics, active memories, and cross-links |
| `memory_search` | Hybrid semantic + FTS5 search (RRF), optionally scoped to a subtree or `kind` |
| `memory_store` | Store an atomic memory (auto-creates ancestor topics; supports `supersedes_id`) |
| `memory_summarize_topic` | Create or update a topic node's rolling summary |
| `memory_link` | Connect memories across topics (`relates_to`, `depends_on`, `implements`, `caused_by`, `contradicts`) |
| `memory_move_topic` | Rename or relocate an entire topic subtree |
| `memory_delete` | Permanently delete a memory by ID |
| `memory_reindex` | Backfill or refresh embeddings after model changes or offline periods |
| `memory_sync` | Check Google Drive sync status or trigger an immediate `push`, `pull`, or two-way `sync` |

---

## Bundled Agent Skill

Because ArborMem runs **without a parallel LLM**, it ships with [`skills/arbormem/SKILL.md`](skills/arbormem/SKILL.md) — a concise protocol that teaches agents to:
1. Browse `memory_tree` and run scoped `memory_search` before starting work.
2. Write atomic, well-typed memories (`decision`, `architecture`, `fact`, `bug`, `preference`, `todo`, `note`).
3. Use `supersedes_id` instead of duplicating conflicting facts.
4. Keep rolling topic summaries fresh and avoid storing secrets or raw noise.

---

## Testing

```bash
python3 test_memory.py
python3 test_gdrive_sync.py
```

`test_memory.py` covers config loading, `none`/FTS5 mode, OpenAI-compatible `/v1/embeddings`, Ollama `/api/embed`, WAL multi-threaded concurrency, subtree moves, superseding, cross-links, and full MCP JSON-RPC stdio handshakes.

`test_gdrive_sync.py` runs a self-contained mock OAuth2 + Google Drive v3 server to verify token refresh, debounced auto-push, WAL snapshot integrity, two-way multi-machine sync, offline degradation, and the `memory_sync` MCP tool.

## License

[MIT](LICENSE)
