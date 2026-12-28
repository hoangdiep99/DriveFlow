"""DriveFlow — Cross-platform (Windows & macOS) Google Drive Downloader."""

from __future__ import annotations

import json
import os
import platform
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pyperclip
import pystray
import webview
from PIL import Image
from webview.dom import DOMEventHandler

from core.autostart import is_autostart_enabled, set_autostart
from core.cleaner import DriveCleaner
from core.config import APP_NAME, APP_VERSION, get_local_disk_space, load_settings, save_settings
from core.downloader import DownloadManager
from core.drive_auth import DriveAuthManager
from core.drive_parser import parse_links, parse_single_link
from core.ingest import (
    CardWatcher,
    IngestManager,
    build_job_dest_dir,
    build_job_root_dir,
    eject_drive,
    list_candidate_cards,
    scan_card_source,
)
from core.notifier import WAKE_LOCK, notify_desktop, trigger_power_action
from core.telemetry import is_telemetry_enabled, set_telemetry_enabled, track_event
from core.transfer import CrossAccountTransferManager
from core.updater import (
    check_for_updates,
    cleanup_old_installers,
    download_installer,
    install_macos_update,
    launch_windows_installer,
    record_download_hit,
    relaunch_macos_app,
)
from core.uploader import VIRTUAL_ROOTS, DriveExplorer, UploadManager


def get_resource_base() -> Path:
    """Resolve resource base path both in dev and inside PyInstaller bundle."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


class AppBridge:
    """JavaScript <-> Python API bridge exposed to pywebview (internal attrs prefixed with _)."""

    def __init__(self) -> None:
        self._project_root = get_resource_base()
        self._settings = load_settings()
        self._auth = DriveAuthManager(project_root=self._project_root)
        self._window: webview.Window | None = None
        self._tray: pystray.Icon | None = None
        self._instance_sock: socket.socket | None = None
        self._force_quit = False
        self._updating = False
        self._save_timer: threading.Timer | None = None
        self._save_lock = threading.Lock()
        if getattr(sys, "frozen", False) and platform.system() == "Windows":
            self._settings["auto_start_minimized"] = is_autostart_enabled()
        WAKE_LOCK.set_enabled(bool(self._settings.get("prevent_sleep_while_active", True)))
        self._manager = DownloadManager(
            auth=self._auth,
            on_event=self._emit_to_ui,
            get_api_key=lambda: self._settings.get("api_key", ""),
            max_speed_mbps=float(self._settings.get("max_speed_mbps", 0) or 0),
            custom_workers=int(self._settings.get("custom_workers", 6) or 6),
            reserve_bandwidth_pct=int(self._settings.get("reserve_bandwidth_pct", 20) or 20),
        )
        self._explorer = DriveExplorer(auth=self._auth)
        self._cleaner = DriveCleaner(auth=self._auth, on_event=self._emit_to_ui)
        self._uploader = UploadManager(
            auth=self._auth,
            on_event=self._emit_to_ui,
            max_speed_mbps=float(self._settings.get("max_speed_mbps", 0) or 0),
        )
        self._transfer = CrossAccountTransferManager(
            auth=self._auth,
            on_event=self._emit_to_ui,
        )
        self._ingest = IngestManager(
            on_event=self._emit_to_ui,
            get_settings=lambda: self._settings,
            on_job_done=self._on_ingest_job_done,
        )
        self._card_watcher = CardWatcher(on_card_inserted=self._on_card_inserted)
        self._current_exp_folder_id = "root"
        self._current_exp_folder_name = "My Drive"
        self._os_drop_target: dict[str, str] = {}
        self._notified_update_tag = ""
        self._last_update_check_ts = 0.0
        self._update_check_lock = threading.Lock()
        self._ui_lock = threading.Lock()
        self._ui_cond = threading.Condition(self._ui_lock)
        self._ui_queue: list[tuple[str, Any]] = []
        self._ui_coalesced: dict[str, Any] = {}
        self._ui_coalesce_types = frozenset({"upload_jobs", "download_jobs", "transfer_jobs", "cleaner_state", "ingest_state"})
        self._ui_dispatcher = threading.Thread(target=self._ui_dispatch_loop, daemon=True)
        self._ui_dispatcher.start()

    def _set_window(self, window: webview.Window) -> None:
        self._window = window

    def _set_tray(self, tray: pystray.Icon) -> None:
        self._tray = tray

    def _set_instance_socket(self, sock: socket.socket) -> None:
        self._instance_sock = sock

    def _close_instance_socket(self) -> None:
        if self._instance_sock is not None:
            try:
                self._instance_sock.close()
            except Exception:
                pass
            self._instance_sock = None

    def _ui_dispatch_loop(self) -> None:
        """Async non-blocking dispatcher so worker threads never stall on WebView2 evaluate_js."""
        while True:
            with self._ui_cond:
                while not self._ui_queue and not self._ui_coalesced:
                    if self._force_quit:
                        return
                    self._ui_cond.wait(timeout=1.0)
                coalesced = list(self._ui_coalesced.items())
                self._ui_coalesced.clear()
                queued = self._ui_queue[:]
                self._ui_queue.clear()

            win = self._window
            if not win:
                continue

            # Batch back-to-back explorer_item_added events into one DOM pass
            batched_items: list[Any] = []
            normal_events: list[tuple[str, Any]] = []
            for et, pl in queued:
                if et == "explorer_item_added":
                    batched_items.append(pl)
                else:
                    if batched_items:
                        normal_events.append(
                            ("explorer_item_added", batched_items[0])
                            if len(batched_items) == 1
                            else ("explorer_items_batch", batched_items)
                        )
                        batched_items = []
                    normal_events.append((et, pl))
            if batched_items:
                normal_events.append(
                    ("explorer_item_added", batched_items[0])
                    if len(batched_items) == 1
                    else ("explorer_items_batch", batched_items)
                )

            for et, pl in normal_events + coalesced:
                try:
                    js_payload = json.dumps(pl, ensure_ascii=False)
                    win.evaluate_js(f"window.onBackendEvent({json.dumps(et)}, {js_payload})")
                except Exception:
                    pass

    def _emit_to_ui(self, event_type: str, payload: Any) -> None:
        if event_type == "queue_idle" and payload.get("status") == "done":
            power_mode = self._settings.get("auto_shutdown_mode", "off")
            if power_mode in ("sleep", "shutdown"):
                trigger_power_action(power_mode)
                # Reset to off after triggering once
                self._settings["auto_shutdown_mode"] = "off"
                save_settings(self._settings)

        if not self._window:
            return
        with self._ui_cond:
            if event_type in self._ui_coalesce_types:
                self._ui_coalesced[event_type] = payload
            else:
                self._ui_queue.append((event_type, payload))
            self._ui_cond.notify()

    def _auth_payload(self) -> dict[str, Any]:
        info = self._auth.get_account_info()
        info["has_credentials"] = self._auth.has_client_secret()
        info["accounts"] = self._auth.list_accounts()
        return info

    def resume_interrupted_jobs(self) -> dict[str, int]:
        """Auto-resume download and upload jobs interrupted by unexpected shutdown or power loss."""
        if not self._settings.get("auto_resume_on_startup", True):
            return {"resumed_downloads": 0, "resumed_uploads": 0}
        resumed_dl = 0
        for jid in self._manager.get_interrupted_job_ids():
            if self._manager.resume_job(jid):
                resumed_dl += 1
        resumed_up = 0
        if self._auth.is_connected():
            for jid in self._uploader.get_interrupted_job_ids():
                if self._uploader.resume_job(jid):
                    resumed_up += 1
        return {"resumed_downloads": resumed_dl, "resumed_uploads": resumed_up}

    def get_initial_state(self) -> dict[str, Any]:
        guide_file = self._project_root / "assets" / "huong_dan_dang_nhap.png"
        self._settings["telemetry_enabled"] = is_telemetry_enabled()
        return {
            "app_name": APP_NAME,
            "version": APP_VERSION,
            "settings": self._settings,
            "auth": self._auth_payload(),
            "disk_space": get_local_disk_space(self._settings.get("download_dir", "")),
            "jobs": self._manager.get_all_jobs(),
            "upload_jobs": self._uploader.get_all_jobs(),
            "transfer_jobs": self._transfer.get_all_jobs(),
            "ingest": self._ingest.get_state(),
            "ingest_cards": list_candidate_cards(),
            "logs": self._manager.get_recent_logs(),
            "login_guide_url": guide_file.as_uri() if guide_file.exists() else "",
        }

    def get_disk_space(self, path: str = "") -> dict[str, Any]:
        target = (path or "").strip() or (self._settings.get("download_dir") or "")
        return get_local_disk_space(target)

    def read_clipboard(self) -> str:
        try:
            return pyperclip.paste() or ""
        except Exception:
            return ""

    def _push_recent_dir(self, path: str) -> list[str]:
        recents = [p for p in (self._settings.get("recent_dirs") or []) if p != path]
        recents.insert(0, path)
        self._settings["recent_dirs"] = recents[:6]
        return self._settings["recent_dirs"]

    def choose_download_dir(self) -> dict[str, Any]:
        if not self._window:
            return {"ok": False}
        result = self._window.create_file_dialog(
            webview.FOLDER_DIALOG, directory=self._settings.get("download_dir", "")
        )
        if result and len(result) > 0:
            chosen = result[0]
            self._settings["download_dir"] = chosen
            recents = self._push_recent_dir(chosen)
            save_settings(self._settings)
            return {"ok": True, "path": chosen, "recent_dirs": recents, "disk_space": get_local_disk_space(chosen)}
        return {"ok": False}

    def select_recent_dir(self, path: str) -> dict[str, Any]:
        if not path:
            return {"ok": False}
        self._settings["download_dir"] = path
        recents = self._push_recent_dir(path)
        save_settings(self._settings)
        return {"ok": True, "path": path, "recent_dirs": recents, "disk_space": get_local_disk_space(path)}

    def set_speed_mode(self, mode: str) -> None:
        if mode in ("auto", "standard", "fast", "max", "custom"):
            self._settings["speed_mode"] = mode
            save_settings(self._settings)
            self._manager.set_tuning(
                int(self._settings.get("custom_workers", 6) or 6),
                int(self._settings.get("reserve_bandwidth_pct", 20) if self._settings.get("reserve_bandwidth_pct") is not None else 20),
                speed_mode=mode,
            )

    def set_auto_shutdown(self, mode: str) -> None:
        if mode in ("off", "sleep", "shutdown"):
            self._settings["auto_shutdown_mode"] = mode
            save_settings(self._settings)

    def hide_to_tray(self) -> None:
        self._save_window_geometry()
        if self._window:
            if platform.system() == "Darwin":
                self._window.minimize()
            else:
                self._window.hide()

    def _schedule_save_settings(self) -> None:
        with self._save_lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
            self._save_timer = threading.Timer(0.4, lambda: save_settings(self._settings))
            self._save_timer.daemon = True
            self._save_timer.start()

    def _save_window_geometry(self) -> None:
        if not self._window:
            return
        try:
            w = int(self._window.width)
            h = int(self._window.height)
            x = int(self._window.x)
            y = int(self._window.y)
            if w >= 600 and h >= 450:
                self._settings["window_width"] = w
                self._settings["window_height"] = h
                if x > -2000 and y > -2000:
                    self._settings["window_x"] = x
                    self._settings["window_y"] = y
                save_settings(self._settings)
        except Exception:
            pass

    def save_ui_state(self, patch: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "active_tab",
            "exp_view_mode",
            "exp_sort_by",
            "exp_sort_dir",
            "logs_expanded",
            "upload_panel_height",
            "exp_last_stack",
            "exp_last_account",
            "exp_view_layout",
            "exp_dual_left_account",
            "exp_dual_right_account",
            "exp_dual_view_mode",
        }
        changed = False
        for k, v in (patch or {}).items():
            if k in allowed:
                self._settings[k] = v
                changed = True
        if changed:
            save_settings(self._settings)
        return {"ok": True}

    def save_user_settings(self, new_settings: dict[str, Any]) -> dict[str, Any]:
        self._settings.update(new_settings)
        save_settings(self._settings)
        max_mbps = float(self._settings.get("max_speed_mbps", 0) or 0)
        self._manager.set_speed_limit_mbps(max_mbps)
        self._uploader.set_speed_limit_mbps(max_mbps)
        self._uploader.set_upload_workers(int(self._settings.get("upload_workers", 4) or 4))
        self._manager.set_tuning(
            int(self._settings.get("custom_workers", 6) or 6),
            int(self._settings.get("reserve_bandwidth_pct", 20) if self._settings.get("reserve_bandwidth_pct") is not None else 20),
            speed_mode=self._settings.get("speed_mode", "auto"),
        )
        set_autostart(bool(self._settings.get("auto_start_minimized", False)))
        WAKE_LOCK.set_enabled(bool(self._settings.get("prevent_sleep_while_active", True)))
        if "telemetry_enabled" in new_settings:
            set_telemetry_enabled(bool(self._settings.get("telemetry_enabled", True)))
        return {"ok": True}

    def export_logs(self) -> dict[str, Any]:
        if not self._window:
            return {"ok": False}
        result = self._window.create_file_dialog(
            webview.SAVE_DIALOG,
            save_filename="driveflow_log.txt",
            file_types=("Text files (*.txt)",),
        )
        if result:
            dest = result[0] if isinstance(result, (list, tuple)) else result
            self._manager.export_logs(dest)
            return {"ok": True, "path": dest}
        return {"ok": False}

    def clear_logs(self) -> dict[str, Any]:
        self._manager.clear_logs()
        return {"ok": True}

    def set_os_drop_target(
        self, account_email: str = "", folder_id: str = "", folder_name: str = "", layout: str = "single"
    ) -> dict[str, Any]:
        self._os_drop_target = {
            "account_email": account_email or "",
            "folder_id": folder_id or "",
            "folder_name": folder_name or "",
            "layout": layout or "single",
        }
        return {"ok": True}

    def add_links(self, raw_text: str, account_email: str = "") -> dict[str, Any]:
        targets = parse_links(raw_text)
        if not targets:
            return {"ok": False, "error": "Không tìm thấy link Google Drive hợp lệ."}
        dest = self._settings.get("download_dir") or ""
        if not dest:
            return {"ok": False, "error": "Vui lòng chọn thư mục lưu trước khi tải."}
        self._manager.enqueue(
            targets=targets,
            dest_root=dest,
            speed_mode=self._settings.get("speed_mode", "auto"),
            duplicate_mode=self._settings.get("duplicate_mode", "rename"),
            export_google_docs=bool(self._settings.get("export_google_docs", True)),
            verify_md5=bool(self._settings.get("verify_md5", True)),
            notify_on_done=bool(self._settings.get("notify_on_done", True)),
            account_email=account_email or "",
        )
        return {"ok": True, "count": len(targets)}

    def preview_link(self, raw_text: str) -> dict[str, Any]:
        targets = parse_links(raw_text)
        if not targets:
            return {"ok": False, "error": "Không tìm thấy link Google Drive hợp lệ."}
        dest = self._settings.get("download_dir") or ""
        export_docs = bool(self._settings.get("export_google_docs", True))
        try:
            scans = [
                self._manager.scan_preview(t, dest_root=dest, export_google_docs=export_docs)
                for t in targets
            ]
            if len(scans) == 1:
                p = scans[0]
                p["raw_text"] = raw_text
                p["dest_root"] = dest
                p["sources"] = [
                    {
                        "title": p.get("title", ""),
                        "url": p.get("url", ""),
                        "total_files": p.get("total_files", 0),
                        "total_folders": p.get("total_folders", 0),
                        "total_bytes": p.get("total_bytes", 0),
                    }
                ]
                return {"ok": True, "preview": p}

            merged_ext: dict[str, int] = {}
            merged_ext_bytes: dict[str, int] = {}
            merged_files: list[dict[str, Any]] = []
            sources = []
            total_files = 0
            total_folders = 0
            total_bytes = 0
            for s in scans:
                srcs_title = s.get("title", "")
                sources.append(
                    {
                        "title": srcs_title,
                        "url": s.get("url", ""),
                        "total_files": s.get("total_files", 0),
                        "total_folders": s.get("total_folders", 0),
                        "total_bytes": s.get("total_bytes", 0),
                    }
                )
                total_files += int(s.get("total_files", 0))
                total_folders += int(s.get("total_folders", 0))
                total_bytes += int(s.get("total_bytes", 0))
                for ext, cnt in (s.get("extensions") or {}).items():
                    merged_ext[ext] = merged_ext.get(ext, 0) + cnt
                for ext, b in (s.get("ext_bytes") or {}).items():
                    merged_ext_bytes[ext] = merged_ext_bytes.get(ext, 0) + b
                for f in s.get("files") or []:
                    merged_files.append(
                        {**f, "rel": f"{srcs_title}/{f.get('rel', f.get('name', ''))}"}
                    )

            return {
                "ok": True,
                "preview": {
                    "title": f"{len(scans)} link Google Drive",
                    "url": raw_text,
                    "raw_text": raw_text,
                    "dest_root": dest,
                    "sources": sources,
                    "total_files": total_files,
                    "total_folders": total_folders,
                    "total_bytes": total_bytes,
                    "extensions": merged_ext,
                    "ext_bytes": merged_ext_bytes,
                    "files": merged_files,
                    "disk_space": get_local_disk_space(dest),
                },
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def enqueue_filtered(self, url: str, selected_ids: list[str] | None = None) -> dict[str, Any]:
        targets = parse_links(url)
        if not targets:
            single = parse_single_link(url)
            targets = [single] if single else []
        if not targets:
            return {"ok": False, "error": "Link không hợp lệ."}
        dest = self._settings.get("download_dir") or ""
        if not dest:
            return {"ok": False, "error": "Vui lòng chọn thư mục lưu trước khi tải."}
        self._manager.enqueue(
            targets=targets,
            dest_root=dest,
            speed_mode=self._settings.get("speed_mode", "auto"),
            duplicate_mode=self._settings.get("duplicate_mode", "rename"),
            export_google_docs=bool(self._settings.get("export_google_docs", True)),
            verify_md5=bool(self._settings.get("verify_md5", True)),
            notify_on_done=bool(self._settings.get("notify_on_done", True)),
            selected_ids=set(selected_ids) if selected_ids is not None else None,
        )
        return {"ok": True, "count": len(targets)}

    def get_job_files(self, job_id: str) -> dict[str, Any]:
        return self._manager.get_job_files(job_id)

    def pause_job(self, job_id: str) -> bool:
        return self._manager.pause_job(job_id)

    def resume_job(self, job_id: str) -> bool:
        return self._manager.resume_job(job_id)

    def prioritize_job(self, job_id: str, preempt: bool = False) -> bool:
        return self._manager.prioritize_job(job_id, preempt=bool(preempt))

    def retry_failed(self, job_id: str) -> bool:
        return self._manager.retry_failed(job_id)

    def cancel_job(self, job_id: str) -> bool:
        return self._manager.cancel_job(job_id)

    def remove_job(self, job_id: str) -> None:
        self._manager.remove_job(job_id)

    def clear_completed(self) -> None:
        self._manager.clear_completed()

    def open_folder(self, path: str = "") -> None:
        raw = (path or "").strip() or (self._settings.get("download_dir") or "")
        if not raw:
            return
        target = Path(raw)
        if target.is_file():
            target = target.parent
        while not target.exists() and target.parent != target:
            target = target.parent
        if not target.exists():
            return
        system = platform.system()
        if system == "Windows":
            os.startfile(str(target))
        elif system == "Darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])

    def import_credentials(self) -> dict[str, Any]:
        if not self._window:
            return {"ok": False}
        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG, file_types=("JSON files (*.json)",)
        )
        if result and len(result) > 0:
            self._auth.import_credentials_file(result[0])
            payload = self._auth_payload()
            self._emit_to_ui("auth", payload)
            return {"ok": True, "auth": payload}
        return {"ok": False}

    def connect_oauth(self) -> dict[str, Any]:
        try:
            self._auth.connect_oauth()
            self._cleaner.switch_account(self._auth.get_active_email())
            payload = self._auth_payload()
            self._emit_to_ui("auth", payload)
            self._cleaner.clear_cache()
            self._cleaner.start_scan()
            return {"ok": True, "auth": payload}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def disconnect_oauth(self) -> dict[str, Any]:
        return self.remove_google_account("")

    def list_google_accounts(self) -> dict[str, Any]:
        return {"ok": True, "accounts": self._auth.list_accounts(), "active_email": self._auth.get_active_email()}

    def add_google_account(self) -> dict[str, Any]:
        return self.connect_oauth()

    def switch_google_account(self, email: str) -> dict[str, Any]:
        try:
            self._auth.switch_account(email)
            self._cleaner.cancel_scan()
            self._cleaner.switch_account(self._auth.get_active_email())
            payload = self._auth_payload()
            self._emit_to_ui("auth", payload)
            return {"ok": True, "auth": payload}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def remove_google_account(self, email: str = "") -> dict[str, Any]:
        try:
            self._cleaner.cancel_scan()
            was_active = not email or email.strip().lower() == self._auth.get_active_email()
            self._auth.remove_account(email)
            new_active = self._auth.get_active_email()
            if was_active:
                self._cleaner.switch_account(new_active)
            payload = self._auth_payload()
            self._emit_to_ui("auth", payload)
            return {"ok": True, "auth": payload}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # --- Drive Explorer & Upload API ---
    def explorer_quota(self, account_email: str = "") -> dict[str, Any]:
        try:
            return {"ok": True, "info": self._explorer.get_storage_info(account_email=account_email)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_tree_children(self, folder_id: str = "root", account_email: str = "") -> dict[str, Any]:
        try:
            return {
                "ok": True,
                "folders": self._explorer.list_subfolders(folder_id or "root", account_email=account_email),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_list(self, folder_id: str = "root", search_query: str = "", account_email: str = "") -> dict[str, Any]:
        try:
            target = parse_single_link(folder_id) if "drive.google.com" in folder_id else None
            fid = target.item_id if target else (folder_id or "root")
            data = self._explorer.list_folder(fid, search_query, account_email=account_email)
            if not account_email or account_email == self._auth.get_active_email():
                self._current_exp_folder_id = data["folder_id"]
                self._current_exp_folder_name = data["folder_name"]
                if (self._os_drop_target or {}).get("layout", "single") == "single":
                    self._os_drop_target = {
                        "account_email": account_email or self._auth.get_active_email() or "",
                        "folder_id": data["folder_id"] or "root",
                        "folder_name": data["folder_name"] or "My Drive",
                        "layout": "single",
                    }
            return {"ok": True, "data": data}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_search_cached(self, query: str = "") -> dict[str, Any]:
        try:
            res = self._cleaner.search_cached_items(query)
            return {"ok": True, "data": res}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_upload_paths(
        self,
        paths: list[str],
        folder_id: str = "",
        folder_name: str = "",
        account_email: str = "",
        ignore_quota: bool = False,
    ) -> dict[str, Any]:
        target_id = folder_id or self._current_exp_folder_id or "root"
        if target_id in VIRTUAL_ROOTS:
            return {
                "ok": False,
                "error": "Vui lòng mở một thư mục cụ thể (Drive của tôi / Shared Drive) trước khi tải lên.",
            }
        raw_paths = [p for p in (paths or []) if p]
        if not raw_paths:
            return {"ok": False, "error": "Không tìm thấy file hoặc thư mục hợp lệ để tải lên."}

        target_name = folder_name or self._current_exp_folder_name or "My Drive"
        mode = str(self._settings.get("upload_conflict_mode", "ask") or "ask")
        workers = int(self._settings.get("upload_workers", 4) or 4)
        notify = bool(self._settings.get("notify_on_done", True))

        def _prepare_and_dispatch() -> None:
            # Feedback ngay trong khi backend chuẩn bị (validate đường dẫn, check dung lượng Drive, quét trùng tên...)
            self._emit_to_ui(
                "explorer_op",
                {"busy": True, "message": f"📤 Chuẩn bị tải {len(raw_paths)} mục lên \"{target_name}\"..."},
            )
            valid = [p for p in raw_paths if Path(p).exists()]
            if not valid:
                self._emit_to_ui("explorer_op", {"busy": False})
                self._emit_to_ui(
                    "log",
                    {"ts": time.strftime("%H:%M:%S"), "level": "warn", "message": "Không tìm thấy file hoặc thư mục hợp lệ để tải lên."},
                )
                return

            if not ignore_quota:
                quota = self._explorer.check_upload_quota(valid, account_email=account_email or "")
                if not quota.get("enough", True):
                    self._emit_to_ui("explorer_op", {"busy": False})
                    self._emit_to_ui(
                        "upload_quota_warning",
                        {
                            "paths": valid,
                            "target_folder_id": target_id,
                            "target_folder_name": target_name,
                            "account_email": account_email or quota.get("account_email") or "",
                            **quota,
                        },
                    )
                    return

            if mode != "ask":
                self._emit_to_ui("explorer_op", {"busy": False})
                self._uploader.enqueue(
                    local_paths=valid,
                    target_folder_id=target_id,
                    target_folder_name=target_name,
                    upload_workers=workers,
                    conflict_mode=mode,
                    notify_on_done=notify,
                    account_email=account_email or "",
                )
                return

            self._emit_to_ui(
                "explorer_op",
                {"busy": True, "message": "🔍 Đang kiểm tra trùng tên trên Google Drive..."},
            )
            try:
                res = self._uploader.check_conflicts(valid, target_id, account_email=account_email or "")
            finally:
                self._emit_to_ui("explorer_op", {"busy": False})

            if res.get("ok") and int(res.get("conflict_count") or 0) > 0:
                self._emit_to_ui(
                    "upload_conflict_prompt",
                    {
                        "paths": valid,
                        "target_folder_id": target_id,
                        "target_folder_name": target_name,
                        "account_email": account_email or "",
                        **res,
                    },
                )
            else:
                self._uploader.enqueue(
                    local_paths=valid,
                    target_folder_id=target_id,
                    target_folder_name=target_name,
                    upload_workers=workers,
                    conflict_mode="skip_same",
                    notify_on_done=notify,
                    account_email=account_email or "",
                )

        threading.Thread(target=_prepare_and_dispatch, daemon=True).start()
        return {"ok": True, "count": len(raw_paths), "async": True}

    def upload_confirm_quota(
        self,
        paths: list[str],
        target_folder_id: str,
        target_folder_name: str,
        account_email: str = "",
    ) -> dict[str, Any]:
        return self.explorer_upload_paths(
            paths,
            folder_id=target_folder_id or "root",
            folder_name=target_folder_name or "My Drive",
            account_email=account_email or "",
            ignore_quota=True,
        )

    def upload_confirm_conflict(
        self,
        paths: list[str],
        target_folder_id: str,
        target_folder_name: str,
        choice: str,
        remember: bool = False,
        account_email: str = "",
    ) -> dict[str, Any]:
        valid_choices = ("overwrite", "skip_all", "skip_same", "keep_both")
        chosen = choice if choice in valid_choices else "skip_all"
        raw_paths = [p for p in (paths or []) if p]
        if not raw_paths:
            return {"ok": False, "error": "Không tìm thấy file hoặc thư mục hợp lệ để tải lên."}
        if remember:
            self._settings["upload_conflict_mode"] = chosen
            save_settings(self._settings)

        workers = int(self._settings.get("upload_workers", 4) or 4)
        notify = bool(self._settings.get("notify_on_done", True))

        def _enqueue_confirmed() -> None:
            valid = [p for p in raw_paths if Path(p).exists()]
            if not valid:
                return
            self._uploader.enqueue(
                local_paths=valid,
                target_folder_id=target_folder_id or "root",
                target_folder_name=target_folder_name or "My Drive",
                upload_workers=workers,
                conflict_mode=chosen,
                notify_on_done=notify,
                account_email=account_email or "",
            )

        threading.Thread(target=_enqueue_confirmed, daemon=True).start()
        return {"ok": True, "choice": chosen, "remembered": bool(remember), "async": True}

    def explorer_mkdir(self, parent_id: str, name: str, account_email: str = "") -> dict[str, Any]:
        try:
            if not name.strip():
                return {"ok": False, "error": "Tên thư mục không được trống."}
            pid = parent_id or "root"
            created = self._explorer.create_folder(pid, name.strip(), account_email=account_email)
            if not account_email or account_email == self._auth.get_active_email():
                self._cleaner.sync_cache_add_folder(created, pid)
            folder_item = {
                "id": created["id"],
                "name": created.get("name", name.strip()),
                "mimeType": created.get("mimeType", "application/vnd.google-apps.folder"),
                "is_folder": True,
                "size": 0,
                "modifiedTime": (created.get("modifiedTime") or "")[:16].replace("T", " "),
                "webViewLink": created.get("webViewLink") or f"https://drive.google.com/drive/folders/{created['id']}",
                "shared": False,
                "thumbnailLink": "",
                "hasThumbnail": False,
            }
            return {"ok": True, "folder": folder_item}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_share(self, file_id: str, account_email: str = "", role: str = "reader") -> dict[str, Any]:
        try:
            target_role = "writer" if role == "writer" else "reader"
            link = self._explorer.get_or_create_share_link(
                file_id, account_email=account_email, role=target_role
            )
            pyperclip.copy(link)
            return {"ok": True, "link": link, "role": target_role}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_unshare(self, file_id: str, account_email: str = "") -> dict[str, Any]:
        try:
            removed = self._explorer.revoke_share_link(file_id, account_email=account_email)
            return {"ok": True, "removed": removed}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def copy_text(self, text: str) -> dict[str, Any]:
        try:
            pyperclip.copy(str(text or ""))
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_rename(self, file_id: str, new_name: str, account_email: str = "") -> dict[str, Any]:
        try:
            self._explorer.rename_item(file_id, new_name, account_email=account_email)
            if not account_email or account_email == self._auth.get_active_email():
                self._cleaner.sync_cache_rename(file_id, new_name.strip())
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_trash(self, file_id: str, account_email: str = "") -> dict[str, Any]:
        try:
            self._explorer.trash_item(file_id, account_email=account_email)
            if not account_email or account_email == self._auth.get_active_email():
                self._cleaner.sync_cache_trash([file_id])
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_trash_many(self, file_ids: list[str], account_email: str = "") -> dict[str, Any]:
        ids = [x for x in (file_ids or []) if x]
        if not ids:
            return {"ok": False}

        def _run() -> None:
            self._emit_to_ui("explorer_op", {"busy": True, "message": f"Đang xoá {len(ids)} mục..."})
            err_msg = ""
            trashed_ok: list[str] = []
            for idx, fid in enumerate(ids, 1):
                try:
                    self._explorer.trash_item(fid, account_email=account_email)
                    trashed_ok.append(fid)
                    if len(ids) > 1:
                        self._emit_to_ui(
                            "explorer_op",
                            {"busy": True, "message": f"Đang xoá {idx}/{len(ids)} mục..."},
                        )
                except Exception as exc:
                    err_msg = str(exc)
            if trashed_ok and (not account_email or account_email == self._auth.get_active_email()):
                self._cleaner.sync_cache_trash(trashed_ok)
            self._emit_to_ui(
                "explorer_op",
                {"busy": False, "done": True, "refresh": True, "error": err_msg, "account_email": account_email},
            )

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "async": True}

    def explorer_paste_drive_items(
        self,
        mode: str,
        item_ids: list[str],
        target_folder_id: str,
        target_folder_name: str = "",
        account_email: str = "",
        items_hint: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        ids = [x for x in (item_ids or []) if x]
        if not ids:
            return {"ok": False}

        target_id = target_folder_id or "root"
        email = account_email or self._auth.get_active_email() or ""

        if mode != "cut":
            dst_name = target_folder_name or (
                "My Drive" if target_id == "root" else (self._current_exp_folder_name or "Thư mục đích")
            )
            hint_by_id = {
                str(it.get("id")): it
                for it in (items_hint or [])
                if isinstance(it, dict) and it.get("id")
            }

            def _enqueue_copy() -> None:
                try:
                    missing_ids = [fid for fid in ids if fid not in hint_by_id]
                    if missing_ids:
                        def _fetch_meta(fid: str) -> tuple[str, dict[str, Any] | None]:
                            try:
                                svc = self._explorer._require_service(email)
                                m = (
                                    svc.files()
                                    .get(fileId=fid, fields="id,name,mimeType,size", supportsAllDrives=True)
                                    .execute()
                                )
                                return fid, m
                            except Exception:
                                return fid, None

                        with ThreadPoolExecutor(max_workers=min(12, len(missing_ids))) as pool:
                            for fid, meta in pool.map(_fetch_meta, missing_ids):
                                if meta:
                                    hint_by_id[fid] = {
                                        "id": meta["id"],
                                        "name": meta.get("name") or fid,
                                        "mimeType": meta.get("mimeType") or "application/octet-stream",
                                        "is_folder": meta.get("mimeType") == "application/vnd.google-apps.folder",
                                        "size": int(meta.get("size") or 0),
                                    }

                    items_for_transfer: list[dict[str, Any]] = []
                    for fid in ids:
                        h = hint_by_id.get(fid)
                        if h:
                            items_for_transfer.append(
                                {
                                    "id": h["id"],
                                    "name": h.get("name") or h["id"],
                                    "mimeType": h.get("mimeType") or "application/octet-stream",
                                    "is_folder": bool(
                                        h.get("is_folder")
                                        or h.get("mimeType") == "application/vnd.google-apps.folder"
                                    ),
                                    "size": int(h.get("size") or 0),
                                }
                            )
                    if not items_for_transfer:
                        self._emit_to_ui(
                            "log",
                            {"ts": time.strftime("%H:%M:%S"), "level": "error", "message": "Không tìm thấy dữ liệu nguồn để sao chép."},
                        )
                        return

                    self._transfer.enqueue(
                        src_email=email,
                        dst_email=email,
                        items=items_for_transfer,
                        dst_folder_id=target_id,
                        dst_folder_name=dst_name,
                        mode="copy",
                        conflict_mode="rename",
                        notify_on_done=bool(self._settings.get("notify_on_done", True)),
                    )
                except Exception as exc:
                    self._emit_to_ui(
                        "log",
                        {"ts": time.strftime("%H:%M:%S"), "level": "error", "message": f"Lỗi sao chép: {exc}"},
                    )

            threading.Thread(target=_enqueue_copy, daemon=True).start()
            return {"ok": True, "async": True, "queued_transfer": True}

        def _run_cut() -> None:
            self._emit_to_ui("explorer_op", {"busy": True, "message": f"Đang di chuyển {len(ids)} mục..."})
            err_msg = ""
            moved_ok: list[str] = []
            moved_lock = threading.Lock()

            def _move_one(fid: str) -> None:
                self._explorer.move_item(fid, target_id, account_email=email)
                with moved_lock:
                    moved_ok.append(fid)

            with ThreadPoolExecutor(max_workers=min(16, len(ids))) as pool:
                futs = [pool.submit(_move_one, fid) for fid in ids]
                done_cnt = 0
                for fut in futs:
                    try:
                        fut.result()
                    except Exception as exc:
                        err_msg = str(exc)
                    done_cnt += 1
                    if len(ids) > 1 and (done_cnt == len(ids) or done_cnt % 10 == 0):
                        self._emit_to_ui(
                            "explorer_op",
                            {"busy": True, "message": f"Đang di chuyển {done_cnt}/{len(ids)} mục..."},
                        )

            if moved_ok and (not account_email or account_email == self._auth.get_active_email()):
                self._cleaner.sync_cache_move(moved_ok, target_id)
            self._emit_to_ui(
                "explorer_op",
                {"busy": False, "done": True, "refresh": True, "error": err_msg, "account_email": email},
            )

        threading.Thread(target=_run_cut, daemon=True).start()
        return {"ok": True, "async": True}

    def explorer_paste_os_files(self, folder_id: str = "", folder_name: str = "") -> dict[str, Any]:
        """Read copied files/folders from Windows Explorer (CF_HDROP) or macOS Finder (NSPasteboard) and upload them."""
        system = platform.system()
        if system == "Darwin":
            try:
                from AppKit import NSFilenamesPboardType, NSPasteboard

                pb = NSPasteboard.generalPasteboard()
                paths = pb.propertyListForType_(NSFilenamesPboardType)
                if paths:
                    return self.explorer_upload_paths(list(paths), folder_id, folder_name)
                return {"ok": False, "error": "Clipboard không có file/thư mục."}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        if system != "Windows":
            return {"ok": False, "error": "Chưa có mục nào để dán."}
        try:
            import win32clipboard
            import win32con

            win32clipboard.OpenClipboard()
            try:
                if not win32clipboard.IsClipboardFormatAvailable(win32con.CF_HDROP):
                    return {"ok": False, "error": "Clipboard không có file/thư mục."}
                paths = list(win32clipboard.GetClipboardData(win32con.CF_HDROP))
            finally:
                win32clipboard.CloseClipboard()
            if paths:
                return self.explorer_upload_paths(paths, folder_id, folder_name)
            return {"ok": False}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_download_item(self, item_id: str, account_email: str = "") -> dict[str, Any]:
        return self.add_links(item_id, account_email=account_email)

    def explorer_download_items(self, item_ids: list[str], account_email: str = "") -> dict[str, Any]:
        cleaned = [str(i).strip() for i in (item_ids or []) if str(i).strip()]
        if not cleaned:
            return {"ok": False, "error": "Chưa chọn mục nào để tải xuống."}
        return self.add_links("\n".join(cleaned), account_email=account_email)

    def perform_update_check(
        self, prefer_r2_only: bool = False, notify_toast: bool = True
    ) -> dict[str, Any]:
        with self._update_check_lock:
            self._last_update_check_ts = time.monotonic()
            info = check_for_updates(APP_VERSION, prefer_r2_only=prefer_r2_only)
            if info.get("has_update") and not self._updating:
                self._emit_to_ui("update_available", info)
                tag = info.get("tag") or ""
                if notify_toast and tag and tag != self._notified_update_tag:
                    self._notified_update_tag = tag
                    notify_desktop(
                        f"DriveFlow đã có bản mới v{info.get('latest_version', '')}",
                        "Mở DriveFlow và bấm Cập nhật ngay để nâng cấp.",
                    )
            return info

    def check_updates(self) -> dict[str, Any]:
        return self.perform_update_check(prefer_r2_only=False, notify_toast=False)

    def check_updates_quiet(self) -> dict[str, Any]:
        if self._updating or (time.monotonic() - self._last_update_check_ts < 45.0):
            return {"ok": True, "skipped": True}
        threading.Thread(
            target=lambda: self.perform_update_check(prefer_r2_only=True, notify_toast=True),
            daemon=True,
        ).start()
        return {"ok": True, "started": True}

    def get_active_transfers_count(self) -> int:
        dl_active = sum(
            1
            for j in self._manager.get_all_jobs()
            if j.get("status") in ("queued", "scanning", "downloading")
        )
        up_active = sum(
            1
            for j in self._uploader.get_all_jobs()
            if j.get("status") in ("queued", "preparing", "uploading")
        )
        return dl_active + up_active

    def start_auto_update(
        self, download_url: str, version: str = "", fallback_url: str = ""
    ) -> dict[str, Any]:
        if not download_url and not fallback_url:
            return {"ok": False, "error": "Không tìm thấy link tải bản cập nhật."}

        target_url = download_url or fallback_url
        is_macos_dmg = platform.system() == "Darwin" and target_url.lower().endswith(".dmg")
        # Non-auto-installable assets (or Windows browser fallback): open the URL in a browser
        if not is_macos_dmg and (
            platform.system() != "Windows" or not target_url.lower().endswith("-setup.exe")
        ):
            open_url = target_url
            if download_url and fallback_url and download_url != fallback_url:
                try:
                    import requests as _req

                    hr = _req.head(download_url, allow_redirects=True, timeout=3)
                    if not hr.ok:
                        open_url = fallback_url
                except Exception:
                    open_url = fallback_url
            threading.Thread(
                target=record_download_hit, args=(open_url,), daemon=True
            ).start()
            self.open_external_url(open_url)
            return {"ok": True, "mode": "browser"}

        if self._updating:
            return {"ok": False, "error": "Đang tải bản cập nhật, vui lòng chờ..."}
        self._updating = True

        def _worker() -> None:
            try:
                self._emit_to_ui(
                    "update_progress",
                    {"stage": "downloading", "percent": 0, "downloaded": 0, "total": 0, "version": version},
                )

                speed_state = [time.monotonic(), 0, 0.0, time.monotonic()]
                status_msg = [""]

                def _on_status(msg: str) -> None:
                    status_msg[0] = msg
                    low = msg.lower()
                    if "chuyển" in low or "kiểm tra" in low or "cài" in low or "quyền" in low:
                        self._emit_to_ui(
                            "update_progress",
                            {"stage": "switching", "message": msg, "version": version},
                        )

                def _on_prog(done: int, total: int) -> None:
                    now = time.monotonic()
                    if done < speed_state[1]:
                        speed_state[0] = now
                        speed_state[1] = done
                        speed_state[2] = 0.0
                        speed_state[3] = now
                    dt = now - speed_state[0]
                    delta = max(0, done - speed_state[1])
                    if delta > 0:
                        speed_state[3] = now
                        if dt >= 0.4:
                            inst = delta / dt
                            speed_state[2] = (
                                inst if speed_state[2] <= 0 else (0.4 * inst + 0.6 * speed_state[2])
                            )
                            speed_state[0] = now
                            speed_state[1] = done
                    elif now - speed_state[3] >= 2.0:
                        speed_state[2] = 0.0
                    pct = round((done / total) * 100, 1) if total > 0 else 0
                    self._emit_to_ui(
                        "update_progress",
                        {
                            "stage": "downloading",
                            "percent": min(100, pct),
                            "downloaded": done,
                            "total": total,
                            "speed_bps": speed_state[2],
                            "source": status_msg[0],
                            "version": version,
                        },
                    )

                installer_path = download_installer(
                    target_url,
                    version=version,
                    on_progress=_on_prog,
                    fallback_url=fallback_url,
                    on_status=_on_status,
                )
                record_download_hit(target_url, timeout=2.0)
                self._emit_to_ui(
                    "update_progress",
                    {"stage": "installing", "percent": 100, "version": version},
                )
                if platform.system() == "Darwin" and str(installer_path).lower().endswith(".dmg"):
                    new_app = install_macos_update(installer_path, on_status=_on_status)
                    self._manager.flush_history()
                    self._uploader.flush_history()
                    self._save_window_geometry()
                    self._close_instance_socket()
                    self._force_quit = True
                    if self._tray:
                        try:
                            self._tray.stop()
                        except Exception:
                            pass
                    if self._window:
                        try:
                            self._window.destroy()
                        except Exception:
                            pass
                    relaunch_macos_app(new_app)
                    os._exit(0)
                self._manager.flush_history()
                self._uploader.flush_history()
                self._save_window_geometry()
                self._close_instance_socket()
                autostart_on = bool(self._settings.get("auto_start_minimized", True))
                launch_windows_installer(installer_path, autostart_enabled=autostart_on)
                time.sleep(0.45)
                self._force_quit = True
                if self._tray:
                    try:
                        self._tray.stop()
                    except Exception:
                        pass
                if self._window:
                    try:
                        self._window.destroy()
                    except Exception:
                        pass
                os._exit(0)
            except Exception as exc:
                self._updating = False
                self._emit_to_ui(
                    "update_progress",
                    {"stage": "error", "error": str(exc), "version": version},
                )

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "mode": "auto"}

    def open_external_url(self, url: str) -> None:
        if url and url.startswith(("https://", "http://")):
            webbrowser.open(url)

    def explorer_restore_many(self, file_ids: list[str]) -> dict[str, Any]:
        ids = [x for x in (file_ids or []) if x]
        if not ids:
            return {"ok": False}

        def _run() -> None:
            self._emit_to_ui("explorer_op", {"busy": True, "message": f"Đang khôi phục {len(ids)} mục..."})
            err_msg = ""
            for idx, fid in enumerate(ids, 1):
                try:
                    self._explorer.restore_item(fid)
                    if len(ids) > 1:
                        self._emit_to_ui(
                            "explorer_op",
                            {"busy": True, "message": f"Đang khôi phục {idx}/{len(ids)} mục..."},
                        )
                except Exception as exc:
                    err_msg = str(exc)
            self._emit_to_ui(
                "explorer_op",
                {"busy": False, "done": True, "refresh": True, "error": err_msg},
            )

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "async": True}

    def explorer_delete_permanent_many(self, file_ids: list[str]) -> dict[str, Any]:
        ids = [x for x in (file_ids or []) if x]
        if not ids:
            return {"ok": False}

        def _run() -> None:
            self._emit_to_ui("explorer_op", {"busy": True, "message": f"Đang xoá vĩnh viễn {len(ids)} mục..."})
            err_msg = ""
            for idx, fid in enumerate(ids, 1):
                try:
                    self._explorer.delete_permanently(fid)
                    if len(ids) > 1:
                        self._emit_to_ui(
                            "explorer_op",
                            {"busy": True, "message": f"Đang xoá vĩnh viễn {idx}/{len(ids)} mục..."},
                        )
                except Exception as exc:
                    err_msg = str(exc)
            self._emit_to_ui(
                "explorer_op",
                {"busy": False, "done": True, "refresh": True, "error": err_msg},
            )

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "async": True}

    def explorer_empty_trash(self) -> dict[str, Any]:
        def _run() -> None:
            self._emit_to_ui("explorer_op", {"busy": True, "message": "Đang dọn sạch thùng rác..."})
            err_msg = ""
            try:
                self._explorer.empty_trash()
            except Exception as exc:
                err_msg = str(exc)
            self._emit_to_ui(
                "explorer_op",
                {"busy": False, "done": True, "refresh": True, "error": err_msg},
            )

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "async": True}

    def upload_pick_files(self, folder_id: str, folder_name: str, account_email: str = "") -> dict[str, Any]:
        if not self._window:
            return {"ok": False}
        if (folder_id or "root") in VIRTUAL_ROOTS:
            return {"ok": False, "error": "Vui lòng mở một thư mục cụ thể (ví dụ trong Drive của tôi hoặc Shared Drive) trước khi tải lên."}
        result = self._window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=True)
        if not result:
            return {"ok": False}
        return self.explorer_upload_paths(list(result), folder_id, folder_name, account_email=account_email)

    def upload_pick_folder(self, folder_id: str, folder_name: str, account_email: str = "") -> dict[str, Any]:
        if not self._window:
            return {"ok": False}
        if (folder_id or "root") in VIRTUAL_ROOTS:
            return {"ok": False, "error": "Vui lòng mở một thư mục cụ thể (ví dụ trong Drive của tôi hoặc Shared Drive) trước khi tải lên."}
        result = self._window.create_file_dialog(webview.FOLDER_DIALOG)
        if not result:
            return {"ok": False}
        return self.explorer_upload_paths(list(result), folder_id, folder_name, account_email=account_email)

    def upload_pause(self, job_id: str) -> bool:
        return self._uploader.pause_job(job_id)

    def upload_resume(self, job_id: str) -> bool:
        return self._uploader.resume_job(job_id)

    def upload_prioritize(self, job_id: str, preempt: bool = False) -> bool:
        return self._uploader.prioritize_job(job_id, preempt=bool(preempt))

    def upload_set_auto_share(self, job_id: str, enabled: bool) -> bool:
        return self._uploader.set_auto_share(job_id, bool(enabled))

    def upload_cancel(self, job_id: str) -> bool:
        return self._uploader.cancel_job(job_id)

    def upload_remove(self, job_id: str) -> None:
        self._uploader.remove_job(job_id)

    def upload_clear_completed(self) -> None:
        self._uploader.clear_completed()

    def upload_get_job_files(self, job_id: str) -> dict[str, Any]:
        return self._uploader.get_job_files(job_id)

    # --- Cross-Account Drive Transfer API ---
    def transfer_start(
        self,
        src_email: str,
        dst_email: str,
        items: list[dict[str, Any]],
        dst_folder_id: str = "root",
        dst_folder_name: str = "My Drive",
        mode: str = "copy",
        conflict_mode: str = "skip",
    ) -> dict[str, Any]:
        if not src_email or not dst_email:
            return {"ok": False, "error": "Vui lòng chọn đầy đủ tài khoản nguồn và tài khoản đích."}
        if not items:
            return {"ok": False, "error": "Chưa chọn file hoặc thư mục nào để chuyển."}
        if (dst_folder_id or "root") in VIRTUAL_ROOTS:
            return {"ok": False, "error": "Vui lòng chọn thư mục đích hợp lệ (Drive của tôi hoặc Shared Drive)."}
        job = self._transfer.enqueue(
            src_email=src_email,
            dst_email=dst_email,
            items=items,
            dst_folder_id=dst_folder_id or "root",
            dst_folder_name=dst_folder_name or "My Drive",
            mode=mode,
            conflict_mode=conflict_mode,
            notify_on_done=bool(self._settings.get("notify_on_done", True)),
        )
        return {"ok": True, "job": job}

    def transfer_pause(self, job_id: str) -> bool:
        return self._transfer.pause_job(job_id)

    def transfer_resume(self, job_id: str) -> bool:
        return self._transfer.resume_job(job_id)

    def transfer_prioritize(self, job_id: str, preempt: bool = False) -> bool:
        return self._transfer.prioritize_job(job_id, preempt=bool(preempt))

    def transfer_retry_failed(self, job_id: str) -> bool:
        return self._transfer.retry_failed(job_id)

    def transfer_get_job_files(self, job_id: str) -> dict[str, Any]:
        return self._transfer.get_job_files(job_id)

    def transfer_cancel(self, job_id: str) -> bool:
        return self._transfer.cancel_job(job_id)

    def transfer_clear_completed(self) -> None:
        self._transfer.clear_completed()

    # --- Storage Cleaner API ---
    def cleaner_get_cached(self) -> dict[str, Any]:
        return {
            "ok": True,
            "result": self._cleaner.get_last_result(),
            "scanning": self._cleaner.is_scanning(),
            "has_delta": self._cleaner.has_delta_token(),
        }

    def cleaner_ensure_initial_scan(self) -> dict[str, Any]:
        if not self._auth.get_access_token():
            return {"ok": False, "started": False}
        if self._cleaner.get_last_result() is not None:
            return {"ok": True, "started": False, "cached": True}
        if self._cleaner.is_scanning():
            return {"ok": True, "started": False, "scanning": True}
        res = self._cleaner.start_scan()
        return {"ok": bool(res.get("ok")), "started": bool(res.get("ok"))}

    def cleaner_start_scan(self, force_full: bool = False) -> dict[str, Any]:
        return self._cleaner.start_scan(force_full=bool(force_full))

    def cleaner_cancel_scan(self) -> dict[str, Any]:
        self._cleaner.cancel_scan()
        return {"ok": True}

    def cleaner_trash_files(self, file_ids: list[str]) -> dict[str, Any]:
        return self._cleaner.trash_files(file_ids)

    def cleaner_empty_trash(self) -> dict[str, Any]:
        return self._cleaner.empty_trash()

    # --- Memory Card Ingest API ---
    def _bring_window_to_front(self) -> None:
        win = self._window
        if not win:
            return
        try:
            win.show()
            win.restore()
        except Exception:
            pass

    def _on_card_inserted(self, card: dict[str, Any]) -> None:
        if self._force_quit or not card or not card.get("root"):
            return
        root = str(card["root"])
        profiles = self._settings.get("ingest_camera_profiles") or {}
        scan = scan_card_source(root, camera_profiles=profiles)
        if not scan.get("ok") or int(scan.get("total_files") or 0) == 0:
            return
        self._emit_to_ui(
            "log",
            {
                "ts": time.strftime("%H:%M:%S"),
                "level": "info",
                "message": f"[Thẻ nhớ] Phát hiện {card.get('label', root)}: {scan['total_files']} file ({scan['total_bytes_text']}).",
            },
        )
        if self._settings.get("auto_open_on_card_insert", True):
            self._bring_window_to_front()
            self._emit_to_ui("card_inserted", {"card": card, "scan": scan, "cards": list_candidate_cards()})

    def ingest_detect_cards(self) -> dict[str, Any]:
        cards = list_candidate_cards()
        return {"ok": True, "cards": cards}

    def ingest_choose_dir(self, kind: str = "primary") -> dict[str, Any]:
        if not self._window:
            return {"ok": False}
        key_map = {
            "primary": "ingest_primary_dir",
            "backup": "ingest_backup_dir",
        }
        initial = (
            self._settings.get(key_map[kind], "")
            if kind in key_map
            else ""
        ) or ""
        result = self._window.create_file_dialog(webview.FOLDER_DIALOG, directory=initial)
        if result and len(result) > 0:
            chosen = result[0]
            if kind in key_map:
                self._settings[key_map[kind]] = chosen
                save_settings(self._settings)
            return {"ok": True, "path": chosen, "disk_space": get_local_disk_space(chosen)}
        return {"ok": False}

    def ingest_scan_source(self, source_path: str) -> dict[str, Any]:
        profiles = self._settings.get("ingest_camera_profiles") or {}
        return scan_card_source(source_path, camera_profiles=profiles)

    def ingest_preview_dest(self, params: dict[str, Any]) -> dict[str, Any]:
        p_root = str(params.get("primary_root") or self._settings.get("ingest_primary_dir") or "")
        b_root = str(params.get("backup_root") or self._settings.get("ingest_backup_dir") or "")
        en_bkp = bool(params.get("enable_backup", False)) and bool(b_root)
        shoot_date = str(params.get("shoot_date") or "")
        client_name = str(params.get("client_name") or "")
        en_job = bool(params.get("enable_job_type", False))
        job_type = str(params.get("job_type") or "")
        multi_cam = bool(params.get("multi_cam", False))
        photographer = str(params.get("photographer") or "")
        camera_model = str(params.get("camera_model") or "")
        primary_job = build_job_dest_dir(
            p_root, shoot_date, client_name, en_job, job_type, multi_cam, photographer, camera_model
        )
        backup_job = (
            build_job_dest_dir(
                b_root, shoot_date, client_name, en_job, job_type, multi_cam, photographer, camera_model
            )
            if en_bkp
            else ""
        )
        return {
            "ok": True,
            "primary_job_dir": primary_job,
            "backup_job_dir": backup_job,
            "primary_disk": get_local_disk_space(p_root),
            "backup_disk": get_local_disk_space(b_root) if b_root else {"ok": False},
        }

    def ingest_save_settings_patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "auto_open_on_card_insert",
            "ingest_primary_dir",
            "ingest_backup_dir",
            "ingest_enable_backup",
            "ingest_enable_job_type",
            "ingest_job_type",
            "ingest_custom_job_types",
            "ingest_photographer",
            "ingest_camera_model",
            "ingest_multi_cam",
            "ingest_split_by_type",
            "ingest_skip_existing",
            "ingest_auto_eject",
            "ingest_auto_upload_drive",
            "ingest_drive_folder_id",
            "ingest_drive_folder_name",
        }
        changed = False
        for k, v in (patch or {}).items():
            if k in allowed:
                self._settings[k] = v
                changed = True
        if changed:
            save_settings(self._settings)
        return {"ok": True}

    def ingest_save_camera_profile(self, serial: str, photographer: str) -> dict[str, Any]:
        s = (serial or "").strip()
        p = (photographer or "").strip()
        if not s or not p:
            return {"ok": False, "error": "Cần có đủ Serial máy ảnh và Tên thợ chụp."}
        profiles = dict(self._settings.get("ingest_camera_profiles") or {})
        profiles[s] = p
        self._settings["ingest_camera_profiles"] = profiles
        self._settings["ingest_photographer"] = p
        save_settings(self._settings)
        return {"ok": True, "profiles": profiles}

    def ingest_start_job(self, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("enable_job_type") and (params.get("job_type") or "").strip():
            jname = str(params["job_type"]).strip()
            custom_list = list(self._settings.get("ingest_custom_job_types") or [])
            if not any(str(x).lower() == jname.lower() for x in custom_list):
                custom_list.insert(0, jname)
                self._settings["ingest_custom_job_types"] = custom_list
                save_settings(self._settings)
        return self._ingest.start_job(params)

    def ingest_pause_toggle(self) -> dict[str, Any]:
        return self._ingest.toggle_pause()

    def ingest_cancel_job(self) -> dict[str, Any]:
        return self._ingest.cancel_job()

    def ingest_cancel_queued(self, job_id: str) -> dict[str, Any]:
        return self._ingest.cancel_queued_job(job_id)

    def ingest_list_drive_folders(self) -> dict[str, Any]:
        if not self._auth.is_connected():
            return {"ok": False, "connected": False, "folders": []}
        folders: list[dict[str, str]] = [{"id": "root", "name": "My Drive (Thư mục gốc)"}]
        seen = {"root"}
        cur_id = self._current_exp_folder_id
        cur_name = self._current_exp_folder_name
        if cur_id and cur_id not in seen and cur_id not in VIRTUAL_ROOTS:
            seen.add(cur_id)
            folders.append({"id": cur_id, "name": f"📁 Đang mở ở Explorer: {cur_name}"})
        try:
            for item in self._explorer.list_subfolders("root"):
                fid = str(item.get("id") or "")
                fname = str(item.get("name") or "")
                if fid and fid not in seen:
                    seen.add(fid)
                    folders.append({"id": fid, "name": fname})
        except Exception as exc:
            return {"ok": False, "connected": True, "folders": folders, "error": str(exc)}
        return {"ok": True, "connected": True, "folders": folders}

    def _on_ingest_job_done(self, summary: dict[str, Any]) -> None:
        job_dir = str(summary.get("primary_job_dir") or "")
        if not job_dir or not Path(job_dir).exists():
            return
        if not self._auth.is_connected():
            self._emit_to_ui(
                "log",
                {
                    "ts": time.strftime("%H:%M:%S"),
                    "level": "warn",
                    "message": "[Đổ thẻ -> Drive] Chưa đăng nhập Google Drive nên bỏ qua tự động tải lên.",
                },
            )
            return
        target_id = str(summary.get("drive_folder_id") or "root")
        if target_id in VIRTUAL_ROOTS:
            target_id = "root"
        target_name = str(summary.get("drive_folder_name") or "My Drive")
        workers = int(self._settings.get("upload_workers", 4) or 4)
        notify = bool(self._settings.get("notify_on_done", True))
        self._uploader.enqueue(
            local_paths=[job_dir],
            target_folder_id=target_id,
            target_folder_name=target_name,
            upload_workers=workers,
            conflict_mode="skip_same",
            notify_on_done=notify,
        )

    def ingest_eject_card(self, drive_root: str) -> dict[str, Any]:
        ok, msg = eject_drive(drive_root)
        return {"ok": ok, "message": msg}

    def ingest_clear_history(self) -> dict[str, Any]:
        self._ingest.clear_history()
        return {"ok": True}


def _setup_tray(bridge: AppBridge, window: webview.Window) -> pystray.Icon | None:
    # On macOS, AppKit forbids running pystray on a background thread alongside Cocoa WKWebView.
    if platform.system() == "Darwin":
        return None
    try:
        icon_path = get_resource_base() / "assets" / "icon.png"
        image = Image.open(icon_path) if icon_path.exists() else Image.new("RGB", (64, 64), (99, 102, 241))

        def on_show(icon, item) -> None:
            try:
                window.show()
                window.restore()
            except Exception:
                pass

        def on_quit(icon, item) -> None:
            bridge._force_quit = True
            bridge._manager.flush_history()
            bridge._uploader.flush_history()
            icon.stop()
            window.destroy()

        menu = pystray.Menu(
            pystray.MenuItem("Mở DriveFlow", on_show, default=True),
            pystray.MenuItem("Thoát hoàn toàn", on_quit),
        )
        tray = pystray.Icon("DriveFlow", image, f"{APP_NAME} {APP_VERSION}", menu)
        bridge._set_tray(tray)
        threading.Thread(target=tray.run, daemon=True).start()
        return tray
    except Exception:
        return None


_SINGLE_INSTANCE_PORT = 47921


def _acquire_single_instance(on_wake: Any) -> socket.socket | None:
    """Bind a local loopback port to enforce single-instance; wake existing app if already running."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind(("127.0.0.1", _SINGLE_INSTANCE_PORT))
        srv.listen(5)
    except OSError:
        srv.close()
        try:
            with socket.create_connection(("127.0.0.1", _SINGLE_INSTANCE_PORT), timeout=1.5) as cli:
                cli.sendall(b"DRIVEFLOW_SHOW")
        except Exception:
            pass
        return None

    def _accept_loop() -> None:
        while True:
            try:
                conn, _ = srv.accept()
                with conn:
                    data = conn.recv(64)
                    if b"DRIVEFLOW_SHOW" in data:
                        on_wake()
            except OSError:
                break
            except Exception:
                pass

    threading.Thread(target=_accept_loop, daemon=True).start()
    return srv


def main() -> None:
    window_ref: list[webview.Window] = []

    def wake_existing() -> None:
        if window_ref:
            try:
                window_ref[0].show()
                window_ref[0].restore()
            except Exception:
                pass

    instance_sock = _acquire_single_instance(wake_existing)
    if instance_sock is None:
        return

    start_minimized = (
        ("--minimized" in sys.argv or "--autostart" in sys.argv)
        and platform.system() != "Darwin"
    )

    bridge = AppBridge()
    bridge._set_instance_socket(instance_sock)
    ui_path = get_resource_base() / "ui" / "index.html"
    win_w = max(840, int(bridge._settings.get("window_width") or 1160))
    win_h = max(640, int(bridge._settings.get("window_height") or 800))
    win_x = bridge._settings.get("window_x")
    win_y = bridge._settings.get("window_y")

    create_kwargs: dict[str, Any] = {
        "title": f"{APP_NAME} {APP_VERSION}",
        "url": ui_path.as_uri(),
        "js_api": bridge,
        "width": win_w,
        "height": win_h,
        "min_size": (840, 640),
        "background_color": "#0b0d17",
        "hidden": start_minimized,
    }
    if isinstance(win_x, int) and isinstance(win_y, int) and win_x >= -100 and win_y >= -100:
        create_kwargs["x"] = win_x
        create_kwargs["y"] = win_y

    window = webview.create_window(**create_kwargs)
    window_ref.append(window)
    bridge._set_window(window)

    def on_closing() -> bool:
        bridge._manager.flush_history()
        bridge._uploader.flush_history()
        bridge._transfer.flush_history()
        bridge._save_window_geometry()
        if (
            platform.system() != "Darwin"
            and not bridge._force_quit
            and bridge._settings.get("minimize_to_tray", True)
        ):
            window.hide()
            return False
        if bridge._tray:
            try:
                bridge._tray.stop()
            except Exception:
                pass
        bridge._card_watcher.stop()
        bridge._ingest.shutdown()
        WAKE_LOCK.shutdown()
        bridge._close_instance_socket()
        return True

    def on_resized(width: int, height: int) -> None:
        if width >= 600 and height >= 450:
            bridge._settings["window_width"] = int(width)
            bridge._settings["window_height"] = int(height)
            bridge._schedule_save_settings()

    def on_moved(x: int, y: int) -> None:
        if x > -2000 and y > -2000:
            bridge._settings["window_x"] = int(x)
            bridge._settings["window_y"] = int(y)
            bridge._schedule_save_settings()

    def on_loaded() -> None:
        def on_dragover(e) -> None:
            pass

        def on_drop(e) -> None:
            files = (e.get("dataTransfer") or {}).get("files") or []
            paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
            if paths:
                # Snapshot the drop target synchronously: set by the JS layer whenever
                # files are dragged over (single & dual pane, incl. hovered folder tiles)
                dt = dict(getattr(bridge, "_os_drop_target", None) or {})
                account = dt.get("account_email", "")
                folder = dt.get("folder_id", "")
                fname = dt.get("folder_name", "")

                def _handle_drop() -> None:
                    if folder:
                        bridge.explorer_upload_paths(
                            paths,
                            folder_id=folder,
                            folder_name=fname,
                            account_email=account,
                        )
                    else:
                        bridge.explorer_upload_paths(paths)
                    bridge._emit_to_ui("explorer_dropped", {"count": len(paths)})

                threading.Thread(target=_handle_drop, daemon=True).start()

        try:
            window.dom.document.events.dragover += DOMEventHandler(on_dragover, True, True)
            window.dom.document.events.drop += DOMEventHandler(on_drop, True, True)
        except Exception:
            pass

        def _bg_update_loop() -> None:
            time.sleep(2.5)
            if not bridge._updating and not bridge._force_quit:
                try:
                    cleanup_old_installers()
                except Exception:
                    pass
            cycle = 0
            while not bridge._force_quit:
                try:
                    bridge.perform_update_check(
                        prefer_r2_only=(cycle % 10 != 0),
                        notify_toast=True,
                    )
                except Exception:
                    pass
                cycle += 1
                # Wait in 5s slices so shutdown exits promptly
                for _ in range(36):
                    if bridge._force_quit:
                        return
                    time.sleep(5)

        threading.Thread(target=_bg_update_loop, daemon=True).start()

        def _auto_resume_once() -> None:
            time.sleep(1.5)
            if not bridge._force_quit:
                try:
                    bridge.resume_interrupted_jobs()
                except Exception:
                    pass

        threading.Thread(target=_auto_resume_once, daemon=True).start()

        def _bg_telemetry_once() -> None:
            time.sleep(2.8)
            if not bridge._force_quit:
                try:
                    track_event("app_open", app_version=APP_VERSION)
                except Exception:
                    pass

        threading.Thread(target=_bg_telemetry_once, daemon=True).start()
        bridge._card_watcher.start()

    def on_shown() -> None:
        bridge.check_updates_quiet()

    window.events.loaded += on_loaded
    if hasattr(window.events, "shown"):
        window.events.shown += on_shown
    window.events.resized += on_resized
    window.events.moved += on_moved
    window.events.closing += on_closing
    _setup_tray(bridge, window)
    webview.start(debug=False)


if __name__ == "__main__":
    main()
