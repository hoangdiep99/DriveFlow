"""Multi-threaded, zero-split, zero-miss Google Drive download engine v2."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from core.config import (
    FOLDER_MIME,
    GOOGLE_EXPORT_FORMATS,
    SHORTCUT_MIME,
    SPEED_WORKERS,
    estimate_eta_seconds,
    format_duration_vi,
    get_config_dir,
    sanitize_filename,
)
from core.drive_auth import DriveAuthManager
from core.drive_parser import DriveTarget, parse_single_link
from core.notifier import notify_desktop, trigger_power_action
from core.public_scraper import (
    extract_filename_from_headers,
    list_public_folder,
    probe_public_item,
    resolve_public_download_response,
)


class BandwidthLimiter:
    """Thread-safe token bucket rate limiter (bytes/sec)."""

    def __init__(self, max_bytes_per_sec: float = 0.0) -> None:
        self.rate = max_bytes_per_sec
        self._lock = threading.Lock()
        self._tokens = max_bytes_per_sec
        self._last = time.monotonic()

    def set_limit_mbps(self, mbps: float) -> None:
        with self._lock:
            self.rate = max(0.0, mbps * 1024 * 1024)
            self._tokens = self.rate
            self._last = time.monotonic()

    def consume(self, nbytes: int, stop_check: Callable[[], bool]) -> None:
        if self.rate <= 0:
            return
        while True:
            if stop_check():
                return
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._last
                self._last = now
                self._tokens = min(self.rate, self._tokens + elapsed * self.rate)
                if self._tokens >= nbytes:
                    self._tokens -= nbytes
                    return
                needed = (nbytes - self._tokens) / self.rate
            time.sleep(min(0.1, max(0.005, needed)))


def compute_file_md5(path: Path) -> str:
    """Compute hex MD5 checksum of a local file."""
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class FileTask:
    file_id: str
    name: str
    mime_type: str
    size: int
    local_dir: Path
    relative_path: str = ""
    md5_checksum: str = ""
    export_mime: Optional[str] = None
    export_ext: str = ""
    local_path: Optional[Path] = None
    is_duplicate_renamed: bool = False


@dataclass
class DownloadJob:
    job_id: str
    target: DriveTarget
    dest_root: str
    speed_mode: str = "max"
    duplicate_mode: str = "rename"
    export_google_docs: bool = True
    verify_md5: bool = True
    notify_on_done: bool = True
    status: str = "queued"  # queued | scanning | downloading | paused | done | cancelled | error
    title: str = ""
    output_path: str = ""
    total_files: int = 0
    completed_files: int = 0
    skipped_files: int = 0
    failed_files: int = 0
    duplicate_files: int = 0
    total_bytes: int = 0
    downloaded_bytes: int = 0
    speed_bps: float = 0.0
    eta_sec: float = 0.0
    elapsed_sec: float = 0.0
    error_message: str = ""
    created_at: float = field(default_factory=time.time)
    selected_ids: Optional[set[str]] = None
    failed_tasks: list[FileTask] = field(default_factory=list, repr=False)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    pause_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_dict(self) -> dict[str, Any]:
        pct = 0.0
        if self.total_bytes > 0:
            pct = min(100.0, (self.downloaded_bytes / self.total_bytes) * 100.0)
        elif self.total_files > 0:
            pct = min(100.0, ((self.completed_files + self.skipped_files) / self.total_files) * 100.0)
        if self.status == "done":
            pct = 100.0

        return {
            "job_id": self.job_id,
            "url": self.target.original_url,
            "item_id": self.target.item_id,
            "status": self.status,
            "title": self.title or self.target.item_id,
            "output_path": self.output_path or self.dest_root,
            "total_files": self.total_files,
            "completed_files": self.completed_files,
            "skipped_files": self.skipped_files,
            "failed_files": self.failed_files,
            "duplicate_files": self.duplicate_files,
            "total_bytes": self.total_bytes,
            "downloaded_bytes": self.downloaded_bytes,
            "percent": round(pct, 1),
            "speed_bps": self.speed_bps,
            "eta_sec": round(self.eta_sec, 1),
            "elapsed_sec": round(self.elapsed_sec, 1),
            "error_message": self.error_message,
            "can_retry_failed": len(self.failed_tasks) > 0,
            "speed_mode": self.speed_mode,
            "duplicate_mode": self.duplicate_mode,
            "export_google_docs": self.export_google_docs,
            "verify_md5": self.verify_md5,
        }


def resolve_unique_path(
    directory: Path,
    filename: str,
    used_names: dict[Path, set[str]],
    duplicate_mode: str = "rename",
) -> tuple[Optional[Path], bool]:
    """
    Resolve a collision-free path inside `directory`.
    Returns (target_path, was_renamed).
    """
    if directory not in used_names:
        existing: set[str] = set()
        if directory.exists():
            for p in directory.iterdir():
                if not p.name.endswith(".part"):
                    existing.add(p.name.lower())
        used_names[directory] = existing

    seen = used_names[directory]
    candidate = filename
    key = candidate.lower()

    if key not in seen:
        seen.add(key)
        return directory / candidate, False

    if duplicate_mode == "skip":
        return None, False

    if duplicate_mode in ("overwrite", "smart_sync"):
        return directory / candidate, False

    stem, ext = os.path.splitext(filename)
    idx = 1
    while True:
        candidate = f"{stem} ({idx}){ext}"
        if candidate.lower() not in seen:
            seen.add(candidate.lower())
            return directory / candidate, True
        idx += 1


class DownloadManager:
    """Manages queued Drive download jobs, pause/resume, MD5 verification, and instant cancel."""

    def __init__(
        self,
        auth: DriveAuthManager,
        on_event: Callable[[str, Any], None],
        get_api_key: Callable[[], str],
        max_speed_mbps: float = 0.0,
        custom_workers: int = 6,
        reserve_bandwidth_pct: int = 20,
    ) -> None:
        self.auth = auth
        self.on_event = on_event
        self.get_api_key = get_api_key
        self.custom_workers = max(1, min(16, custom_workers))
        self.reserve_bandwidth_pct = max(0, min(60, reserve_bandwidth_pct))
        self._user_max_mbps = float(max_speed_mbps or 0)
        self.limiter = BandwidthLimiter(max_bytes_per_sec=self._user_max_mbps * 1024 * 1024)
        self._history_path = get_config_dir() / "history.json"
        self._log_path = get_config_dir() / "app.log"
        self._log_lock = threading.Lock()
        self._log_write_count = 0
        self._jobs: dict[str, DownloadJob] = {}
        self._job_order: list[str] = []
        self._lock = threading.Lock()
        self._queue: queue.Queue[tuple[str, bool]] = queue.Queue()
        self._thread_local = threading.local()
        self._load_history()
        self._worker = threading.Thread(target=self._run_loop, daemon=True)
        self._worker.start()

    def set_speed_limit_mbps(self, mbps: float) -> None:
        self._user_max_mbps = max(0.0, float(mbps or 0))
        self.limiter.set_limit_mbps(self._user_max_mbps)

    def set_tuning(self, custom_workers: int, reserve_pct: int) -> None:
        self.custom_workers = max(1, min(16, int(custom_workers or 6)))
        self.reserve_bandwidth_pct = max(0, min(60, int(reserve_pct if reserve_pct is not None else 20)))

    def _probe_auto_bandwidth(self) -> tuple[int, float]:
        """Measure quick network throughput to Google CDN and reserve headroom for other apps."""
        try:
            sess = self._get_http_session()
            t0 = time.monotonic()
            resp = sess.get("https://dl.google.com/dl/android/studio/ide-zips/2023.1.1.26/android-studio-2023.1.1.26-windows.exe", headers={"Range": "bytes=0-1048575"}, stream=True, timeout=4)
            received = 0
            for chunk in resp.iter_content(chunk_size=65536):
                received += len(chunk)
                if received >= 524288 or (time.monotonic() - t0) > 1.8:
                    break
            resp.close()
            dt = max(0.05, time.monotonic() - t0)
            measured_mbps = (received / (1024 * 1024)) / dt
            if measured_mbps <= 0.2:
                return 3, 0.0
            usable_mbps = measured_mbps * (1.0 - (self.reserve_bandwidth_pct / 100.0))
            workers = 8 if usable_mbps >= 25 else (6 if usable_mbps >= 10 else 4)
            self._log(
                "info",
                f"Tự động đo mạng: ~{measured_mbps:.1f} MB/s → dùng {workers} luồng, giới hạn {usable_mbps:.1f} MB/s (chừa {self.reserve_bandwidth_pct}% cho app khác).",
            )
            return workers, usable_mbps
        except Exception:
            return 5, 0.0

    def _log(self, level: str, message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        entry = {"ts": ts, "level": level, "message": message}
        self.on_event("log", entry)
        try:
            with self._log_lock:
                with self._log_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._log_write_count += 1
                if self._log_write_count % 50 == 0:
                    self._trim_log_file()
        except Exception:
            pass

    def _trim_log_file(self, max_lines: int = 1000) -> None:
        if not self._log_path.exists():
            return
        lines = self._log_path.read_text(encoding="utf-8").splitlines()
        if len(lines) > max_lines + 200:
            self._log_path.write_text("\n".join(lines[-max_lines:]) + "\n", encoding="utf-8")

    def get_recent_logs(self, limit: int = 150) -> list[dict[str, str]]:
        if not self._log_path.exists():
            return []
        try:
            lines = self._log_path.read_text(encoding="utf-8").splitlines()[-limit:]
            out: list[dict[str, str]] = []
            for ln in reversed(lines):
                try:
                    out.append(json.loads(ln))
                except Exception:
                    pass
            return out
        except Exception:
            return []

    def clear_logs(self) -> None:
        with self._log_lock:
            self._log_path.unlink(missing_ok=True)

    def export_logs(self, dest_path: str) -> None:
        entries = self.get_recent_logs(limit=2000)
        text = "\n".join(
            f"[{e.get('ts', '')}] [{e.get('level', '').upper()}] {e.get('message', '')}"
            for e in reversed(entries)
        )
        Path(dest_path).write_text(text, encoding="utf-8")

    def _save_history(self) -> None:
        try:
            with self._lock:
                data = [
                    self._jobs[jid].to_dict()
                    for jid in self._job_order[:100]
                    if jid in self._jobs
                ]
            self._history_path.write_text(
                json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass

    def _load_history(self) -> None:
        if not self._history_path.exists():
            return
        try:
            items = json.loads(self._history_path.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                return
            for item in items:
                target = parse_single_link(item.get("url") or item.get("item_id", ""))
                if not target:
                    continue
                status = item.get("status", "done")
                if status in ("queued", "scanning", "downloading"):
                    status = "paused"
                jid = item.get("job_id") or uuid.uuid4().hex[:10]
                job = DownloadJob(
                    job_id=jid,
                    target=target,
                    dest_root=item.get("output_path") or "",
                    speed_mode=item.get("speed_mode", "max"),
                    duplicate_mode=item.get("duplicate_mode", "rename"),
                    export_google_docs=bool(item.get("export_google_docs", True)),
                    verify_md5=bool(item.get("verify_md5", True)),
                    status=status,
                    title=item.get("title", target.item_id),
                    output_path=item.get("output_path", ""),
                    total_files=int(item.get("total_files", 0)),
                    completed_files=int(item.get("completed_files", 0)),
                    skipped_files=int(item.get("skipped_files", 0)),
                    failed_files=int(item.get("failed_files", 0)),
                    duplicate_files=int(item.get("duplicate_files", 0)),
                    total_bytes=int(item.get("total_bytes", 0)),
                    downloaded_bytes=int(item.get("downloaded_bytes", 0)),
                    elapsed_sec=float(item.get("elapsed_sec", 0.0)),
                    error_message=item.get("error_message", ""),
                )
                self._jobs[jid] = job
                self._job_order.append(jid)
        except Exception:
            pass

    def _emit_jobs(self) -> None:
        with self._lock:
            payload = [self._jobs[jid].to_dict() for jid in self._job_order if jid in self._jobs]
        self.on_event("jobs", payload)
        self._save_history()

    def _get_http_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            self._thread_local.session = sess
        return sess

    def scan_preview(
        self, target: DriveTarget, dest_root: str, export_google_docs: bool = True
    ) -> dict[str, Any]:
        """Scan a Drive link without downloading, returning file list and stats for preview/filtering."""
        dummy_job = DownloadJob(
            job_id="preview",
            target=target,
            dest_root=dest_root,
            export_google_docs=export_google_docs,
        )
        api_key = self.get_api_key()
        service = self.auth.get_service(api_key=api_key)
        if service is not None:
            tasks = self._scan_via_api(dummy_job, service, api_key, emit=False)
        else:
            tasks = self._scan_via_public(dummy_job, emit=False)

        ext_counts: dict[str, int] = {}
        files_out: list[dict[str, Any]] = []
        total_bytes = 0
        for t in tasks:
            ext = os.path.splitext(t.name)[1].lower() or (t.export_ext or "khác")
            ext_counts[ext] = ext_counts.get(ext, 0) + 1
            total_bytes += t.size
            files_out.append(
                {
                    "id": t.file_id,
                    "name": t.name,
                    "rel": t.relative_path or t.name,
                    "ext": ext,
                    "size": t.size,
                }
            )

        return {
            "title": dummy_job.title or target.item_id,
            "url": target.original_url,
            "total_files": len(tasks),
            "total_bytes": total_bytes,
            "extensions": ext_counts,
            "files": files_out,
        }

    def enqueue(
        self,
        targets: list[DriveTarget],
        dest_root: str,
        speed_mode: str = "max",
        duplicate_mode: str = "rename",
        export_google_docs: bool = True,
        verify_md5: bool = True,
        notify_on_done: bool = True,
        selected_ids: Optional[set[str]] = None,
    ) -> list[dict[str, Any]]:
        added: list[dict[str, Any]] = []
        with self._lock:
            for t in targets:
                jid = uuid.uuid4().hex[:10]
                job = DownloadJob(
                    job_id=jid,
                    target=t,
                    dest_root=dest_root,
                    speed_mode=speed_mode,
                    duplicate_mode=duplicate_mode,
                    export_google_docs=export_google_docs,
                    verify_md5=verify_md5,
                    notify_on_done=notify_on_done,
                    selected_ids=selected_ids,
                    title=f"Đang chuẩn bị ({t.item_id[:8]}...)",
                )
                self._jobs[jid] = job
                self._job_order.insert(0, jid)
                self._queue.put((jid, False))
                added.append(job.to_dict())
        self._log("info", f"Đã thêm {len(added)} link vào hàng đợi.")
        self._emit_jobs()
        return added

    def pause_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status not in ("queued", "scanning", "downloading"):
                return False
            job.pause_event.set()
            job.status = "paused"
            job.speed_bps = 0.0
            job.eta_sec = 0.0
            self._log("warn", f"Đã tạm dừng (giữ file .part): {job.title}")
        self._emit_jobs()
        return True

    def resume_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status != "paused":
                return False
            job.pause_event.clear()
            job.cancel_event.clear()
            job.status = "queued"
            self._queue.put((job_id, False))
            self._log("info", f"Tiếp tục tải: {job.title}")
        self._emit_jobs()
        return True

    def retry_failed(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or not job.failed_tasks:
                return False
            job.pause_event.clear()
            job.cancel_event.clear()
            job.status = "queued"
            self._queue.put((job_id, True))
            self._log("info", f"Thử lại {len(job.failed_tasks)} file lỗi cho '{job.title}'")
        self._emit_jobs()
        return True

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            job.cancel_event.set()
            if job.status in ("queued", "scanning", "downloading", "paused"):
                job.status = "cancelled"
                job.speed_bps = 0.0
                job.eta_sec = 0.0
                self._log("warn", f"Huỷ tức thì: {job.title or job.target.item_id}")
        self._emit_jobs()
        return True

    def remove_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job.status in ("queued", "scanning", "downloading"):
                job.cancel_event.set()
            self._jobs.pop(job_id, None)
            if job_id in self._job_order:
                self._job_order.remove(job_id)
        self._emit_jobs()

    def clear_completed(self) -> None:
        with self._lock:
            to_remove = [
                jid
                for jid, job in self._jobs.items()
                if job.status in ("done", "cancelled", "error")
            ]
            for jid in to_remove:
                self._jobs.pop(jid, None)
                if jid in self._job_order:
                    self._job_order.remove(jid)
        self._emit_jobs()

    def get_all_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._jobs[jid].to_dict() for jid in self._job_order if jid in self._jobs]

    def _run_loop(self) -> None:
        while True:
            job_id, retry_only = self._queue.get()
            job: Optional[DownloadJob] = None
            try:
                with self._lock:
                    job = self._jobs.get(job_id)
                if not job or job.cancel_event.is_set() or job.pause_event.is_set():
                    continue
                self._process_job(job, retry_only=retry_only)
            except Exception as exc:
                if job:
                    job.status = "error"
                    job.error_message = str(exc)
                    self._log("error", f"Lỗi tải {job.title}: {exc}")
                    self._emit_jobs()
            finally:
                self._queue.task_done()

    def _is_stopped(self, job: DownloadJob) -> bool:
        return job.cancel_event.is_set() or job.pause_event.is_set()

    def _process_job(self, job: DownloadJob, retry_only: bool = False) -> None:
        start_time = time.time()
        prev_elapsed = job.elapsed_sec
        api_key = self.get_api_key()

        if retry_only and job.failed_tasks:
            final_tasks = list(job.failed_tasks)
            job.failed_tasks = []
            job.failed_files = 0
        else:
            job.status = "scanning"
            self._emit_jobs()
            service = self.auth.get_service(api_key=api_key)

            try:
                if service is not None:
                    tasks = self._scan_via_api(job, service, api_key)
                else:
                    tasks = self._scan_via_public(job)
            except Exception as exc:
                if self._is_stopped(job):
                    job.status = "paused" if job.pause_event.is_set() else "cancelled"
                    self._emit_jobs()
                    return
                job.status = "error"
                job.error_message = str(exc)
                self._log("error", f"Không thể quét link {job.target.item_id}: {exc}")
                self._emit_jobs()
                return

            if self._is_stopped(job):
                job.status = "paused" if job.pause_event.is_set() else "cancelled"
                self._emit_jobs()
                return

            if job.selected_ids is not None:
                tasks = [t for t in tasks if t.file_id in job.selected_ids]

            if not tasks:
                job.status = "done"
                job.elapsed_sec = time.time() - start_time
                self._log("warn", f"{job.title}: Không có file nào để tải.")
                self._emit_jobs()
                return

            used_names: dict[Path, set[str]] = {}
            final_tasks = []
            dup_count = 0
            skipped_sync = 0
            already_bytes = 0

            for task in tasks:
                task.local_dir.mkdir(parents=True, exist_ok=True)
                fname = sanitize_filename(task.name)
                if task.export_ext and not fname.lower().endswith(task.export_ext):
                    fname += task.export_ext
                resolved, was_renamed = resolve_unique_path(
                    task.local_dir, fname, used_names, duplicate_mode=job.duplicate_mode
                )
                if resolved is None:
                    skipped_sync += 1
                    continue

                # Smart Sync: skip if local file exists & matches size/MD5
                if job.duplicate_mode == "smart_sync" and resolved.exists() and task.size > 0:
                    if resolved.stat().st_size == task.size:
                        if not (job.verify_md5 and task.md5_checksum) or (
                            compute_file_md5(resolved) == task.md5_checksum
                        ):
                            skipped_sync += 1
                            already_bytes += task.size
                            continue

                if was_renamed:
                    dup_count += 1
                task.local_path = resolved
                task.is_duplicate_renamed = was_renamed
                final_tasks.append(task)

            job.total_files = len(final_tasks) + skipped_sync
            job.skipped_files = skipped_sync
            job.duplicate_files = dup_count
            job.total_bytes = sum(t.size for t in final_tasks if t.size > 0) + already_bytes
            job.downloaded_bytes = already_bytes
            job.completed_files = 0
            job.failed_files = 0
            job.failed_tasks = []

            if not final_tasks:
                job.status = "done"
                job.elapsed_sec = time.time() - start_time
                self._log("success", f"Đồng bộ '{job.title}': Đủ {skipped_sync}/{job.total_files} file (không có file mới).")
                self._emit_jobs()
                return

        job.status = "downloading"
        self._log(
            "info",
            f"Bắt đầu tải '{job.title}': {len(final_tasks)} file"
            + (f" ({job.skipped_files} file đã có)" if job.skipped_files else "")
            + (f" ({job.duplicate_files} file trùng tên '... (1)')" if job.duplicate_files else ""),
        )
        self._emit_jobs()

        if job.speed_mode == "auto":
            workers, auto_mbps = self._probe_auto_bandwidth()
            if self._user_max_mbps > 0:
                self.limiter.set_limit_mbps(self._user_max_mbps)
            elif auto_mbps > 0:
                self.limiter.set_limit_mbps(auto_mbps)
        elif job.speed_mode == "custom":
            workers = self.custom_workers
            self.limiter.set_limit_mbps(self._user_max_mbps)
        else:
            workers = SPEED_WORKERS.get(job.speed_mode, 6)
            self.limiter.set_limit_mbps(self._user_max_mbps)
        progress_lock = threading.Lock()
        transfer_start = time.time()
        last_emit = [transfer_start]
        speed_window = [transfer_start, 0]
        session_bytes = [0]
        ema_speed = [0.0]

        def on_chunk(nbytes: int) -> None:
            with progress_lock:
                job.downloaded_bytes += nbytes
                speed_window[1] += nbytes
                session_bytes[0] += nbytes
                now = time.time()
                dt = now - speed_window[0]
                if dt >= 0.5:
                    inst = speed_window[1] / dt
                    if inst > 0:
                        ema_speed[0] = inst if ema_speed[0] <= 0 else (0.3 * inst + 0.7 * ema_speed[0])
                    elif ema_speed[0] > 0:
                        ema_speed[0] *= 0.85
                    job.speed_bps = ema_speed[0]
                    speed_window[0] = now
                    speed_window[1] = 0
                remaining = max(0, job.total_bytes - job.downloaded_bytes)
                job.eta_sec = estimate_eta_seconds(
                    remaining, ema_speed[0], session_bytes[0], now - transfer_start
                )
                job.elapsed_sec = prev_elapsed + (now - start_time)
                if now - last_emit[0] >= 0.2:
                    last_emit[0] = now
                    self._emit_jobs()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(self._download_one, job, t, api_key, on_chunk): t
                for t in final_tasks
            }
            for fut in as_completed(future_map):
                task = future_map[fut]
                if self._is_stopped(job):
                    break
                ok, err = fut.result()
                with progress_lock:
                    if ok:
                        job.completed_files += 1
                    else:
                        job.failed_files += 1
                        job.failed_tasks.append(task)
                        if err:
                            self._log("error", err)
                    job.elapsed_sec = prev_elapsed + (time.time() - start_time)

        job.speed_bps = 0.0
        job.eta_sec = 0.0
        job.elapsed_sec = prev_elapsed + (time.time() - start_time)

        if job.cancel_event.is_set():
            job.status = "cancelled"
            self._emit_jobs()
            return

        if job.pause_event.is_set():
            job.status = "paused"
            self._emit_jobs()
            return

        if job.failed_files > 0 and job.completed_files == 0:
            job.status = "error"
            job.error_message = f"Thất bại {job.failed_files}/{job.total_files} file"
        else:
            job.status = "done"
            done_total = job.completed_files + job.skipped_files
            msg = f"Hoàn tất '{job.title}': {done_total}/{job.total_files} file trong {format_duration_vi(job.elapsed_sec)}"
            self._log("success", msg)
            if job.notify_on_done:
                notify_desktop("DriveFlow — Tải xong", msg)
        self._emit_jobs()
        if self._queue.empty():
            self.on_event("queue_idle", {"status": job.status})

    def _scan_via_api(
        self, job: DownloadJob, service: Any, api_key: str, emit: bool = True
    ) -> list[FileTask]:
        meta = (
            service.files()
            .get(
                fileId=job.target.item_id,
                fields="id,name,mimeType,size,md5Checksum,shortcutDetails",
                supportsAllDrives=True,
            )
            .execute()
        )
        if meta.get("mimeType") == SHORTCUT_MIME:
            target_id = (meta.get("shortcutDetails") or {}).get("targetId")
            if target_id:
                meta = (
                    service.files()
                    .get(
                        fileId=target_id,
                        fields="id,name,mimeType,size,md5Checksum",
                        supportsAllDrives=True,
                    )
                    .execute()
                )

        root_name = sanitize_filename(meta.get("name") or job.target.item_id)
        job.title = root_name

        if meta.get("mimeType") != FOLDER_MIME:
            job.output_path = str(Path(job.dest_root) / root_name)
            task = self._meta_to_task(meta, Path(job.dest_root), root_name, job.export_google_docs)
            return [task] if task else []

        root_dir = Path(job.dest_root) / root_name
        job.output_path = str(root_dir)
        if emit:
            self._emit_jobs()

        tasks: list[FileTask] = []
        scan_state = [time.monotonic()]
        self._walk_api_folder(job, meta["id"], root_dir, "", tasks, api_key, emit=emit, scan_state=scan_state)
        return tasks

    def _walk_api_folder(
        self,
        job: DownloadJob,
        folder_id: str,
        local_dir: Path,
        rel_prefix: str,
        tasks: list[FileTask],
        api_key: str,
        emit: bool = True,
        scan_state: Optional[list[float]] = None,
    ) -> None:
        if self._is_stopped(job):
            return
        service = self.auth.get_service(api_key=api_key)
        page_token: Optional[str] = None
        subfolders: list[tuple[str, Path, str]] = []

        while True:
            if self._is_stopped(job):
                return
            resp = (
                service.files()
                .list(
                    q=f"'{folder_id}' in parents and trashed = false",
                    fields="nextPageToken, files(id, name, mimeType, size, md5Checksum, shortcutDetails)",
                    pageSize=1000,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            for item in resp.get("files", []):
                mime = item.get("mimeType", "")
                if mime == SHORTCUT_MIME:
                    sc = item.get("shortcutDetails") or {}
                    item_id = sc.get("targetId")
                    mime = sc.get("targetMimeType", mime)
                    if not item_id:
                        continue
                    item = {**item, "id": item_id, "mimeType": mime}

                if mime == FOLDER_MIME:
                    sub_name = sanitize_filename(item.get("name") or item["id"])
                    next_rel = f"{rel_prefix}/{sub_name}" if rel_prefix else sub_name
                    subfolders.append((item["id"], local_dir / sub_name, next_rel))
                else:
                    fname = item.get("name") or item["id"]
                    rel = f"{rel_prefix}/{fname}" if rel_prefix else fname
                    task = self._meta_to_task(item, local_dir, rel, job.export_google_docs)
                    if task:
                        tasks.append(task)
                        if emit:
                            job.total_files = len(tasks)
                            job.total_bytes += task.size
                            now = time.monotonic()
                            if scan_state is not None and now - scan_state[0] >= 0.35:
                                scan_state[0] = now
                                self._emit_jobs()

            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        for sub_id, sub_path, sub_rel in subfolders:
            self._walk_api_folder(job, sub_id, sub_path, sub_rel, tasks, api_key, emit=emit, scan_state=scan_state)

    def _meta_to_task(
        self, meta: dict[str, Any], local_dir: Path, rel_path: str, export_google_docs: bool
    ) -> Optional[FileTask]:
        mime = meta.get("mimeType", "")
        if mime in GOOGLE_EXPORT_FORMATS:
            if not export_google_docs:
                return None
            exp_mime, exp_ext = GOOGLE_EXPORT_FORMATS[mime]
            return FileTask(
                file_id=meta["id"],
                name=meta.get("name") or meta["id"],
                mime_type=mime,
                size=0,
                local_dir=local_dir,
                relative_path=rel_path,
                export_mime=exp_mime,
                export_ext=exp_ext,
            )
        if mime.startswith("application/vnd.google-apps."):
            return None
        return FileTask(
            file_id=meta["id"],
            name=meta.get("name") or meta["id"],
            mime_type=mime,
            size=int(meta.get("size") or 0),
            local_dir=local_dir,
            relative_path=rel_path,
            md5_checksum=meta.get("md5Checksum") or "",
        )

    def _scan_via_public(self, job: DownloadJob, emit: bool = True) -> list[FileTask]:
        sess = self._get_http_session()
        mime, title = probe_public_item(job.target.item_id, sess)
        root_name = sanitize_filename(title or job.target.item_id)
        job.title = root_name

        if mime != FOLDER_MIME:
            job.output_path = str(Path(job.dest_root) / root_name)
            return [
                FileTask(
                    file_id=job.target.item_id,
                    name=root_name,
                    mime_type=mime,
                    size=0,
                    local_dir=Path(job.dest_root),
                    relative_path=root_name,
                )
            ]

        root_dir = Path(job.dest_root) / root_name
        job.output_path = str(root_dir)
        if emit:
            self._emit_jobs()

        tasks: list[FileTask] = []
        self._walk_public_folder(job, job.target.item_id, root_dir, "", tasks, sess)
        return tasks

    def _walk_public_folder(
        self,
        job: DownloadJob,
        folder_id: str,
        local_dir: Path,
        rel_prefix: str,
        tasks: list[FileTask],
        sess: requests.Session,
    ) -> None:
        if self._is_stopped(job):
            return
        entries = list_public_folder(folder_id, sess)
        if len(entries) >= 50:
            self._log(
                "warn",
                f"Thư mục '{local_dir.name}' có >= 50 mục ở chế độ công khai. "
                "Hãy kết nối Google Drive (OAuth) hoặc nhập API Key để đảm bảo không sót file.",
            )
        for entry in entries:
            if self._is_stopped(job):
                return
            if entry.mime_type == FOLDER_MIME:
                sub_name = sanitize_filename(entry.name)
                sub_dir = local_dir / sub_name
                next_rel = f"{rel_prefix}/{sub_name}" if rel_prefix else sub_name
                self._walk_public_folder(job, entry.item_id, sub_dir, next_rel, tasks, sess)
            else:
                rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                tasks.append(
                    FileTask(
                        file_id=entry.item_id,
                        name=entry.name,
                        mime_type=entry.mime_type,
                        size=entry.size,
                        local_dir=local_dir,
                        relative_path=rel,
                    )
                )

    def _download_one(
        self,
        job: DownloadJob,
        task: FileTask,
        api_key: str,
        on_chunk: Callable[[int], None],
    ) -> tuple[bool, str]:
        assert task.local_path is not None
        part_path = task.local_path.with_name(task.local_path.name + ".part")
        sess = self._get_http_session()

        for attempt in range(4):
            if job.cancel_event.is_set():
                part_path.unlink(missing_ok=True)
                return False, ""
            if job.pause_event.is_set():
                return False, ""

            try:
                token = self.auth.get_access_token()
                headers: dict[str, str] = {}
                params: dict[str, str] = {}

                # HTTP Range Resume check for existing .part file
                existing_bytes = 0
                if part_path.exists() and task.size > 0 and not task.export_mime:
                    existing_bytes = part_path.stat().st_size
                    if 0 < existing_bytes < task.size:
                        headers["Range"] = f"bytes={existing_bytes}-"
                    else:
                        existing_bytes = 0

                if token or api_key:
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
                    elif api_key:
                        params["key"] = api_key

                    if task.export_mime:
                        url = f"https://www.googleapis.com/drive/v3/files/{task.file_id}/export"
                        params["mimeType"] = task.export_mime
                    else:
                        url = f"https://www.googleapis.com/drive/v3/files/{task.file_id}"
                        params["alt"] = "media"
                        params["supportsAllDrives"] = "true"

                    resp = sess.get(url, headers=headers, params=params, stream=True, timeout=30)
                else:
                    resp = resolve_public_download_response(task.file_id, sess, timeout=30)
                    if not task.is_duplicate_renamed and task.local_path.name.startswith("file_"):
                        real_name = extract_filename_from_headers(resp.headers, task.local_path.name)
                        if real_name != task.local_path.name:
                            new_target = task.local_path.with_name(sanitize_filename(real_name))
                            task.local_path = new_target
                            part_path = new_target.with_name(new_target.name + ".part")

                if resp.status_code == 401 and token:
                    resp.close()
                    self.auth.force_refresh_token()
                    raise RuntimeError("HTTP 401 (đang làm mới token)")

                if resp.status_code in (429, 500, 502, 503, 504):
                    resp.close()
                    raise RuntimeError(f"HTTP {resp.status_code}")

                resp.raise_for_status()

                is_resumed = resp.status_code == 206 and existing_bytes > 0
                file_mode = "ab" if is_resumed else "wb"
                bytes_written = existing_bytes if is_resumed else 0

                with open(part_path, file_mode) as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if job.cancel_event.is_set():
                            resp.close()
                            f.close()
                            part_path.unlink(missing_ok=True)
                            return False, ""
                        if job.pause_event.is_set():
                            resp.close()
                            return False, ""
                        if chunk:
                            self.limiter.consume(len(chunk), lambda: self._is_stopped(job))
                            f.write(chunk)
                            bytes_written += len(chunk)
                            on_chunk(len(chunk))

                resp.close()

                if task.size > 0 and bytes_written != task.size:
                    part_path.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"Kích thước không khớp ({bytes_written} != {task.size}) cho {task.name}"
                    )

                if job.verify_md5 and task.md5_checksum:
                    actual_md5 = compute_file_md5(part_path)
                    if actual_md5 != task.md5_checksum:
                        part_path.unlink(missing_ok=True)
                        raise RuntimeError(f"MD5 không khớp cho {task.name}")

                os.replace(part_path, task.local_path)
                return True, ""

            except Exception as exc:
                if job.cancel_event.is_set():
                    part_path.unlink(missing_ok=True)
                    return False, ""
                if job.pause_event.is_set():
                    return False, ""
                if attempt < 3:
                    delay = (1.5 ** attempt) + random.uniform(0.1, 0.6)
                    time.sleep(delay)
                    continue
                return False, f"Lỗi tải '{task.name}': {exc}"

        return False, f"Lỗi tải '{task.name}'"
