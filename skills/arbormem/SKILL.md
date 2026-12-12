---
name: arbormem
description: >-
  ArborMem hierarchical topic-wise memory system for multi-agent work.
  Activate when starting work on a project or topic to recall prior decisions and context,
  or when recording durable architectural decisions, root causes, user preferences,
  project facts, or cross-topic knowledge into the shared local SQLite memory tree.
---

# ArborMem — Topic-Wise Multi-Agent Memory Protocol

You have access to the **ArborMem** MCP server backed by a local SQLite (WAL + FTS5) database and configurable local/remote embeddings. There is **no background LLM** summarizing your work — **you** are responsible for keeping the memory tree clean, structured, and accurate.

---

## 1. Retrieval Workflow (Start of Task)

Before making assumptions or repeating past investigations:

1. **Browse the tree first (cheap & high-signal):**
   Call `memory_tree(path="/", max_depth=3)` (or a known subtree like `path="/work"`).
   Read the branch `summary` fields to locate relevant topics without loading unnecessary memories.
2. **Search within scope:**
   Call `memory_search(query="<your question or keywords>", scope="/<relevant-branch>", top_k=6)`.
   Hybrid search combines exact keyword matches (FTS5) with semantic similarity when embeddings are enabled.
3. **Drill into a topic only when needed:**
   Call `memory_get_topic(topic_path="/work/project-x/auth")` to inspect all active memories and cross-links under that node.

---

## 2. Writing Discipline (Keeping the Tree Clean)

### Path Naming Convention
Always use **lowercase kebab-case** hierarchical paths from general to specific:
- `/<domain>/<project>/<subtopic>`
- Good examples:
  - `/work/payments-api/auth`
  - `/work/payments-api/database`
  - `/personal/homelab/networking`
  - `/shared/conventions/python`
- **Before creating a new branch**, check `memory_tree` so you reuse existing branch names instead of creating duplicates (e.g., don't create `/work/Auth` if `/work/auth` exists).

### Atomic, Structured Memories (`memory_store`)
Store **one clear, self-contained idea per memory**:
- `kind`: Choose the most accurate type:
  - `decision` — architectural or product choices and *why* they were made
  - `architecture` — system structure, data flow, schemas, key file paths
  - `fact` — verified environment/API/domain facts
  - `bug` — root cause and fix for non-obvious bugs
  - `preference` — user workflow, style, or tool preferences
  - `todo` — durable follow-up work across sessions
  - `note` — other durable reference context
- `title`: Concise 1-line summary (scannable at a glance).
- `content`: Self-contained explanation with concrete details (paths, commands, trade-offs).
- `agent_id`: Identify your role/agent (e.g., `backend-agent`, `research-agent`, `main-agent`).
- `tags`: 2–5 lowercase keywords for cross-cutting lookup.

### Updating vs. Duplicating
- **Never leave contradictory facts active.** When a decision or fact changes, find the old memory ID via `memory_search` and call `memory_store(..., supersedes_id=<old_id>)`. This archives the old record while preserving history.
- Use `memory_delete` only for accidental junk or invalid entries.

### Maintaining Rolling Summaries (`memory_summarize_topic`)
- After adding or updating meaningful memories in a topic, update its node summary (1–3 crisp sentences) via `memory_summarize_topic(topic_path, summary)`.
- Good summaries let future agents navigate the tree in a single tool call.

### Cross-Topic Links (`memory_link`)
- When a memory in one branch affects or depends on another branch (e.g., an auth decision in `/work/api/auth` impacting `/work/mobile/login`), connect them with `memory_link(from_id, to_id, relation)` using `relates_to`, `depends_on`, `implements`, `caused_by`, or `contradicts`.

### Google Drive Sync (`memory_sync`)
- When Google Drive sync is enabled, writes are automatically backed up in the background (debounced) and newer remote snapshots are pulled on startup.
- Use `memory_sync(action="status")` to check sync state, or `memory_sync(action="sync")` / `push` / `pull` when an immediate sync is needed.

---

## 3. What NOT to Store

- **Never store secrets:** API keys, passwords, tokens, private keys, or credentials.
- **Never dump raw transcripts or full files:** store distilled conclusions, decisions, and file paths instead.
- **Never store transient noise:** one-off typos, temporary debug prints, or intermediate build logs.
