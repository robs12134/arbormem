#!/usr/bin/env python3
"""Self-contained tests for automatic Google Drive v3 sync (mock OAuth2 + Drive API server)."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gdrive_sync import GDriveSyncConfig, GoogleDriveSyncManager
from memory_store import MemoryConfig, TopicMemoryStore


class MockGoogleDriveServer:
    """In-memory mock of Google OAuth2 token endpoint + Google Drive API v3."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.folders: dict[str, dict[str, Any]] = {}
        self.files: dict[str, dict[str, Any]] = {}
        self.file_bytes: dict[str, bytes] = {}
        self.upload_count = 0
        self.download_count = 0
        self.refresh_count = 0
        self.next_id = 1
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> "MockGoogleDriveServer":
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _check_auth(self) -> bool:
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer "):
                    self._send_json(401, {"error": "unauthorized"})
                    return False
                return True

            def _parse_multipart(self, content_type: str, body: bytes) -> tuple[dict[str, Any], bytes]:
                m = re.search(r"boundary=([^\s;]+)", content_type)
                assert m, f"Missing multipart boundary in {content_type}"
                boundary = b"--" + m.group(1).encode("utf-8")
                parts = body.split(boundary)
                meta_part = parts[1].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
                media_part = parts[2].split(b"\r\n\r\n", 1)[1]
                if media_part.endswith(b"\r\n"):
                    media_part = media_part[:-2]
                return json.loads(meta_part.decode("utf-8")), media_part

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(length) if length > 0 else b""

                if parsed.path == "/token":
                    with parent.lock:
                        parent.refresh_count += 1
                    self._send_json(
                        200,
                        {
                            "access_token": f"mock-access-token-{parent.refresh_count}",
                            "expires_in": 3600,
                            "token_type": "Bearer",
                        },
                    )
                    return

                if not self._check_auth():
                    return

                # Create folder
                if parsed.path == "/drive/v3/files":
                    meta = json.loads(body.decode("utf-8"))
                    with parent.lock:
                        fid = f"folder_{parent.next_id}"
                        parent.next_id += 1
                        rec = {"id": fid, "name": meta["name"], "mimeType": meta["mimeType"]}
                        parent.folders[fid] = rec
                    self._send_json(200, rec)
                    return

                # Multipart file upload (create)
                if parsed.path == "/upload/drive/v3/files":
                    meta, data = self._parse_multipart(self.headers.get("Content-Type", ""), body)
                    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                    md5 = hashlib.md5(data).hexdigest()
                    with parent.lock:
                        fid = f"file_{parent.next_id}"
                        parent.next_id += 1
                        parent.upload_count += 1
                        rec = {
                            "id": fid,
                            "name": meta["name"],
                            "parents": meta.get("parents", []),
                            "modifiedTime": now,
                            "md5Checksum": md5,
                            "size": str(len(data)),
                        }
                        parent.files[fid] = rec
                        parent.file_bytes[fid] = data
                    self._send_json(200, rec)
                    return

                self._send_json(404, {"error": f"unhandled POST {parsed.path}"})

            def do_PATCH(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urllib.parse.urlparse(self.path)
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(length) if length > 0 else b""

                if parsed.path.startswith("/upload/drive/v3/files/"):
                    fid = parsed.path.rsplit("/", 1)[-1]
                    with parent.lock:
                        if fid not in parent.files:
                            self._send_json(404, {"error": "not found"})
                            return
                        meta, data = self._parse_multipart(self.headers.get("Content-Type", ""), body)
                        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                        md5 = hashlib.md5(data).hexdigest()
                        parent.upload_count += 1
                        rec = parent.files[fid]
                        rec["name"] = meta.get("name", rec["name"])
                        rec["modifiedTime"] = now
                        rec["md5Checksum"] = md5
                        rec["size"] = str(len(data))
                        parent.file_bytes[fid] = data
                    self._send_json(200, rec)
                    return

                self._send_json(404, {"error": f"unhandled PATCH {parsed.path}"})

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)

                # List folders or files
                if parsed.path == "/drive/v3/files":
                    q = qs.get("q", [""])[0]
                    with parent.lock:
                        if "application/vnd.google-apps.folder" in q:
                            m = re.search(r"name = '([^']+)'", q)
                            name = m.group(1) if m else ""
                            matches = [f for f in parent.folders.values() if f["name"] == name]
                            self._send_json(200, {"files": matches})
                            return
                        m_name = re.search(r"name = '([^']+)'", q)
                        m_parent = re.search(r"'([^']+)' in parents", q)
                        name = m_name.group(1) if m_name else ""
                        pid = m_parent.group(1) if m_parent else ""
                        matches = [
                            f
                            for f in parent.files.values()
                            if f["name"] == name and pid in f.get("parents", [])
                        ]
                        self._send_json(200, {"files": matches})
                    return

                # Download file media
                if parsed.path.startswith("/drive/v3/files/") and qs.get("alt") == ["media"]:
                    fid = parsed.path.rsplit("/", 1)[-1]
                    with parent.lock:
                        if fid not in parent.file_bytes:
                            self._send_json(404, {"error": "not found"})
                            return
                        parent.download_count += 1
                        data = parent.file_bytes[fid]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-sqlite3")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                self._send_json(404, {"error": f"unhandled GET {parsed.path}"})

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()


def _write_mock_creds_and_token(tmp_dir: Path, expired: bool = True) -> tuple[Path, Path]:
    creds = tmp_dir / "gdrive_credentials.json"
    creds.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "test-client-id.apps.googleusercontent.com",
                    "client_secret": "test-client-secret",
                }
            }
        ),
        encoding="utf-8",
    )
    token = tmp_dir / "gdrive_token.json"
    token.write_text(
        json.dumps(
            {
                "access_token": "stale-token" if expired else "fresh-token",
                "refresh_token": "test-refresh-token",
                "expires_at": (time.time() - 100) if expired else (time.time() + 3600),
            }
        ),
        encoding="utf-8",
    )
    return creds, token


def test_config_loading_gdrive() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cfg_file = Path(tmp) / "config.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "embed_provider": "none",
                    "gdrive_sync_enabled": True,
                    "gdrive_folder_name": "MyCustomFolder",
                    "gdrive_file_name": "custom.db",
                    "gdrive_debounce_seconds": 2.5,
                    "gdrive_sync_on_startup": False,
                }
            ),
            encoding="utf-8",
        )
        cfg = MemoryConfig.load(config_path=str(cfg_file))
        assert cfg.gdrive_sync_enabled is True
        assert cfg.gdrive_folder_name == "MyCustomFolder"
        assert cfg.gdrive_file_name == "custom.db"
        assert cfg.gdrive_debounce_seconds == 2.5
        assert cfg.gdrive_sync_on_startup is False
        print("PASS: test_config_loading_gdrive")


def test_auto_debounced_push_and_two_way_sync() -> None:
    mock = MockGoogleDriveServer().start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            creds, token = _write_mock_creds_and_token(tmp_path, expired=True)

            # --- Machine A: writes multiple memories rapidly; debounced push coalesces them ---
            db_a = tmp_path / "machine_a" / "memory.db"
            sync_cfg_a = GDriveSyncConfig(
                enabled=True,
                credentials_path=str(creds),
                token_path=str(token),
                folder_name="ArborMem",
                file_name="memory.db",
                debounce_seconds=0.35,
                sync_on_startup=True,
                token_uri=f"{mock.base_url}/token",
                api_base=f"{mock.base_url}/drive/v3",
                upload_base=f"{mock.base_url}/upload/drive/v3",
            )
            mgr_a = GoogleDriveSyncManager(str(db_a), sync_cfg_a)
            store_a = TopicMemoryStore(
                config=MemoryConfig.load(db_path=str(db_a), embed_provider="none"),
                sync_manager=mgr_a,
            )

            store_a.store_memory(
                topic_path="/work/sync-test",
                kind="decision",
                title="First synced memory",
                content="Written on machine A and synced automatically to Google Drive.",
            )
            store_a.store_memory(
                topic_path="/work/sync-test",
                kind="fact",
                title="Second synced memory",
                content="Rapid second write should coalesce into one debounced upload.",
            )
            store_a.summarize_topic("/work/sync-test", "Memories for testing Google Drive sync.")

            # Wait for debounce timer to fire
            deadline = time.time() + 4.0
            while mock.upload_count < 1 and time.time() < deadline:
                time.sleep(0.05)

            assert mock.refresh_count >= 1, "Expected expired OAuth token to refresh automatically"
            assert mock.upload_count == 1, f"Expected 1 coalesced upload, got {mock.upload_count}"
            assert (os.stat(token).st_mode & 0o777) == 0o600

            # --- Machine B: fresh DB starts up -> automatically pulls Machine A's snapshot ---
            db_b = tmp_path / "machine_b" / "memory.db"
            sync_cfg_b = GDriveSyncConfig(
                enabled=True,
                credentials_path=str(creds),
                token_path=str(token),
                folder_name="ArborMem",
                file_name="memory.db",
                debounce_seconds=10.0,  # Long debounce to test flush-on-close
                sync_on_startup=True,
                token_uri=f"{mock.base_url}/token",
                api_base=f"{mock.base_url}/drive/v3",
                upload_base=f"{mock.base_url}/upload/drive/v3",
            )
            mgr_b = GoogleDriveSyncManager(str(db_b), sync_cfg_b)
            store_b = TopicMemoryStore(
                config=MemoryConfig.load(db_path=str(db_b), embed_provider="none"),
                sync_manager=mgr_b,
            )

            assert mock.download_count == 1, "Expected Machine B to pull snapshot on startup"
            topic_b = store_b.get_topic("/work/sync-test")
            assert len(topic_b["memories"]) == 2
            assert topic_b["topic"]["summary"] == "Memories for testing Google Drive sync."

            # Machine B adds a new memory and closes immediately -> flush() pushes synchronously
            time.sleep(0.05)
            store_b.store_memory(
                topic_path="/work/sync-test",
                kind="note",
                title="Memory from machine B",
                content="Flushed cleanly to Drive on shutdown.",
            )
            assert mgr_b.status()["pending_push"] is True
            store_b.close()
            assert mock.upload_count == 2, f"Expected flush upload on close, got {mock.upload_count}"
            assert mgr_b.status()["pending_push"] is False

            # --- Machine A runs two-way sync -> pulls Machine B's new memory & creates pre-pull backup ---
            sync_res = store_a.sync_gdrive("sync")
            assert sync_res["status"] == "pulled", f"Expected pull on Machine A, got {sync_res}"
            assert Path(str(db_a) + ".pre-pull.bak").is_file()

            topic_a = store_a.get_topic("/work/sync-test")
            titles = {m["title"] for m in topic_a["memories"]}
            assert "Memory from machine B" in titles
            assert len(titles) == 3

            store_a.close()
            print("PASS: test_auto_debounced_push_and_two_way_sync")
    finally:
        mock.stop()


def test_offline_graceful_degradation() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        creds, token = _write_mock_creds_and_token(tmp_path, expired=False)
        db_path = tmp_path / "offline.db"
        sync_cfg = GDriveSyncConfig(
            enabled=True,
            credentials_path=str(creds),
            token_path=str(token),
            debounce_seconds=0.1,
            sync_on_startup=True,
            timeout=1.0,
            api_base="http://127.0.0.1:1/drive/v3",
            upload_base="http://127.0.0.1:1/upload/drive/v3",
        )
        mgr = GoogleDriveSyncManager(str(db_path), sync_cfg)
        store = TopicMemoryStore(
            config=MemoryConfig.load(db_path=str(db_path), embed_provider="none"),
            sync_manager=mgr,
        )
        # Local writes must succeed even though Google Drive is unreachable
        m = store.store_memory(
            topic_path="/offline/test",
            kind="fact",
            title="Offline resilience",
            content="ArborMem continues working locally when Drive is unreachable.",
        )
        assert m["id"] > 0
        time.sleep(0.3)
        st = store.sync_gdrive("status")
        assert st["last_error"] is not None
        store.close()
        print("PASS: test_offline_graceful_degradation")


def test_mcp_memory_sync_tool() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "mcp_sync.db")
        server_py = str(Path(__file__).parent / "server.py")
        env = os.environ.copy()
        env["MEMORY_DB_PATH"] = db_path
        env["EMBED_PROVIDER"] = "none"
        env["GDRIVE_SYNC_ENABLED"] = "false"

        proc = subprocess.Popen(
            [sys.executable, server_py],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin and proc.stdout

        def rpc(payload: dict[str, Any]) -> dict[str, Any]:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        rpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}},
            }
        )
        tools_resp = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        assert "memory_sync" in tool_names

        status_resp = rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "memory_sync", "arguments": {"action": "status"}},
            }
        )
        assert status_resp["result"]["isError"] is False
        status_data = json.loads(status_resp["result"]["content"][0]["text"])
        assert status_data["enabled"] is False
        assert status_data["folder_name"] == "ArborMem"

        proc.stdin.close()
        proc.wait(timeout=5)
        assert proc.returncode == 0
        print("PASS: test_mcp_memory_sync_tool")


if __name__ == "__main__":
    test_config_loading_gdrive()
    test_auto_debounced_push_and_two_way_sync()
    test_offline_graceful_degradation()
    test_mcp_memory_sync_tool()
    print("ALL GDRIVE SYNC TESTS PASSED")
