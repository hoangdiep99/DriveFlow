"""Google Drive OAuth 2.0 and API Key authentication manager."""

from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path
from typing import Optional

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from core.config import get_config_dir

SCOPES = ["https://www.googleapis.com/auth/drive"]


class DriveAuthManager:
    """Manages OAuth2 credentials, token refresh, and thread-local Drive API clients."""

    def __init__(self, project_root: Path | None = None) -> None:
        self.config_dir = get_config_dir()
        self.credentials_path = self.config_dir / "credentials.json"
        self.token_path = self.config_dir / "token.json"
        self.project_root = project_root or Path(__file__).resolve().parent.parent
        self._lock = threading.Lock()
        self._thread_local = threading.local()
        self._creds: Optional[Credentials] = None
        self._last_refresh_ts: float = 0.0

        # Auto-adopt credentials.json if bundled in project root
        bundled = self.project_root / "credentials.json"
        if not self.credentials_path.exists() and bundled.exists():
            shutil.copy2(bundled, self.credentials_path)

        self._load_cached_token()

    def _load_cached_token(self) -> None:
        if not self.token_path.exists():
            self._creds = None
            return
        try:
            creds = Credentials.from_authorized_user_file(str(self.token_path), SCOPES)
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
                self._save_token(creds)
            if creds and creds.valid:
                self._creds = creds
            else:
                self._creds = None
        except Exception:
            self._creds = None

    def _save_token(self, creds: Credentials) -> None:
        self.token_path.write_text(creds.to_json(), encoding="utf-8")

    def has_client_secret(self) -> bool:
        return self.credentials_path.exists()

    def is_connected(self) -> bool:
        with self._lock:
            if self._creds is None:
                return False
            if self._creds.expired and self._creds.refresh_token:
                try:
                    self._creds.refresh(Request())
                    self._save_token(self._creds)
                except Exception:
                    self._creds = None
                    return False
            return bool(self._creds and self._creds.valid)

    def import_credentials_file(self, source_path: str) -> None:
        src = Path(source_path)
        if not src.exists():
            raise FileNotFoundError(f"Không tìm thấy file: {source_path}")
        shutil.copy2(src, self.credentials_path)

    def connect_oauth(self) -> dict[str, str]:
        """Run interactive browser OAuth2 login flow."""
        if not self.credentials_path.exists():
            raise FileNotFoundError(
                "Chưa có file credentials.json. Hãy chọn file credentials.json trong mục Tuỳ chọn."
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(self.credentials_path), SCOPES)
        creds = flow.run_local_server(port=0, open_browser=True)
        with self._lock:
            self._creds = creds
            self._save_token(creds)
            self._thread_local = threading.local()
        return self.get_account_info()

    def disconnect(self) -> None:
        with self._lock:
            self._creds = None
            self._thread_local = threading.local()
            if self.token_path.exists():
                self.token_path.unlink(missing_ok=True)

    def get_access_token(self) -> Optional[str]:
        with self._lock:
            if not self._creds:
                return None
            if self._creds.expired and self._creds.refresh_token:
                self._creds.refresh(Request())
                self._save_token(self._creds)
                self._last_refresh_ts = time.monotonic()
            return self._creds.token if self._creds.valid else None

    def force_refresh_token(self) -> Optional[str]:
        """Force-refresh OAuth access token after HTTP 401 (deduplicated across worker threads)."""
        with self._lock:
            if not self._creds or not self._creds.refresh_token:
                return None
            now = time.monotonic()
            if now - self._last_refresh_ts >= 5.0:
                self._creds.refresh(Request())
                self._save_token(self._creds)
                self._last_refresh_ts = now
                self._thread_local = threading.local()
            return self._creds.token if self._creds.valid else None

    def get_service(self, api_key: str = ""):
        """Return a thread-local Google Drive API v3 service instance."""
        if self.is_connected():
            svc = getattr(self._thread_local, "oauth_service", None)
            if svc is None:
                svc = build("drive", "v3", credentials=self._creds, cache_discovery=False)
                self._thread_local.oauth_service = svc
            return svc
        if api_key:
            svc = getattr(self._thread_local, "apikey_service", None)
            if svc is None or getattr(self._thread_local, "apikey_val", None) != api_key:
                svc = build("drive", "v3", developerKey=api_key, cache_discovery=False)
                self._thread_local.apikey_service = svc
                self._thread_local.apikey_val = api_key
            return svc
        return None

    def get_account_info(self) -> dict[str, str]:
        if not self.is_connected():
            return {"connected": "false", "email": "", "name": ""}
        try:
            svc = self.get_service()
            about = svc.about().get(fields="user(displayName,emailAddress)").execute()
            user = about.get("user", {})
            return {
                "connected": "true",
                "email": user.get("emailAddress", ""),
                "name": user.get("displayName", ""),
            }
        except Exception:
            return {"connected": "true", "email": "", "name": ""}
