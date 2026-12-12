#!/usr/bin/env python3
"""
Zero-dependency Google Drive v3 automatic sync for ArborMem.

Uses only Python 3 standard library:
  - OAuth 2.0 Desktop flow with PKCE (localhost callback or manual code fallback)
  - Google Drive REST API v3 (drive.file scope)
  - Safe SQLite WAL snapshots via sqlite3.Connection.backup()
  - Debounced background push on writes + two-way pull on startup + flush on shutdown

CLI usage:
  python3 gdrive_sync.py auth   [--credentials PATH] [--token PATH] [--no-browser]
  python3 gdrive_sync.py push   [--db PATH] [--force]
  python3 gdrive_sync.py pull   [--db PATH] [--force]
  python3 gdrive_sync.py sync   [--db PATH]
  python3 gdrive_sync.py status [--db PATH]
"""

from __future__ import annotations

import argparse
import atexit
import base64
import hashlib
import html
import http.server
import json
import os
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_GDRIVE_CREDENTIALS_PATH = os.path.expanduser("~/.config/arbormem/gdrive_credentials.json")
DEFAULT_GDRIVE_TOKEN_PATH = os.path.expanduser("~/.config/arbormem/gdrive_token.json")
DEFAULT_GDRIVE_FOLDER_NAME = "ArborMem"
DEFAULT_GDRIVE_FILE_NAME = "memory.db"
DEFAULT_GDRIVE_DEBOUNCE_SECONDS = 5.0
DEFAULT_GDRIVE_TIMEOUT = 30.0

GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
GOOGLE_DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
GOOGLE_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_timestamp(value: str | None) -> float:
    if not value:
        return 0.0
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def _file_md5(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _db_effective_mtime(db_path: Path) -> float:
    """Return the latest mtime across the SQLite DB and its WAL file."""
    mtimes: list[float] = []
    for candidate in (db_path, Path(str(db_path) + "-wal")):
        try:
            if candidate.is_file():
                mtimes.append(candidate.stat().st_mtime)
        except OSError:
            pass
    return max(mtimes) if mtimes else 0.0


def _write_secure_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    os.replace(tmp_path, path)


def _escape_drive_query(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def load_oauth_client_config(credentials_path: str) -> dict[str, str]:
    """
    Load OAuth2 client_id and client_secret from a Google Cloud Console Desktop JSON
    file ({"installed": {...}}) or a flat JSON file ({"client_id": ..., "client_secret": ...}).
    """
    path = Path(os.path.expanduser(credentials_path))
    if not path.is_file():
        raise FileNotFoundError(
            f"Google Drive OAuth credentials file not found at '{path}'. "
            "Download a Desktop App OAuth client JSON from Google Cloud Console "
            "and save it to this path."
        )
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid credentials JSON in '{path}'.")

    block = raw.get("installed") or raw.get("web") or raw
    if not isinstance(block, dict):
        raise ValueError(f"Invalid credentials structure in '{path}'.")

    client_id = str(block.get("client_id", "")).strip()
    client_secret = str(block.get("client_secret", "")).strip()
    if not client_id or not client_secret:
        raise ValueError(
            f"Credentials file '{path}' must contain both 'client_id' and 'client_secret'."
        )

    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "auth_uri": str(block.get("auth_uri") or GOOGLE_AUTH_URI),
        "token_uri": str(block.get("token_uri") or GOOGLE_TOKEN_URI),
    }


def _create_sqlite_snapshot(db_path: Path, snapshot_path: Path) -> None:
    """Create a consistent single-file SQLite snapshot safely from a WAL-mode database."""
    src = sqlite3.connect(str(db_path), timeout=15.0)
    try:
        dst = sqlite3.connect(str(snapshot_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _validate_sqlite_snapshot(snapshot_path: Path) -> None:
    """Verify that a downloaded file is a valid SQLite database."""
    if not snapshot_path.is_file() or snapshot_path.stat().st_size < 16:
        raise ValueError("Downloaded Google Drive file is empty or not a valid SQLite database.")
    with snapshot_path.open("rb") as fh:
        header = fh.read(16)
    if header != b"SQLite format 3\x00":
        raise ValueError("Downloaded Google Drive file does not have a valid SQLite header.")
    conn = sqlite3.connect(str(snapshot_path), timeout=15.0)
    try:
        row = conn.execute("PRAGMA quick_check;").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise ValueError(f"Downloaded SQLite database failed integrity check: {row}")
    finally:
        conn.close()


def _restore_sqlite_snapshot(snapshot_path: Path, db_path: Path) -> None:
    """Atomically restore a validated SQLite snapshot into db_path via SQLite backup API."""
    _validate_sqlite_snapshot(snapshot_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Save a local safety backup before overwriting an existing database
    if db_path.is_file() and db_path.stat().st_size > 0:
        backup_path = Path(str(db_path) + ".pre-pull.bak")
        try:
            _create_sqlite_snapshot(db_path, backup_path)
        except sqlite3.Error as exc:
            print(f"[arbormem-gdrive] warning: could not create pre-pull backup: {exc}", file=sys.stderr)

    src = sqlite3.connect(str(snapshot_path), timeout=15.0)
    try:
        dst = sqlite3.connect(str(db_path), timeout=15.0)
        try:
            dst.execute("PRAGMA busy_timeout = 10000;")
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


@dataclass
class GDriveSyncConfig:
    enabled: bool = False
    credentials_path: str = DEFAULT_GDRIVE_CREDENTIALS_PATH
    token_path: str = DEFAULT_GDRIVE_TOKEN_PATH
    folder_name: str = DEFAULT_GDRIVE_FOLDER_NAME
    file_name: str = DEFAULT_GDRIVE_FILE_NAME
    debounce_seconds: float = DEFAULT_GDRIVE_DEBOUNCE_SECONDS
    sync_on_startup: bool = True
    timeout: float = DEFAULT_GDRIVE_TIMEOUT
    auth_uri: str = GOOGLE_AUTH_URI
    token_uri: str = GOOGLE_TOKEN_URI
    api_base: str = GOOGLE_DRIVE_API_BASE
    upload_base: str = GOOGLE_DRIVE_UPLOAD_BASE


class GoogleDriveClient:
    """Zero-dependency Google Drive REST API v3 client using OAuth 2.0 + urllib."""

    def __init__(self, config: GDriveSyncConfig) -> None:
        self.config = config
        self._token_lock = threading.Lock()
        is_local = any(
            h in self.config.api_base for h in ("127.0.0.1", "localhost", "::1")
        )
        self._opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if is_local
            else urllib.request.build_opener()
        )

    @property
    def credentials_path(self) -> Path:
        return Path(os.path.expanduser(self.config.credentials_path))

    @property
    def token_path(self) -> Path:
        return Path(os.path.expanduser(self.config.token_path))

    def is_configured(self) -> bool:
        return self.credentials_path.is_file()

    def is_authenticated(self) -> bool:
        if not self.token_path.is_file():
            return False
        try:
            token_data = json.loads(self.token_path.read_text(encoding="utf-8"))
            return bool(token_data.get("refresh_token") or token_data.get("access_token"))
        except (OSError, json.JSONDecodeError):
            return False

    def _http_json(
        self,
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> dict[str, Any]:
        req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        try:
            with self._opener.open(req, timeout=self.config.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except OSError:
                pass
            raise RuntimeError(f"Google Drive HTTP {exc.code} ({method} {url}): {err_body}") from exc

    def _load_token_data(self) -> dict[str, Any]:
        if not self.token_path.is_file():
            raise RuntimeError(
                f"Google Drive token not found at '{self.token_path}'. "
                "Run 'python3 gdrive_sync.py auth' to authenticate."
            )
        data = json.loads(self.token_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError(f"Invalid token file '{self.token_path}'.")
        return data

    def _get_access_token(self) -> str:
        with self._token_lock:
            token_data = self._load_token_data()
            access_token = str(token_data.get("access_token", "")).strip()
            expires_at = float(token_data.get("expires_at", 0.0) or 0.0)
            if access_token and expires_at > time.time() + 60.0:
                return access_token

            refresh_token = str(token_data.get("refresh_token", "")).strip()
            if not refresh_token:
                if access_token:
                    return access_token
                raise RuntimeError(
                    "Google Drive token has no refresh_token. "
                    "Re-run 'python3 gdrive_sync.py auth'."
                )

            client_cfg = load_oauth_client_config(str(self.credentials_path))
            token_uri = (
                self.config.token_uri
                if self.config.token_uri != GOOGLE_TOKEN_URI
                else client_cfg.get("token_uri", GOOGLE_TOKEN_URI)
            )
            form = urllib.parse.urlencode(
                {
                    "client_id": client_cfg["client_id"],
                    "client_secret": client_cfg["client_secret"],
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                }
            ).encode("utf-8")

            refreshed = self._http_json(
                token_uri,
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                body=form,
            )
            new_access = str(refreshed.get("access_token", "")).strip()
            if not new_access:
                raise RuntimeError(f"Token refresh failed: missing access_token in response: {refreshed}")

            expires_in = float(refreshed.get("expires_in", 3600))
            token_data["access_token"] = new_access
            token_data["expires_at"] = time.time() + expires_in
            if refreshed.get("refresh_token"):
                token_data["refresh_token"] = refreshed["refresh_token"]
            token_data["updated_at"] = _utc_now()
            _write_secure_json(self.token_path, token_data)
            return new_access

    def authenticate_interactive(self, open_browser: bool = True, timeout: float = 180.0) -> dict[str, Any]:
        """Run OAuth 2.0 Desktop Authorization Code + PKCE flow via a local callback server."""
        client_cfg = load_oauth_client_config(str(self.credentials_path))
        auth_uri = (
            self.config.auth_uri
            if self.config.auth_uri != GOOGLE_AUTH_URI
            else client_cfg.get("auth_uri", GOOGLE_AUTH_URI)
        )
        token_uri = (
            self.config.token_uri
            if self.config.token_uri != GOOGLE_TOKEN_URI
            else client_cfg.get("token_uri", GOOGLE_TOKEN_URI)
        )

        state = secrets.token_urlsafe(24)
        code_verifier = secrets.token_urlsafe(48)
        code_challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )

        result_box: dict[str, str] = {}
        done_event = threading.Event()

        class _CallbackHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                params = urllib.parse.parse_qs(parsed.query)
                if "error" in params:
                    result_box["error"] = params["error"][0]
                    msg = f"Authorization failed: {html.escape(result_box['error'])}"
                    status = 400
                elif "code" in params:
                    got_state = params.get("state", [""])[0]
                    if got_state != state:
                        result_box["error"] = "OAuth state mismatch."
                        msg = "Authorization failed: state mismatch."
                        status = 400
                    else:
                        result_box["code"] = params["code"][0]
                        msg = "ArborMem Google Drive authorization succeeded! You may close this tab."
                        status = 200
                else:
                    self.send_response(404)
                    self.end_headers()
                    return

                body = (
                    f"<html><body style='font-family:sans-serif;padding:2rem;'>"
                    f"<h2>{msg}</h2></body></html>"
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                done_event.set()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), _CallbackHandler)
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/callback"

        query = urllib.parse.urlencode(
            {
                "client_id": client_cfg["client_id"],
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": GOOGLE_DRIVE_SCOPE,
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
        auth_url = f"{auth_uri}?{query}"

        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        try:
            print(f"\nOpen this URL in your browser to authorize ArborMem:\n\n  {auth_url}\n")
            if open_browser:
                try:
                    webbrowser.open(auth_url)
                except Exception:
                    pass
            print(f"Waiting for Google OAuth callback on {redirect_uri} (timeout {int(timeout)}s)...")
            if not done_event.wait(timeout=timeout):
                raise TimeoutError("Timed out waiting for Google OAuth callback.")
        finally:
            server.shutdown()
            server.server_close()

        if "error" in result_box:
            raise RuntimeError(f"OAuth authorization error: {result_box['error']}")
        auth_code = result_box.get("code", "")
        if not auth_code:
            raise RuntimeError("OAuth callback did not return an authorization code.")

        form = urllib.parse.urlencode(
            {
                "code": auth_code,
                "client_id": client_cfg["client_id"],
                "client_secret": client_cfg["client_secret"],
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": code_verifier,
            }
        ).encode("utf-8")

        token_resp = self._http_json(
            token_uri,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=form,
        )
        if not token_resp.get("access_token"):
            raise RuntimeError(f"Failed to obtain access token: {token_resp}")

        expires_in = float(token_resp.get("expires_in", 3600))
        saved = {
            "access_token": token_resp["access_token"],
            "refresh_token": token_resp.get("refresh_token", ""),
            "scope": token_resp.get("scope", GOOGLE_DRIVE_SCOPE),
            "token_type": token_resp.get("token_type", "Bearer"),
            "expires_at": time.time() + expires_in,
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }
        _write_secure_json(self.token_path, saved)
        return {
            "authenticated": True,
            "token_path": str(self.token_path),
            "has_refresh_token": bool(saved["refresh_token"]),
        }

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        token = self._get_access_token()
        headers = {"Authorization": f"Bearer {token}"}
        if extra:
            headers.update(extra)
        return headers

    def ensure_folder(self, folder_name: str) -> str:
        escaped = _escape_drive_query(folder_name)
        q = (
            f"name = '{escaped}' and mimeType = 'application/vnd.google-apps.folder' "
            "and trashed = false"
        )
        params = urllib.parse.urlencode(
            {"q": q, "fields": "files(id,name)", "spaces": "drive", "pageSize": 10}
        )
        data = self._http_json(
            f"{self.config.api_base}/files?{params}",
            headers=self._auth_headers(),
        )
        files = data.get("files") or []
        if files:
            return str(files[0]["id"])

        meta = json.dumps(
            {
                "name": folder_name,
                "mimeType": "application/vnd.google-apps.folder",
            }
        ).encode("utf-8")
        created = self._http_json(
            f"{self.config.api_base}/files?fields=id,name",
            method="POST",
            headers=self._auth_headers({"Content-Type": "application/json; charset=UTF-8"}),
            body=meta,
        )
        return str(created["id"])

    def find_file(self, folder_id: str, file_name: str) -> dict[str, Any] | None:
        escaped = _escape_drive_query(file_name)
        q = f"name = '{escaped}' and '{_escape_drive_query(folder_id)}' in parents and trashed = false"
        params = urllib.parse.urlencode(
            {
                "q": q,
                "fields": "files(id,name,modifiedTime,md5Checksum,size)",
                "orderBy": "modifiedTime desc",
                "spaces": "drive",
                "pageSize": 5,
            }
        )
        data = self._http_json(
            f"{self.config.api_base}/files?{params}",
            headers=self._auth_headers(),
        )
        files = data.get("files") or []
        return files[0] if files else None

    def upload_file(
        self,
        local_path: Path,
        folder_id: str,
        file_name: str,
        file_id: str | None = None,
    ) -> dict[str, Any]:
        boundary = f"arbormem_{uuid.uuid4().hex}"
        metadata: dict[str, Any] = {"name": file_name}
        if not file_id:
            metadata["parents"] = [folder_id]

        meta_bytes = json.dumps(metadata).encode("utf-8")
        file_bytes = local_path.read_bytes()

        body = (
            f"--{boundary}\r\n"
            "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        ).encode("utf-8") + meta_bytes + (
            f"\r\n--{boundary}\r\n"
            "Content-Type: application/x-sqlite3\r\n\r\n"
        ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

        fields = urllib.parse.urlencode(
            {"uploadType": "multipart", "fields": "id,name,modifiedTime,md5Checksum,size"}
        )
        if file_id:
            url = f"{self.config.upload_base}/files/{urllib.parse.quote(file_id)}?{fields}"
            method = "PATCH"
        else:
            url = f"{self.config.upload_base}/files?{fields}"
            method = "POST"

        return self._http_json(
            url,
            method=method,
            headers=self._auth_headers(
                {
                    "Content-Type": f"multipart/related; boundary={boundary}",
                    "Content-Length": str(len(body)),
                }
            ),
            body=body,
        )

    def download_file(self, file_id: str, dest_path: Path) -> Path:
        url = f"{self.config.api_base}/files/{urllib.parse.quote(file_id)}?alt=media"
        req = urllib.request.Request(url, headers=self._auth_headers(), method="GET")
        tmp_path = dest_path.with_name(f".{dest_path.name}.{uuid.uuid4().hex}.download")
        try:
            with self._opener.open(req, timeout=self.config.timeout) as resp:
                with tmp_path.open("wb") as out:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        out.write(chunk)
            os.replace(tmp_path, dest_path)
            return dest_path
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except OSError:
                pass
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise RuntimeError(f"Google Drive download HTTP {exc.code}: {err_body}") from exc
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise


class GoogleDriveSyncManager:
    """
    Two-way automatic Google Drive sync coordinator for a single ArborMem SQLite database.

    - Pulls newer snapshots from Google Drive on startup (when enabled).
    - Debounces background pushes after local writes.
    - Flushes any pending push cleanly on shutdown.
    """

    def __init__(self, db_path: str, config: GDriveSyncConfig) -> None:
        self.db_path = Path(os.path.expanduser(db_path))
        self.config = config
        self.client = GoogleDriveClient(config)
        self.state_path = Path(str(self.db_path) + ".gdrive_sync.json")

        self._sync_lock = threading.Lock()
        self._timer_lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._dirty = False
        self._closed = False
        self._last_error: str | None = None

        if self.config.enabled:
            atexit.register(self.flush)

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_state(self, state: dict[str, Any]) -> None:
        _write_secure_json(self.state_path, state)

    def _resolve_folder_and_file(self, state: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        folder_id = str(state.get("folder_id", "")).strip()
        if not folder_id:
            folder_id = self.client.ensure_folder(self.config.folder_name)
        try:
            remote_file = self.client.find_file(folder_id, self.config.file_name)
        except RuntimeError:
            # Folder may have been deleted remotely; re-ensure it
            folder_id = self.client.ensure_folder(self.config.folder_name)
            remote_file = self.client.find_file(folder_id, self.config.file_name)
        return folder_id, remote_file

    def push(self, force: bool = False) -> dict[str, Any]:
        """Create a consistent SQLite snapshot and upload it to Google Drive."""
        with self._sync_lock:
            if not self.db_path.is_file():
                return {"status": "skipped", "reason": "local_db_missing", "db_path": str(self.db_path)}

            state = self._load_state()
            with tempfile.TemporaryDirectory(prefix="arbormem_push_") as tmp_dir:
                snapshot_path = Path(tmp_dir) / self.config.file_name
                _create_sqlite_snapshot(self.db_path, snapshot_path)
                local_md5 = _file_md5(snapshot_path)

                if (
                    not force
                    and state.get("file_id")
                    and state.get("last_remote_md5") == local_md5
                ):
                    self._dirty = False
                    return {
                        "status": "up_to_date",
                        "action": "push",
                        "file_id": state.get("file_id"),
                        "md5": local_md5,
                    }

                folder_id, remote_file = self._resolve_folder_and_file(state)
                file_id = (remote_file["id"] if remote_file else None) or state.get("file_id")

                try:
                    uploaded = self.client.upload_file(
                        snapshot_path,
                        folder_id=folder_id,
                        file_name=self.config.file_name,
                        file_id=file_id,
                    )
                except RuntimeError as exc:
                    if file_id and "HTTP 404" in str(exc):
                        uploaded = self.client.upload_file(
                            snapshot_path,
                            folder_id=folder_id,
                            file_name=self.config.file_name,
                            file_id=None,
                        )
                    else:
                        self._last_error = str(exc)
                        raise

            now = _utc_now()
            new_state = {
                "folder_id": folder_id,
                "file_id": uploaded.get("id", file_id),
                "file_name": uploaded.get("name", self.config.file_name),
                "last_remote_modified": uploaded.get("modifiedTime", ""),
                "last_remote_md5": uploaded.get("md5Checksum") or local_md5,
                "last_local_sync_mtime": _db_effective_mtime(self.db_path),
                "last_sync_at": now,
                "last_action": "push",
            }
            self._save_state(new_state)
            self._dirty = False
            self._last_error = None
            return {
                "status": "pushed",
                "action": "push",
                "file_id": new_state["file_id"],
                "folder_id": folder_id,
                "modified_time": new_state["last_remote_modified"],
                "md5": new_state["last_remote_md5"],
                "size": int(uploaded.get("size", 0) or 0),
                "synced_at": now,
            }

    def pull(self, force: bool = False) -> dict[str, Any]:
        """Download a newer SQLite snapshot from Google Drive and restore it safely."""
        with self._sync_lock:
            state = self._load_state()
            folder_id, remote_file = self._resolve_folder_and_file(state)
            if not remote_file:
                return {
                    "status": "skipped",
                    "action": "pull",
                    "reason": "remote_not_found",
                    "folder_id": folder_id,
                }

            remote_id = str(remote_file["id"])
            remote_md5 = str(remote_file.get("md5Checksum", ""))
            remote_modified = str(remote_file.get("modifiedTime", ""))
            remote_ts = _parse_iso_timestamp(remote_modified)

            local_exists = self.db_path.is_file() and self.db_path.stat().st_size > 0
            local_mtime = _db_effective_mtime(self.db_path)
            last_sync_mtime = float(state.get("last_local_sync_mtime", 0.0) or 0.0)

            if not force and local_exists:
                if remote_md5 and state.get("last_remote_md5") == remote_md5:
                    return {
                        "status": "up_to_date",
                        "action": "pull",
                        "file_id": remote_id,
                        "modified_time": remote_modified,
                    }

                local_changed_since_sync = local_mtime > (last_sync_mtime + 1.0)
                if local_changed_since_sync and local_mtime >= remote_ts:
                    return {
                        "status": "skipped",
                        "action": "pull",
                        "reason": "local_newer",
                        "file_id": remote_id,
                        "remote_modified": remote_modified,
                    }

                if not local_changed_since_sync and remote_ts <= _parse_iso_timestamp(
                    state.get("last_remote_modified")
                ):
                    return {
                        "status": "up_to_date",
                        "action": "pull",
                        "file_id": remote_id,
                        "modified_time": remote_modified,
                    }

            with tempfile.TemporaryDirectory(prefix="arbormem_pull_") as tmp_dir:
                downloaded = Path(tmp_dir) / self.config.file_name
                self.client.download_file(remote_id, downloaded)
                downloaded_md5 = _file_md5(downloaded)
                _restore_sqlite_snapshot(downloaded, self.db_path)

            now = _utc_now()
            new_state = {
                "folder_id": folder_id,
                "file_id": remote_id,
                "file_name": remote_file.get("name", self.config.file_name),
                "last_remote_modified": remote_modified,
                "last_remote_md5": remote_md5 or downloaded_md5,
                "last_local_sync_mtime": _db_effective_mtime(self.db_path),
                "last_sync_at": now,
                "last_action": "pull",
            }
            self._save_state(new_state)
            self._dirty = False
            self._last_error = None
            return {
                "status": "pulled",
                "action": "pull",
                "file_id": remote_id,
                "folder_id": folder_id,
                "modified_time": remote_modified,
                "md5": new_state["last_remote_md5"],
                "synced_at": now,
            }

    def sync(self, force: bool = False) -> dict[str, Any]:
        """Two-way sync: pull if remote is newer, otherwise push if local is newer or remote is missing."""
        pull_res = self.pull(force=False)
        status = pull_res.get("status")
        reason = pull_res.get("reason")
        if status == "pulled":
            return pull_res
        if reason in ("remote_not_found", "local_newer") or force:
            return self.push(force=force)
        # Remote is up to date relative to last pull; check if local changed since last sync
        state = self._load_state()
        local_mtime = _db_effective_mtime(self.db_path)
        last_sync_mtime = float(state.get("last_local_sync_mtime", 0.0) or 0.0)
        if self.db_path.is_file() and local_mtime > (last_sync_mtime + 0.5):
            return self.push(force=False)
        return {
            "status": "up_to_date",
            "action": "sync",
            "file_id": state.get("file_id"),
            "last_sync_at": state.get("last_sync_at"),
        }

    def sync_on_startup(self) -> dict[str, Any]:
        """Run non-fatal two-way sync on startup when enabled."""
        if not self.config.enabled or not self.config.sync_on_startup:
            return {"status": "disabled"}
        if not self.client.is_authenticated():
            msg = (
                f"Google Drive sync is enabled, but token '{self.client.token_path}' is missing. "
                "Run 'python3 gdrive_sync.py auth' to authenticate."
            )
            self._last_error = msg
            print(f"[arbormem-gdrive] {msg}", file=sys.stderr)
            return {"status": "unauthenticated", "error": msg}
        try:
            return self.sync(force=False)
        except Exception as exc:
            self._last_error = str(exc)
            print(f"[arbormem-gdrive] startup sync warning: {exc}", file=sys.stderr)
            return {"status": "error", "error": str(exc)}

    def schedule_push(self) -> None:
        """Mark database dirty and schedule a debounced background push."""
        if not self.config.enabled or self._closed:
            return
        with self._timer_lock:
            self._dirty = True
            if self._timer is not None:
                self._timer.cancel()
            delay = max(0.0, float(self.config.debounce_seconds))
            timer = threading.Timer(delay, self._background_push)
            timer.daemon = True
            timer.start()
            self._timer = timer

    def _background_push(self) -> None:
        with self._timer_lock:
            self._timer = None
            if not self._dirty:
                return
        try:
            self.push(force=False)
        except Exception as exc:
            self._last_error = str(exc)
            print(f"[arbormem-gdrive] background push warning: {exc}", file=sys.stderr)

    def flush(self) -> dict[str, Any]:
        """Cancel any pending debounce timer and push immediately if dirty."""
        with self._timer_lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            should_push = self._dirty and self.config.enabled
        if not should_push:
            return {"status": "clean"}
        try:
            return self.push(force=False)
        except Exception as exc:
            self._last_error = str(exc)
            print(f"[arbormem-gdrive] flush push warning: {exc}", file=sys.stderr)
            return {"status": "error", "error": str(exc)}

    def close(self) -> None:
        self._closed = True
        try:
            atexit.unregister(self.flush)
        except Exception:
            pass
        self.flush()

    def status(self) -> dict[str, Any]:
        state = self._load_state()
        return {
            "enabled": self.config.enabled,
            "configured": self.client.is_configured(),
            "authenticated": self.client.is_authenticated(),
            "db_path": str(self.db_path),
            "credentials_path": str(self.client.credentials_path),
            "token_path": str(self.client.token_path),
            "folder_name": self.config.folder_name,
            "file_name": self.config.file_name,
            "debounce_seconds": self.config.debounce_seconds,
            "sync_on_startup": self.config.sync_on_startup,
            "pending_push": self._dirty,
            "remote_file_id": state.get("file_id"),
            "remote_modified": state.get("last_remote_modified"),
            "last_sync_at": state.get("last_sync_at"),
            "last_action": state.get("last_action"),
            "last_error": self._last_error,
        }


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ArborMem Google Drive Sync CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", help="Path to ArborMem config.json")
        p.add_argument("--db", help="Path to SQLite database file")
        p.add_argument("--credentials", help="Path to Google OAuth client credentials JSON")
        p.add_argument("--token", help="Path to Google OAuth token JSON")
        p.add_argument("--folder", help="Google Drive folder name (default: ArborMem)")
        p.add_argument("--file-name", help="Google Drive file name (default: memory.db)")

    p_auth = sub.add_parser("auth", help="Authenticate with Google Drive via OAuth 2.0")
    add_common(p_auth)
    p_auth.add_argument("--no-browser", action="store_true", help="Do not auto-open the system browser")
    p_auth.add_argument("--timeout", type=float, default=180.0, help="OAuth callback timeout in seconds")

    p_push = sub.add_parser("push", help="Push a consistent local SQLite snapshot to Google Drive")
    add_common(p_push)
    p_push.add_argument("--force", action="store_true", help="Upload even if MD5 matches last sync")

    p_pull = sub.add_parser("pull", help="Pull the latest SQLite snapshot from Google Drive")
    add_common(p_pull)
    p_pull.add_argument("--force", action="store_true", help="Overwrite local DB even if local appears newer")

    p_sync = sub.add_parser("sync", help="Run two-way sync (pull if remote newer, else push)")
    add_common(p_sync)
    p_sync.add_argument("--force", action="store_true", help="Force push if remote is not newer")

    p_status = sub.add_parser("status", help="Show Google Drive sync status")
    add_common(p_status)

    return parser


def main(argv: list[str] | None = None) -> None:
    from memory_store import MemoryConfig

    args = _build_cli_parser().parse_args(argv)
    mem_cfg = MemoryConfig.load(
        config_path=args.config,
        db_path=args.db,
        gdrive_credentials_path=args.credentials,
        gdrive_token_path=args.token,
        gdrive_folder_name=args.folder,
        gdrive_file_name=args.file_name,
    )
    sync_cfg = GDriveSyncConfig(
        enabled=True if args.command != "status" else mem_cfg.gdrive_sync_enabled,
        credentials_path=mem_cfg.gdrive_credentials_path,
        token_path=mem_cfg.gdrive_token_path,
        folder_name=mem_cfg.gdrive_folder_name,
        file_name=mem_cfg.gdrive_file_name,
        debounce_seconds=mem_cfg.gdrive_debounce_seconds,
        sync_on_startup=mem_cfg.gdrive_sync_on_startup,
        timeout=mem_cfg.gdrive_timeout,
    )
    manager = GoogleDriveSyncManager(db_path=mem_cfg.db_path, config=sync_cfg)

    if args.command == "auth":
        res = manager.client.authenticate_interactive(
            open_browser=not args.no_browser,
            timeout=args.timeout,
        )
    elif args.command == "push":
        res = manager.push(force=args.force)
    elif args.command == "pull":
        res = manager.pull(force=args.force)
    elif args.command == "sync":
        res = manager.sync(force=args.force)
    elif args.command == "status":
        res = manager.status()
    else:
        raise ValueError(f"Unknown command: {args.command}")

    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
