#!/usr/bin/env python3
"""
Configurable installer for the ArborMem MCP server and agent skill.

Examples:
  python3 install.py
  python3 install.py --embed-provider openai --embed-url http://127.0.0.1:11434/v1/embeddings --embed-model qwen3-embedding:0.6b
  python3 install.py --embed-provider none
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
SERVER_PATH = REPO_DIR / "server.py"
SKILL_SOURCE = REPO_DIR / "skills" / "arbormem" / "SKILL.md"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Install ArborMem MCP server and agent skill")
    parser.add_argument(
        "--mcp-config",
        default="~/.gemini/config/mcp_config.json",
        help="Path to MCP client config file (default: ~/.gemini/config/mcp_config.json)",
    )
    parser.add_argument(
        "--skills-dir",
        default="~/.gemini/config/skills",
        help="Directory to install the arbormem skill (default: ~/.gemini/config/skills)",
    )
    parser.add_argument(
        "--db",
        default="~/.local/share/arbormem/memory.db",
        help="SQLite database path (default: ~/.local/share/arbormem/memory.db)",
    )
    parser.add_argument(
        "--embed-provider",
        choices=["ollama", "openai", "none"],
        default="ollama",
        help="Embedding provider (default: ollama)",
    )
    parser.add_argument(
        "--embed-url",
        default=None,
        help="Embedding endpoint URL (auto-selected from provider if omitted)",
    )
    parser.add_argument(
        "--embed-model",
        default="qwen3-embedding:0.6b",
        help="Embedding model name (default: qwen3-embedding:0.6b)",
    )
    parser.add_argument(
        "--embed-api-key",
        default="",
        help="Optional API key for OpenAI-compatible embedding providers",
    )
    parser.add_argument(
        "--skip-skill",
        action="store_true",
        help="Skip installing the agent SKILL.md",
    )
    parser.add_argument(
        "--gdrive-sync",
        action="store_true",
        help="Enable automatic two-way Google Drive sync in the MCP server env",
    )
    parser.add_argument(
        "--gdrive-credentials",
        default="~/.config/arbormem/gdrive_credentials.json",
        help="Path to Google OAuth client credentials JSON (default: ~/.config/arbormem/gdrive_credentials.json)",
    )
    parser.add_argument(
        "--gdrive-token",
        default="~/.config/arbormem/gdrive_token.json",
        help="Path to Google OAuth token JSON (default: ~/.config/arbormem/gdrive_token.json)",
    )
    parser.add_argument(
        "--gdrive-folder",
        default="ArborMem",
        help="Google Drive folder name for syncing (default: ArborMem)",
    )
    parser.add_argument(
        "--gdrive-debounce",
        type=float,
        default=5.0,
        help="Debounce delay in seconds before auto-pushing writes (default: 5.0)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    embed_url = args.embed_url or (
        "http://127.0.0.1:11434/v1/embeddings"
        if args.embed_provider == "openai"
        else "http://127.0.0.1:11434/api/embed"
    )
    db_path = str(Path(args.db).expanduser().resolve())
    mcp_config_path = Path(args.mcp_config).expanduser()
    mcp_config_path.parent.mkdir(parents=True, exist_ok=True)

    if mcp_config_path.is_file():
        cfg = json.loads(mcp_config_path.read_text(encoding="utf-8"))
    else:
        cfg = {}

    cfg.setdefault("mcpServers", {})
    env_block = {
        "MEMORY_DB_PATH": db_path,
        "EMBED_PROVIDER": args.embed_provider,
        "EMBED_URL": embed_url,
        "EMBED_MODEL": args.embed_model,
    }
    if args.embed_api_key:
        env_block["EMBED_API_KEY"] = args.embed_api_key
    if args.gdrive_sync:
        env_block["GDRIVE_SYNC_ENABLED"] = "true"
        env_block["GDRIVE_CREDENTIALS_PATH"] = str(Path(args.gdrive_credentials).expanduser().resolve())
        env_block["GDRIVE_TOKEN_PATH"] = str(Path(args.gdrive_token).expanduser().resolve())
        env_block["GDRIVE_FOLDER_NAME"] = args.gdrive_folder
        env_block["GDRIVE_DEBOUNCE_SECONDS"] = str(args.gdrive_debounce)

    cfg["mcpServers"]["arbormem"] = {
        "command": sys.executable,
        "args": [str(SERVER_PATH)],
        "env": env_block,
    }

    mcp_config_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    print(f"Registered 'arbormem' MCP server in {mcp_config_path}")

    if not args.skip_skill:
        skill_dest = Path(args.skills_dir).expanduser() / "arbormem" / "SKILL.md"
        skill_dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SKILL_SOURCE, skill_dest)
        print(f"Installed 'arbormem' skill to {skill_dest}")

    if args.gdrive_sync:
        token_p = Path(args.gdrive_token).expanduser()
        if not token_p.is_file():
            print(
                f"\nGoogle Drive sync enabled. Authenticate once before restarting:\n"
                f"  python3 {REPO_DIR / 'gdrive_sync.py'} auth "
                f"--credentials {args.gdrive_credentials} --token {args.gdrive_token}"
            )

    print("\nDone! Restart your agent session to pick up the ArborMem MCP server and skill.")


if __name__ == "__main__":
    main()
