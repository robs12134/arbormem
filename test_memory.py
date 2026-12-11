#!/usr/bin/env python3
"""End-to-end test suite for TopicMemoryStore and MCP stdio server."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from memory_store import MemoryConfig, TopicMemoryStore, normalize_path


def test_config_and_providers() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        # 1. Config file + provider="none" (pure FTS5)
        cfg_file = Path(tmp) / "config.json"
        db_none = str(Path(tmp) / "fts_only.db")
        cfg_file.write_text(
            json.dumps(
                {
                    "db_path": db_none,
                    "embed_provider": "none",
                    "default_agent_id": "planner-agent",
                }
            ),
            encoding="utf-8",
        )
        cfg = MemoryConfig.load(config_path=str(cfg_file))
        store = TopicMemoryStore(config=cfg)
        m = store.store_memory(
            topic_path="/ops/deploy",
            kind="fact",
            title="Zero-downtime blue/green deploy",
            content="Production uses blue/green deployments behind nginx.",
        )
        assert m["agent_id"] == "planner-agent"
        assert m["embedded"] is False
        res = store.search_memory("nginx blue green")
        assert res["used_embeddings"] is False
        assert len(res["results"]) == 1 and res["results"][0]["id"] == m["id"]

        # 2. OpenAI-compatible provider against local Ollama /v1/embeddings
        db_oai = str(Path(tmp) / "openai_compat.db")
        cfg_oai = MemoryConfig.load(
            db_path=db_oai,
            embed_provider="openai",
            embed_url="http://127.0.0.1:11434/v1/embeddings",
            embed_model="qwen3-embedding:0.6b",
        )
        store_oai = TopicMemoryStore(config=cfg_oai)
        m_oai = store_oai.store_memory(
            topic_path="/ml/embeddings",
            kind="note",
            title="OpenAI compatible local embeddings",
            content="Ollama serves OpenAI-compatible embeddings on /v1/embeddings.",
        )
        assert m_oai["embedded"] is True
        print("PASS: test_config_and_providers (config.json, none/FTS5, openai-compat)")


def test_store_and_search() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test.db")
        store = TopicMemoryStore(db_path=db_path)

        # 1. Path normalization
        assert normalize_path(" Work / Backend API / Auth_Flow ") == "/work/backend-api/auth-flow"
        assert normalize_path("/") == "/"

        # 2. Store memories across branches
        m1 = store.store_memory(
            topic_path="/work/api/auth",
            kind="decision",
            title="Use short-lived JWT access tokens",
            content="Access tokens expire in 15 minutes; refresh tokens are rotated in HTTP-only cookies.",
            agent_id="backend-agent",
            tags=["jwt", "security"],
        )
        assert m1["embedded"] is True, "Expected local qwen3-embedding:0.6b to embed memory"

        m2 = store.store_memory(
            topic_path="/work/frontend/ui",
            kind="preference",
            title="Dark mode by default",
            content="The dashboard uses Tailwind CSS with dark theme enabled by default.",
            agent_id="frontend-agent",
            tags=["css", "theme"],
        )
        assert m2["embedded"] is True

        m3 = store.store_memory(
            topic_path="/work/api/auth",
            kind="decision",
            title="Use 30-minute JWT access tokens",
            content="Increased JWT access token TTL from 15 minutes to 30 minutes after mobile feedback.",
            agent_id="backend-agent",
            tags=["jwt", "security"],
            supersedes_id=m1["id"],
        )
        assert m3["superseded_id"] == m1["id"]

        # 3. Topic summaries & tree browsing
        store.summarize_topic("/work/api/auth", "Authentication decisions and JWT token lifecycle.")
        tree = store.list_tree("/", max_depth=4)
        assert tree["total_memories"] == 2  # m1 superseded, so m2 + m3 active
        assert tree["children"][0]["path"] == "/work"

        # 4. Hybrid semantic search (paraphrase without exact words)
        res = store.search_memory("how long before login session expires", scope="/work/api")
        assert res["used_embeddings"] is True
        assert len(res["results"]) >= 1
        assert res["results"][0]["id"] == m3["id"], f"Expected m3 first, got {res['results']}"

        # 5. Cross-topic link
        link = store.link_memories(m3["id"], m2["id"], "relates_to")
        assert link["relation"] == "relates_to"
        topic_data = store.get_topic("/work/api/auth")
        assert len(topic_data["memories"]) == 1
        assert len(topic_data["memories"][0]["links"]) == 1

        # 6. Move topic subtree
        moved = store.move_topic("/work/api", "/engineering/services/api")
        assert moved["topics_moved"] == 2
        moved_topic = store.get_topic("/engineering/services/api/auth")
        assert len(moved_topic["memories"]) == 1

        # 7. Concurrent multi-agent writes (WAL mode)
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                local_store = TopicMemoryStore(db_path=db_path)
                local_store.store_memory(
                    topic_path=f"/concurrent/agent-{idx}",
                    kind="fact",
                    title=f"Fact from agent {idx}",
                    content=f"Concurrent write test number {idx}.",
                    agent_id=f"agent-{idx}",
                )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, f"Concurrent write errors: {errors}"

        print("PASS: test_store_and_search (including live embeddings + WAL concurrency)")


def test_mcp_stdio_protocol() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "mcp_test.db")
        server_py = str(Path(__file__).parent / "server.py")
        env = os.environ.copy()
        env["MEMORY_DB_PATH"] = db_path

        proc = subprocess.Popen(
            [sys.executable, server_py],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin and proc.stdout

        def rpc(payload: dict) -> dict:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            return json.loads(line)

        init_resp = rpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}},
            }
        )
        assert init_resp["result"]["serverInfo"]["name"] == "arbormem"

        tools_resp = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        assert {"memory_tree", "memory_search", "memory_store", "memory_summarize_topic"}.issubset(tool_names)

        store_resp = rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "memory_store",
                    "arguments": {
                        "topic_path": "/projects/demo/setup",
                        "kind": "note",
                        "title": "Demo setup note",
                        "content": "Uses Python 3.14 and SQLite WAL mode.",
                        "agent_id": "test-agent",
                    },
                },
            }
        )
        assert store_resp["result"]["isError"] is False
        stored_data = json.loads(store_resp["result"]["content"][0]["text"])
        assert stored_data["topic_path"] == "/projects/demo/setup"
        assert stored_data["embedded"] is True

        tree_resp = rpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "memory_tree", "arguments": {"path": "/", "max_depth": 4}},
            }
        )
        tree_data = json.loads(tree_resp["result"]["content"][0]["text"])
        assert tree_data["total_memories"] == 1

        proc.stdin.close()
        proc.wait(timeout=5)
        assert proc.returncode == 0
        print("PASS: test_mcp_stdio_protocol")


if __name__ == "__main__":
    test_config_and_providers()
    test_store_and_search()
    test_mcp_stdio_protocol()
    print("ALL TESTS PASSED")
