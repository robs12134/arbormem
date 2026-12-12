#!/usr/bin/env python3
"""
Local MCP Stdio Server for Topic-Wise Multi-Agent Memory.

Speaks MCP JSON-RPC 2.0 over newline-delimited stdin/stdout.
Zero external dependencies — uses only Python 3 stdlib + memory_store.py.
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from typing import Any

from memory_store import MemoryConfig, TopicMemoryStore, VALID_KINDS, VALID_RELATIONS

SERVER_INFO = {
    "name": "arbormem",
    "version": "1.0.0",
}

SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "memory_tree",
        "description": (
            "Browse the hierarchical topic tree with rolling summaries and memory counts. "
            "Use this first to discover existing topic paths before reading or storing memories."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Root topic path to inspect (default: '/'). Example: '/work/backend'.",
                    "default": "/",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "How many levels deep to expand from path (default: 3).",
                    "default": 3,
                },
            },
        },
    },
    {
        "name": "memory_get_topic",
        "description": (
            "Read a specific topic's summary, subtopics, and stored memories (with cross-links)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic_path": {
                    "type": "string",
                    "description": "Topic path to read, e.g. '/work/project-a/auth'.",
                },
                "include_subtopics": {
                    "type": "boolean",
                    "description": "If true, also return memories from all descendant subtopics.",
                    "default": False,
                },
                "include_superseded": {
                    "type": "boolean",
                    "description": "If true, include historical/superseded memories.",
                    "default": False,
                },
                "limit": {
                    "type": "integer",
                    "description": "Max memories to return (default: 50).",
                    "default": 50,
                },
            },
            "required": ["topic_path"],
        },
    },
    {
        "name": "memory_search",
        "description": (
            "Hybrid semantic + keyword (FTS5) search across memories. "
            "Optionally scope to a topic subtree or filter by memory kind."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural language query or technical keywords to search for.",
                },
                "scope": {
                    "type": "string",
                    "description": "Subtree path to restrict search to (default: '/' for all topics).",
                    "default": "/",
                },
                "kind": {
                    "type": "string",
                    "enum": sorted(VALID_KINDS),
                    "description": "Optional filter by memory kind.",
                },
                "top_k": {
                    "type": "integer",
                    "description": "Number of top results to return (default: 8).",
                    "default": 8,
                },
                "include_superseded": {
                    "type": "boolean",
                    "description": "Include superseded historical memories (default: false).",
                    "default": False,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_store",
        "description": (
            "Store a structured, atomic memory under a hierarchical topic path. "
            "Automatically creates missing parent topic nodes and embeds content locally. "
            "Use supersedes_id when updating an outdated memory."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic_path": {
                    "type": "string",
                    "description": "Hierarchical lowercase kebab-case path, e.g. '/work/api/auth'.",
                },
                "kind": {
                    "type": "string",
                    "enum": sorted(VALID_KINDS),
                    "description": "Category of memory.",
                },
                "title": {
                    "type": "string",
                    "description": "Concise one-line title for fast scanning.",
                },
                "content": {
                    "type": "string",
                    "description": "Self-contained, atomic memory content.",
                },
                "agent_id": {
                    "type": "string",
                    "description": "Identifier of the agent writing this memory (default from config).",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional lowercase tags for cross-cutting categorization.",
                },
                "confidence": {
                    "type": "number",
                    "description": "Confidence score between 0.0 and 1.0 (default: 1.0).",
                    "default": 1.0,
                },
                "supersedes_id": {
                    "type": "integer",
                    "description": "Optional ID of an older memory that this new memory replaces.",
                },
            },
            "required": ["topic_path", "kind", "title", "content"],
        },
    },
    {
        "name": "memory_summarize_topic",
        "description": (
            "Create or update the rolling summary of a topic node so agents can browse the tree "
            "top-down without loading every individual memory."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic_path": {
                    "type": "string",
                    "description": "Topic path to summarize, e.g. '/work/api/auth'.",
                },
                "summary": {
                    "type": "string",
                    "description": "Concise 1-3 sentence summary of what this topic branch contains.",
                },
            },
            "required": ["topic_path", "summary"],
        },
    },
    {
        "name": "memory_link",
        "description": (
            "Create a cross-topic link between two memory IDs (e.g., linking an auth decision to a security issue)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_id": {"type": "integer", "description": "Source memory ID."},
                "to_id": {"type": "integer", "description": "Target memory ID."},
                "relation": {
                    "type": "string",
                    "enum": sorted(VALID_RELATIONS),
                    "default": "relates_to",
                },
            },
            "required": ["from_id", "to_id"],
        },
    },
    {
        "name": "memory_move_topic",
        "description": "Rename or reorganize a topic subtree to a new path in the tree.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "old_path": {"type": "string", "description": "Existing topic path."},
                "new_path": {"type": "string", "description": "New topic path."},
            },
            "required": ["old_path", "new_path"],
        },
    },
    {
        "name": "memory_delete",
        "description": "Permanently delete a memory by ID (prefer memory_store with supersedes_id for normal updates).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "integer", "description": "Memory ID to delete."},
            },
            "required": ["memory_id"],
        },
    },
    {
        "name": "memory_reindex",
        "description": "Backfill or refresh embeddings for any memories missing them or using an older model.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "memory_sync",
        "description": (
            "Check Google Drive automatic sync status or trigger an immediate push, pull, or two-way sync "
            "of the ArborMem database."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "push", "pull", "sync"],
                    "description": "Sync operation to perform (default: 'status').",
                    "default": "status",
                },
                "force": {
                    "type": "boolean",
                    "description": "Force push or pull even when timestamps or checksums match (default: false).",
                    "default": False,
                },
            },
        },
    },
]


def _send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def dispatch_tool(store: TopicMemoryStore, name: str, args: dict[str, Any]) -> Any:
    if name == "memory_tree":
        return store.list_tree(
            path=args.get("path", "/"),
            max_depth=args.get("max_depth", 3),
        )
    if name == "memory_get_topic":
        return store.get_topic(
            topic_path=args["topic_path"],
            include_subtopics=bool(args.get("include_subtopics", False)),
            include_superseded=bool(args.get("include_superseded", False)),
            limit=int(args.get("limit", 50)),
        )
    if name == "memory_search":
        return store.search_memory(
            query=args["query"],
            scope=args.get("scope", "/"),
            kind=args.get("kind"),
            top_k=int(args.get("top_k", 8)),
            include_superseded=bool(args.get("include_superseded", False)),
        )
    if name == "memory_store":
        return store.store_memory(
            topic_path=args["topic_path"],
            kind=args["kind"],
            title=args["title"],
            content=args["content"],
            agent_id=args.get("agent_id"),
            tags=args.get("tags"),
            confidence=float(args.get("confidence", 1.0)),
            supersedes_id=args.get("supersedes_id"),
        )
    if name == "memory_summarize_topic":
        return store.summarize_topic(
            topic_path=args["topic_path"],
            summary=args["summary"],
        )
    if name == "memory_link":
        return store.link_memories(
            from_id=int(args["from_id"]),
            to_id=int(args["to_id"]),
            relation=args.get("relation", "relates_to"),
        )
    if name == "memory_move_topic":
        return store.move_topic(
            old_path=args["old_path"],
            new_path=args["new_path"],
        )
    if name == "memory_delete":
        return store.delete_memory(memory_id=int(args["memory_id"]))
    if name == "memory_reindex":
        return store.reindex_embeddings()
    if name == "memory_sync":
        return store.sync_gdrive(
            action=args.get("action", "status"),
            force=bool(args.get("force", False)),
        )
    raise ValueError(f"Unknown tool: {name}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Topic-Wise Multi-Agent Memory MCP Server")
    parser.add_argument("--config", help="Path to JSON config file")
    parser.add_argument("--db", help="Path to SQLite database file")
    parser.add_argument("--embed-provider", choices=["ollama", "openai", "none"], help="Embedding provider")
    parser.add_argument("--embed-url", help="Embedding API endpoint URL")
    parser.add_argument("--embed-model", help="Embedding model name")
    parser.add_argument("--embed-timeout", type=float, help="Embedding HTTP timeout in seconds")
    parser.add_argument(
        "--gdrive-sync",
        action="store_true",
        default=None,
        help="Enable automatic Google Drive two-way sync",
    )
    parser.add_argument("--gdrive-credentials", help="Path to Google OAuth client credentials JSON")
    parser.add_argument("--gdrive-token", help="Path to Google OAuth token JSON")
    parser.add_argument("--gdrive-folder", help="Google Drive folder name (default: ArborMem)")
    parser.add_argument("--gdrive-file-name", help="Google Drive file name (default: memory.db)")
    parser.add_argument("--gdrive-debounce", type=float, help="Debounce delay in seconds before auto-push")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    cli = parse_args(argv)
    config = MemoryConfig.load(
        config_path=cli.config,
        db_path=cli.db,
        embed_provider=cli.embed_provider,
        embed_url=cli.embed_url,
        embed_model=cli.embed_model,
        embed_timeout=cli.embed_timeout,
        gdrive_sync_enabled=cli.gdrive_sync,
        gdrive_credentials_path=cli.gdrive_credentials,
        gdrive_token_path=cli.gdrive_token,
        gdrive_folder_name=cli.gdrive_folder,
        gdrive_file_name=cli.gdrive_file_name,
        gdrive_debounce_seconds=cli.gdrive_debounce,
    )
    store = TopicMemoryStore(config=config)

    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue

            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _send(_error(None, -32700, f"Parse error: {exc}"))
                continue

            req_id = msg.get("id")
            method = msg.get("method")
            params = msg.get("params") or {}

            if req_id is None:
                continue

            try:
                if method == "initialize":
                    client_ver = params.get("protocolVersion", "2024-11-05")
                    proto_ver = (
                        client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else "2024-11-05"
                    )
                    _send(
                        _result(
                            req_id,
                            {
                                "protocolVersion": proto_ver,
                                "capabilities": {"tools": {"listChanged": False}},
                                "serverInfo": SERVER_INFO,
                            },
                        )
                    )
                elif method == "ping":
                    _send(_result(req_id, {}))
                elif method == "tools/list":
                    _send(_result(req_id, {"tools": TOOLS}))
                elif method == "tools/call":
                    tool_name = params.get("name", "")
                    tool_args = params.get("arguments") or {}
                    try:
                        data = dispatch_tool(store, tool_name, tool_args)
                        _send(
                            _result(
                                req_id,
                                {
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": json.dumps(data, indent=2, ensure_ascii=False),
                                        }
                                    ],
                                    "isError": False,
                                },
                            )
                        )
                    except Exception as exc:
                        _send(
                            _result(
                                req_id,
                                {
                                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                                    "isError": True,
                                },
                            )
                        )
                else:
                    _send(_error(req_id, -32601, f"Method not found: {method}"))
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                _send(_error(req_id, -32603, f"Internal error: {exc}"))
    finally:
        store.close()


if __name__ == "__main__":
    main()
