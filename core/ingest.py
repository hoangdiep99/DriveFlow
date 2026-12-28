"""Cross-platform memory-card detection, EXIF extraction, queued xxHash64-verified ingest, and safe eject."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
from datetime import date, datetime
import json
import os
from pathlib import Path
import platform
import queue
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Optional
import uuid

try:
    import xxhash as _xxhash
except Exception:
    _xxhash = None

try:
    import exifread as _exifread
except Exception:
    _exifread = None

from core.config import (
    estimate_eta_seconds,
    format_bytes_vi,
    get_config_dir,
    get_local_disk_space,
    sanitize_filename,
)
from core.notifier import WAKE_LOCK, notify_desktop

RAW_EXTENSIONS = frozenset({
    ".cr2", ".cr3", ".nef", ".nrw", ".arw", ".srf", ".sr2",
    ".dng", ".raf", ".orf", ".rw2", ".pef", ".rwl", ".srw", ".iiq", ".3fr",
})
JPG_EXTENSIONS = frozenset({".jpg", ".jpeg", ".heic", ".png", ".tif", ".tiff"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".mts", ".m2ts", ".avi", ".mkv"})
ALL_MEDIA_EXTENSIONS = RAW_EXTENSIONS | JPG_EXTENSIONS | VIDEO_EXTENSIONS

IGNORED_DIR_NAMES = frozenset({
    "$recycle.bin",
    "system volume information",
    ".trashes",
    ".spotlight-v100",
    ".fseventsd",
    "__macosx",
})

COPY_BUFFER_SIZE = 4 * 1024 * 1024
SECTOR_ALIGN = 4096
MAX_VERIFY_RETRIES = 2
MAX_HISTORY_ENTRIES = 100


def is_media_file(path: str | Path) -> bool:
    name = os.path.basename(str(path))
    if not name or name.startswith("._") or name.startswith("."):
        return False
    _, ext = os.path.splitext(name)
    return ext.lower() in ALL_MEDIA_EXTENSIONS


def get_media_subfolder(path: str | Path) -> str:
    _, ext = os.path.splitext(str(path))
    low = ext.lower()
    if low in VIDEO_EXTENSIONS:
        return "Video"
    if low in JPG_EXTENSIONS:
        return "JPG"
    return "RAW"


def new_xxh64():
    if _xxhash is not None:
        return _xxhash.xxh64()
    import hashlib
    return hashlib.blake2b(digest_size=8)


def _compute_xxh64_windows_nocache(file_path: str | Path, cancel_event: Optional[threading.Event] = None) -> Optional[str]:
    """Read file with FILE_FLAG_NO_BUFFERING on aligned chunks to bypass OS page cache when verifying."""
    try:
        total_size = os.path.getsize(file_path)
        if total_size < SECTOR_ALIGN:
            return None

        GENERIC_READ = 0x80000000
        FILE_SHARE_READ = 0x1
        FILE_SHARE_WRITE = 0x2
        OPEN_EXISTING = 3
        FILE_FLAG_NO_BUFFERING = 0x20000000
        FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
        MEM_COMMIT = 0x1000
        MEM_RESERVE = 0x2000
        MEM_RELEASE = 0x8000
        PAGE_READWRITE = 0x04
        INVALID_HANDLE = ctypes.c_void_p(-1).value

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateFileW(
            ctypes.c_wchar_p(str(file_path)),
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_NO_BUFFERING | FILE_FLAG_SEQUENTIAL_SCAN,
            None,
        )
        if not handle or handle == INVALID_HANDLE:
            return None

        kernel32.VirtualAlloc.restype = ctypes.c_void_p
        kernel32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
        kernel32.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32]
        buf_ptr = kernel32.VirtualAlloc(None, COPY_BUFFER_SIZE, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
        if not buf_ptr:
            kernel32.CloseHandle(handle)
            return None

        hasher = new_xxh64()
        aligned_limit = (total_size // SECTOR_ALIGN) * SECTOR_ALIGN
        bytes_hashed = 0
        try:
            read_bytes = ctypes.c_uint32(0)
            while bytes_hashed < aligned_limit:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Đã huỷ tác vụ.")
                to_read = min(COPY_BUFFER_SIZE, aligned_limit - bytes_hashed)
                # Ensure to_read is always a multiple of SECTOR_ALIGN
                to_read = (to_read // SECTOR_ALIGN) * SECTOR_ALIGN
                if to_read <= 0:
                    break
                ok = kernel32.ReadFile(
                    ctypes.c_void_p(handle),
                    ctypes.c_void_p(buf_ptr),
                    ctypes.c_uint32(to_read),
                    ctypes.byref(read_bytes),
                    None,
                )
                if not ok:
                    return None
                n = int(read_bytes.value)
                if n <= 0:
                    break
                hasher.update((ctypes.c_char * n).from_address(buf_ptr))
                bytes_hashed += n
        finally:
            kernel32.VirtualFree(ctypes.c_void_p(buf_ptr), 0, MEM_RELEASE)
            kernel32.CloseHandle(handle)

        if bytes_hashed < aligned_limit:
            return None

        tail = total_size - bytes_hashed
        if tail > 0:
            with open(file_path, "rb") as f:
                f.seek(bytes_hashed)
                rem = f.read(tail)
                if len(rem) != tail:
                    return None
                hasher.update(rem)
        return hasher.hexdigest()
    except InterruptedError:
        raise
    except Exception:
        return None


def compute_xxh64(
    file_path: str | Path,
    cancel_event: Optional[threading.Event] = None,
    bypass_cache: bool = False,
) -> str:
    if bypass_cache and platform.system() == "Windows":
        digest = _compute_xxh64_windows_nocache(file_path, cancel_event)
        if digest is not None:
            return digest

    hasher = new_xxh64()
    with open(file_path, "rb") as f:
        if bypass_cache and platform.system() == "Darwin":
            try:
                import fcntl
                fcntl.fcntl(f.fileno(), 48, 1)  # F_NOCACHE
            except Exception:
                pass
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Đã huỷ tác vụ.")
            chunk = f.read(COPY_BUFFER_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def build_job_root_dir(
    primary_root: str | Path,
    shoot_date_iso: str,
    client_name: str,
    enable_job_type: bool = False,
    job_type: str = "",
) -> str:
    """Build destination job folder: 'DD-MM-YYYY - Client' (or '+ JobType' when enabled)."""
    parsed_date = date.today()
    raw_d = (shoot_date_iso or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            parsed_date = datetime.strptime(raw_d, fmt).date()
            break
        except ValueError:
            pass
    date_prefix = parsed_date.strftime("%d-%m-%Y")
    safe_client = sanitize_filename((client_name or "").strip(), fallback="Khách Hàng")
    if enable_job_type and (job_type or "").strip():
        safe_job = sanitize_filename(job_type.strip(), fallback="Job")
        folder_name = f"{date_prefix} - {safe_client} - {safe_job}"
    else:
        folder_name = f"{date_prefix} - {safe_client}"
    base = str(primary_root or "").strip() or str(Path.home() / "Pictures" / "DriveFlowIngest")
    return str(Path(base) / folder_name)


def build_job_dest_dir(
    primary_root: str | Path,
    shoot_date_iso: str,
    client_name: str,
    enable_job_type: bool = False,
    job_type: str = "",
    multi_cam: bool = False,
    photographer: str = "",
    camera_model: str = "",
) -> str:
    job_root = build_job_root_dir(primary_root, shoot_date_iso, client_name, enable_job_type, job_type)
    if not multi_cam:
        return job_root
    safe_photo = sanitize_filename((photographer or "").strip(), fallback="ThoChup")
    safe_cam = sanitize_filename((camera_model or "").strip(), fallback="Camera")
    return str(Path(job_root) / f"Cam_{safe_photo}_{safe_cam}")


def resolve_safe_conflict_path(dst_path: str) -> str:
    """Return a non-colliding sibling path like 'DSC_0001 (2).NEF' when content differs."""
    p = Path(dst_path)
    stem = p.stem
    suffix = p.suffix
    parent = p.parent
    counter = 2
    while True:
        candidate = parent / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return str(candidate)
        counter += 1


def _has_camera_media(root_path: str) -> bool:
    dcim = Path(root_path) / "DCIM"
    if dcim.is_dir():
        return True
    try:
        for entry in os.scandir(root_path):
            if entry.name.startswith(".") or entry.name.lower() in IGNORED_DIR_NAMES:
                continue
            if entry.is_file(follow_symlinks=False) and is_media_file(entry.name):
                return True
            if entry.is_dir(follow_symlinks=False):
                for sub in os.scandir(entry.path):
                    if sub.is_file(follow_symlinks=False) and is_media_file(sub.name):
                        return True
    except OSError:
        pass
    return False


def list_candidate_cards() -> list[dict[str, Any]]:
    """Detect connected removable memory cards / camera SSDs on Windows and macOS."""
    cards: list[dict[str, Any]] = []
    system = platform.system()

    if system == "Windows":
        try:
            kernel32 = ctypes.windll.kernel32
            sys_drive = (os.environ.get("SystemDrive") or "C:").rstrip("\\/").upper() + "\\"
            mask = kernel32.GetLogicalDrives()
            for idx in range(26):
                if not (mask & (1 << idx)):
                    continue
                root = f"{chr(65 + idx)}:\\"
                if root.upper() == sys_drive:
                    continue
                dtype = kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
                if dtype not in (2, 3):
                    continue
                vol_buf = ctypes.create_unicode_buffer(261)
                fs_buf = ctypes.create_unicode_buffer(64)
                ok = kernel32.GetVolumeInformationW(
                    ctypes.c_wchar_p(root),
                    vol_buf, 260,
                    None, None, None,
                    fs_buf, 63,
                )
                if not ok:
                    continue
                fs_name = (fs_buf.value or "").strip().upper()
                if fs_name == "NTFS":
                    continue
                if fs_name not in ("EXFAT", "FAT32", "FAT"):
                    continue
                has_media = _has_camera_media(root)
                if dtype == 3 and not has_media:
                    continue
                space = get_local_disk_space(root)
                label = (vol_buf.value or "").strip() or ("Thẻ nhớ" if dtype == 2 else "Box/Card")
                cards.append({
                    "root": root,
                    "label": f"{label} ({root.rstrip(os.sep)})",
                    "fs": fs_name,
                    "has_media": has_media,
                    "total": space.get("total", 0),
                    "free": space.get("free", 0),
                    "used": space.get("used", 0),
                })
        except Exception:
            pass
    elif system == "Darwin":
        volumes_dir = Path("/Volumes")
        if volumes_dir.is_dir():
            try:
                for entry in sorted(volumes_dir.iterdir(), key=lambda p: p.name.lower()):
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_symlink() and entry.resolve() == Path("/"):
                            continue
                    except OSError:
                        continue
                    if not entry.is_dir():
                        continue
                    root = str(entry)
                    if not _has_camera_media(root):
                        continue
                    space = get_local_disk_space(root)
                    cards.append({
                        "root": root,
                        "label": entry.name,
                        "fs": "External",
                        "has_media": True,
                        "total": space.get("total", 0),
                        "free": space.get("free", 0),
                        "used": space.get("used", 0),
                    })
            except OSError:
                pass
    return cards


def extract_camera_exif(file_path: str | Path) -> dict[str, str]:
    """Extract camera make, model, serial number, and shoot date from an image file."""
    info = {"make": "", "model": "", "serial": "", "shoot_date": ""}
    if _exifread is None:
        return info
    try:
        with open(file_path, "rb") as f:
            tags = _exifread.process_file(f, details=False, stop_tag="DateTimeOriginal")
        if not any(k in tags for k in ("EXIF BodySerialNumber", "Image BodySerialNumber", "EXIF SerialNumber")):
            with open(file_path, "rb") as f:
                tags = _exifread.process_file(f, details=False)
        info["make"] = str(tags.get("Image Make") or "").strip()
        info["model"] = str(tags.get("Image Model") or "").strip()
        for key in ("EXIF BodySerialNumber", "Image BodySerialNumber", "EXIF SerialNumber", "MakerNote SerialNumber"):
            val = str(tags.get(key) or "").strip()
            if val:
                info["serial"] = val
                break
        dt_raw = str(tags.get("EXIF DateTimeOriginal") or tags.get("Image DateTime") or "").strip()
        if len(dt_raw) >= 10 and ":" in dt_raw[:10]:
            ymd = dt_raw[:10].replace(":", "-")
            try:
                datetime.strptime(ymd, "%Y-%m-%d")
                info["shoot_date"] = ymd
            except ValueError:
                pass
    except Exception:
        pass
    return info


def scan_card_source(
    source_path: str,
    camera_profiles: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Scan source directory for media files, date breakdown, and first-file EXIF."""
    root = Path((source_path or "").strip())
    if not root.exists() or not root.is_dir():
        return {"ok": False, "error": "Thư mục nguồn hoặc thẻ nhớ không tồn tại."}

    raw_count = 0
    jpg_count = 0
    video_count = 0
    total_files = 0
    total_bytes = 0
    date_buckets: dict[str, dict[str, Any]] = {}
    first_photo: Optional[str] = None
    first_jpg: Optional[str] = None

    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".") and d.lower() not in IGNORED_DIR_NAMES
        ]
        for fname in filenames:
            if not is_media_file(fname):
                continue
            full = os.path.join(dirpath, fname)
            try:
                st = os.stat(full)
                size = int(st.st_size)
                mtime_date = date.fromtimestamp(st.st_mtime).isoformat()
            except OSError:
                continue

            kind = get_media_subfolder(fname)
            if kind == "RAW":
                raw_count += 1
                if first_photo is None:
                    first_photo = full
            elif kind == "JPG":
                jpg_count += 1
                if first_jpg is None:
                    first_jpg = full
            else:
                video_count += 1

            total_files += 1
            total_bytes += size
            b = date_buckets.setdefault(mtime_date, {"date": mtime_date, "count": 0, "bytes": 0})
            b["count"] += 1
            b["bytes"] += size

    exif_target = first_jpg or first_photo
    exif = extract_camera_exif(exif_target) if exif_target else {"make": "", "model": "", "serial": "", "shoot_date": ""}
    photographer = ""
    if exif.get("serial") and camera_profiles:
        low_map = {str(k).strip().lower(): str(v).strip() for k, v in camera_profiles.items()}
        photographer = low_map.get(exif["serial"].strip().lower(), "")

    dates_sorted = sorted(date_buckets.values(), key=lambda x: x["date"], reverse=True)
    default_date = exif.get("shoot_date") or (dates_sorted[0]["date"] if dates_sorted else date.today().isoformat())

    space = get_local_disk_space(str(root))
    return {
        "ok": True,
        "source": str(root),
        "total_files": total_files,
        "raw_count": raw_count,
        "jpg_count": jpg_count,
        "video_count": video_count,
        "total_bytes": total_bytes,
        "total_bytes_text": format_bytes_vi(total_bytes),
        "drive_space": space,
        "dates": dates_sorted,
        "default_shoot_date": default_date,
        "exif": exif,
        "matched_photographer": photographer,
    }


def eject_drive(drive_root: str) -> tuple[bool, str]:
    """Safely flush, dismount, and eject a removable drive on Windows or macOS."""
    raw = (drive_root or "").strip()
    if not raw:
        return False, "Không có ổ đĩa để ngắt."
    system = platform.system()

    if system == "Windows":
        drive_letter = raw[:1].upper()
        if not ("A" <= drive_letter <= "Z") or len(raw) < 2 or raw[1] != ":":
            return False, "Đường dẫn nguồn là thư mục nội bộ, không phải ổ thẻ rời."
        vol_path = f"\\\\.\\{drive_letter}:"
        GENERIC_READ = 0x80000000
        GENERIC_WRITE = 0x40000000
        FILE_SHARE_READ = 0x1
        FILE_SHARE_WRITE = 0x2
        OPEN_EXISTING = 3
        INVALID_HANDLE = ctypes.c_void_p(-1).value
        FSCTL_LOCK_VOLUME = 0x00090018
        FSCTL_DISMOUNT_VOLUME = 0x00090020
        IOCTL_STORAGE_EJECT_MEDIA = 0x002D4808

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateFileW(
            ctypes.c_wchar_p(vol_path),
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if handle == INVALID_HANDLE or not handle:
            return False, f"Không thể mở khoá ổ {drive_letter}: để ngắt an toàn."
        try:
            returned = ctypes.c_ulong(0)
            locked = False
            for _ in range(5):
                if kernel32.DeviceIoControl(handle, FSCTL_LOCK_VOLUME, None, 0, None, 0, ctypes.byref(returned), None):
                    locked = True
                    break
                time.sleep(0.2)
            if not locked:
                return False, f"Ổ {drive_letter}: đang được ứng dụng khác sử dụng."
            kernel32.DeviceIoControl(handle, FSCTL_DISMOUNT_VOLUME, None, 0, None, 0, ctypes.byref(returned), None)
            ejected = bool(kernel32.DeviceIoControl(handle, IOCTL_STORAGE_EJECT_MEDIA, None, 0, None, 0, ctypes.byref(returned), None))
            return (True, f"Đã ngắt thẻ {drive_letter}: an toàn.") if ejected else (True, f"Đã ngắt phân vùng {drive_letter}: an toàn.")
        finally:
            kernel32.CloseHandle(handle)

    if system == "Darwin":
        try:
            res = subprocess.run(["diskutil", "eject", raw], capture_output=True, text=True, timeout=15)
            if res.returncode == 0:
                return True, f"Đã ngắt thẻ {Path(raw).name} an toàn."
            return False, (res.stderr or res.stdout or "Không thể eject thẻ trên macOS.").strip()
        except Exception as exc:
            return False, str(exc)

    return False, "Hệ điều hành chưa hỗ trợ Auto-Eject."


class CardWatcher:
    """Low-overhead daemon watcher detecting newly inserted camera memory cards."""

    def __init__(
        self,
        on_card_inserted: Callable[[dict[str, Any]], None],
        probe_fn: Optional[Callable[[], list[dict[str, Any]]]] = None,
        poll_interval: float = 1.5,
    ) -> None:
        self._on_card_inserted = on_card_inserted
        self._probe_fn = probe_fn or list_candidate_cards
        self._poll_interval = max(0.5, float(poll_interval))
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._known_roots: set[str] = set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        try:
            self._known_roots = {c["root"] for c in self._probe_fn()}
        except Exception:
            self._known_roots = set()
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="DriveFlowCardWatcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def poll_once(self) -> list[dict[str, Any]]:
        cards = self._probe_fn()
        current_roots = {c["root"] for c in cards}
        new_cards = [c for c in cards if c["root"] not in self._known_roots and c.get("has_media", True)]
        self._known_roots = current_roots
        for card in new_cards:
            try:
                self._on_card_inserted(card)
            except Exception:
                pass
        return new_cards

    def _loop(self) -> None:
        while not self._stop_event.wait(self._poll_interval):
            try:
                self.poll_once()
            except Exception:
                pass


class IngestManager:
    """Queued card-copy engine with parallel Dual-Backup, uncached xxHash64 verify, safe conflict naming & History."""

    def __init__(
        self,
        on_event: Callable[[str, Any], None],
        get_settings: Callable[[], dict[str, Any]],
        on_job_done: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self._on_event = on_event
        self._get_settings = get_settings
        self._on_job_done = on_job_done
        self._history_file = get_config_dir() / "ingest_history.json"
        self._history: list[dict[str, Any]] = self._load_history()
        self._lock = threading.Lock()
        self._queue_cond = threading.Condition(self._lock)
        self._pending_queue: list[dict[str, Any]] = []
        self._closed = False
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._cancel_event = threading.Event()
        self._state: dict[str, Any] = {
            "job_id": "",
            "status": "idle",  # idle | running | paused | done | cancelled | error
            "phase": "Sẵn sàng đổ thẻ",
            "completed_files": 0,
            "total_files": 0,
            "verified_files": 0,
            "skipped_files": 0,
            "renamed_files": 0,
            "failed_files": 0,
            "copied_bytes": 0,
            "total_bytes": 0,
            "percent": 0.0,
            "speed_bps": 0.0,
            "eta_sec": 0.0,
            "current_file": "",
            "primary_job_dir": "",
            "backup_job_dir": "",
            "report_path": "",
            "error": "",
        }
        self._dispatcher = threading.Thread(target=self._dispatch_loop, name="DriveFlowIngestQueue", daemon=True)
        self._dispatcher.start()

    def _load_history(self) -> list[dict[str, Any]]:
        if self._history_file.exists():
            try:
                data = json.loads(self._history_file.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return data[:MAX_HISTORY_ENTRIES]
            except Exception:
                pass
        return []

    def _save_history(self) -> None:
        try:
            self._history_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._history_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._history[:MAX_HISTORY_ENTRIES], indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._history_file)
        except Exception:
            pass

    def shutdown(self) -> None:
        with self._queue_cond:
            self._closed = True
            self._pending_queue.clear()
            self._cancel_event.set()
            self._pause_event.set()
            self._queue_cond.notify_all()

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "job": dict(self._state),
                "queue": [
                    {
                        "job_id": q["job_id"],
                        "client_name": q["client_name"],
                        "job_type": q["job_type"] if q["enable_job_type"] else "",
                        "source": q["source"],
                        "shoot_date": q["shoot_date"],
                    }
                    for q in self._pending_queue
                ],
                "history": list(self._history),
            }

    def clear_history(self) -> None:
        with self._lock:
            self._history = []
        self._save_history()
        self._emit_state()

    def _emit_state(self) -> None:
        self._on_event("ingest_state", self.get_state())

    def _emit_log(self, level: str, message: str) -> None:
        self._on_event("log", {"ts": time.strftime("%H:%M:%S"), "level": level, "message": message})

    def is_running(self) -> bool:
        with self._lock:
            return self._state["status"] in ("running", "paused") or bool(self._pending_queue)

    def toggle_pause(self) -> dict[str, Any]:
        with self._lock:
            if self._state["status"] == "running":
                self._pause_event.clear()
                self._state["status"] = "paused"
                self._state["phase"] = "Đã tạm dừng"
                paused = True
            elif self._state["status"] == "paused":
                self._pause_event.set()
                self._state["status"] = "running"
                self._state["phase"] = "Đang tiếp tục chép & verify..."
                paused = False
            else:
                return {"ok": False, "status": self._state["status"]}
        self._emit_state()
        return {"ok": True, "paused": paused}

    def cancel_job(self) -> dict[str, Any]:
        with self._lock:
            if self._state["status"] not in ("running", "paused"):
                return {"ok": False}
            self._cancel_event.set()
            self._pause_event.set()
        return {"ok": True}

    def cancel_queued_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            before = len(self._pending_queue)
            self._pending_queue = [q for q in self._pending_queue if q["job_id"] != job_id]
            removed = len(self._pending_queue) < before
        if removed:
            self._emit_state()
        return {"ok": removed}

    def start_job(self, params: dict[str, Any]) -> dict[str, Any]:
        source = str(params.get("source_path") or "").strip()
        primary_root = str(params.get("primary_root") or "").strip()
        backup_root = str(params.get("backup_root") or "").strip()
        enable_backup = bool(params.get("enable_backup", False)) and bool(backup_root)
        client_name = str(params.get("client_name") or "").strip()
        enable_job_type = bool(params.get("enable_job_type", False))
        job_type = str(params.get("job_type") or "").strip()
        shoot_date = str(params.get("shoot_date") or date.today().isoformat()).strip()
        filter_date = str(params.get("filter_date") or "").strip()
        photographer = str(params.get("photographer") or "").strip()
        camera_model = str(params.get("camera_model") or "").strip()
        multi_cam = bool(params.get("multi_cam", False))
        split_by_type = bool(params.get("split_by_type", True))
        skip_existing = bool(params.get("skip_existing", True))
        auto_eject = bool(params.get("auto_eject", True))
        auto_upload_drive = bool(params.get("auto_upload_drive", False))
        drive_folder_id = str(params.get("drive_folder_id") or "root").strip() or "root"
        drive_folder_name = str(params.get("drive_folder_name") or "My Drive").strip() or "My Drive"

        if not source or not Path(source).is_dir():
            return {"ok": False, "error": "Vui lòng chọn ổ thẻ nhớ hoặc thư mục nguồn hợp lệ."}
        if not client_name:
            return {"ok": False, "error": "Vui lòng nhập Tên Khách trước khi đổ thẻ."}
        if not primary_root:
            return {"ok": False, "error": "Vui lòng chọn ổ cứng đích."}

        job_cfg = {
            "job_id": uuid.uuid4().hex[:8],
            "source": source,
            "primary_root": primary_root,
            "backup_root": backup_root,
            "enable_backup": enable_backup,
            "client_name": client_name,
            "enable_job_type": enable_job_type,
            "job_type": job_type,
            "shoot_date": shoot_date,
            "filter_date": filter_date,
            "photographer": photographer,
            "camera_model": camera_model,
            "multi_cam": multi_cam,
            "split_by_type": split_by_type,
            "skip_existing": skip_existing,
            "auto_eject": auto_eject,
            "auto_upload_drive": auto_upload_drive,
            "drive_folder_id": drive_folder_id,
            "drive_folder_name": drive_folder_name,
        }
        with self._queue_cond:
            was_busy = self._state["status"] in ("running", "paused")
            self._pending_queue.append(job_cfg)
            q_len = len(self._pending_queue)
            self._queue_cond.notify_all()
        self._emit_state()
        return {"ok": True, "queued": was_busy, "queue_length": q_len, "job_id": job_cfg["job_id"]}

    def _dispatch_loop(self) -> None:
        while True:
            with self._queue_cond:
                while not self._pending_queue:
                    if self._closed:
                        return
                    self._queue_cond.wait(timeout=1.0)
                if self._closed:
                    return
                cfg = self._pending_queue.pop(0)
                self._cancel_event.clear()
                self._pause_event.set()
                self._state.update({
                    "job_id": cfg["job_id"],
                    "status": "running",
                    "phase": f"Đang quét nguồn: {cfg['client_name']}...",
                    "completed_files": 0,
                    "total_files": 0,
                    "verified_files": 0,
                    "skipped_files": 0,
                    "renamed_files": 0,
                    "failed_files": 0,
                    "copied_bytes": 0,
                    "total_bytes": 0,
                    "percent": 0.0,
                    "speed_bps": 0.0,
                    "eta_sec": 0.0,
                    "current_file": "",
                    "primary_job_dir": "",
                    "backup_job_dir": "",
                    "report_path": "",
                    "error": "",
                })
            self._emit_state()
            self._run_job_worker(cfg)

    def _copy_and_verify_file(
        self,
        src_path: str,
        dst_primary: str,
        dst_backup: Optional[str],
        file_size: int,
        skip_existing: bool,
        on_bytes: Callable[[int], None],
    ) -> tuple[bool, bool, bool, str]:
        """Return (ok, was_skipped, was_renamed, status_text)."""
        was_renamed = False
        target_primary = dst_primary
        target_backup = dst_backup

        p_exists = os.path.isfile(target_primary)
        b_exists = (target_backup is None) or os.path.isfile(target_backup)
        if p_exists:
            same_size_p = os.path.getsize(target_primary) == file_size
            if skip_existing and same_size_p:
                # Verify real content hash before skipping so two cameras never lose a same-size collision
                src_fast = compute_xxh64(src_path, self._cancel_event, bypass_cache=False)
                dst_fast = compute_xxh64(target_primary, self._cancel_event, bypass_cache=False)
                if src_fast == dst_fast and (
                    b_exists and (
                        target_backup is None or (
                            os.path.getsize(target_backup) == file_size
                            and compute_xxh64(target_backup, self._cancel_event, bypass_cache=False) == src_fast
                        )
                    )
                ):
                    on_bytes(file_size)
                    return True, True, False, "OK (Skipped Verified Match)"

            # Target exists with different size or different content -> never overwrite, save as safe suffix
            target_primary = resolve_safe_conflict_path(target_primary)
            if target_backup:
                new_name = os.path.basename(target_primary)
                target_backup = os.path.join(os.path.dirname(target_backup), new_name)
                if os.path.exists(target_backup):
                    target_backup = resolve_safe_conflict_path(target_backup)
            was_renamed = True
            self._emit_log("warn", f"Trùng tên khác nội dung -> đổi tên an toàn thành {os.path.basename(target_primary)}")

        os.makedirs(os.path.dirname(target_primary), exist_ok=True)
        if target_backup:
            os.makedirs(os.path.dirname(target_backup), exist_ok=True)

        last_err = ""
        for attempt in range(1, MAX_VERIFY_RETRIES + 2):
            tmp_p = target_primary + ".df_tmp"
            tmp_b = (target_backup + ".df_tmp") if target_backup else None
            attempt_reported = 0
            try:
                src_hash = new_xxh64()
                b_q: Optional[queue.Queue[Optional[bytes]]] = queue.Queue(maxsize=4) if tmp_b else None
                b_err: list[BaseException] = []

                def _backup_writer() -> None:
                    assert tmp_b is not None and b_q is not None
                    try:
                        with open(tmp_b, "wb") as bf:
                            while True:
                                chunk_b = b_q.get()
                                if chunk_b is None:
                                    break
                                bf.write(chunk_b)
                            bf.flush()
                            os.fsync(bf.fileno())
                    except BaseException as ex:
                        b_err.append(ex)

                b_thread: Optional[threading.Thread] = None
                if tmp_b:
                    b_thread = threading.Thread(target=_backup_writer, daemon=True)
                    b_thread.start()

                try:
                    with open(src_path, "rb") as sf, open(tmp_p, "wb") as pf:
                        while True:
                            if self._cancel_event.is_set():
                                raise InterruptedError("Đã huỷ theo yêu cầu người dùng.")
                            self._pause_event.wait()
                            if self._cancel_event.is_set():
                                raise InterruptedError("Đã huỷ theo yêu cầu người dùng.")
                            chunk = sf.read(COPY_BUFFER_SIZE)
                            if not chunk:
                                break
                            src_hash.update(chunk)
                            if b_q is not None:
                                if b_err:
                                    raise b_err[0]
                                b_q.put(chunk)
                            pf.write(chunk)
                            n = len(chunk)
                            attempt_reported += n
                            on_bytes(n)
                        pf.flush()
                        os.fsync(pf.fileno())
                finally:
                    if b_q is not None:
                        try:
                            b_q.put(None, timeout=1.0)
                        except Exception:
                            pass
                    if b_thread is not None:
                        b_thread.join()

                if b_err:
                    raise b_err[0]

                expected_digest = src_hash.hexdigest()
                # Parallel uncached read-back xxHash64 verification
                if tmp_b:
                    with ThreadPoolExecutor(max_workers=2) as vpool:
                        fp = vpool.submit(compute_xxh64, tmp_p, self._cancel_event, True)
                        fb = vpool.submit(compute_xxh64, tmp_b, self._cancel_event, True)
                        if fp.result() != expected_digest:
                            raise IOError("Checksum xxHash64 ổ chính không khớp.")
                        if fb.result() != expected_digest:
                            raise IOError("Checksum xxHash64 ổ Backup không khớp.")
                else:
                    if compute_xxh64(tmp_p, self._cancel_event, bypass_cache=True) != expected_digest:
                        raise IOError("Checksum xxHash64 ổ chính không khớp.")

                try:
                    shutil.copystat(src_path, tmp_p)
                except Exception:
                    pass
                os.replace(tmp_p, target_primary)
                if tmp_b and target_backup:
                    try:
                        shutil.copystat(src_path, tmp_b)
                    except Exception:
                        pass
                    os.replace(tmp_b, target_backup)
                tag = "OK (Safe Rename + Verified)" if was_renamed else "OK (Verified xxHash64)"
                if attempt > 1:
                    tag = f"{tag} [Retry {attempt}]"
                return True, False, was_renamed, tag
            except InterruptedError:
                for t in (tmp_p, tmp_b):
                    if t and os.path.exists(t):
                        try:
                            os.remove(t)
                        except OSError:
                            pass
                raise
            except Exception as exc:
                last_err = str(exc)
                if attempt_reported:
                    on_bytes(-attempt_reported)
                for t in (tmp_p, tmp_b):
                    if t and os.path.exists(t):
                        try:
                            os.remove(t)
                        except OSError:
                            pass
                if attempt > MAX_VERIFY_RETRIES:
                    return False, False, was_renamed, last_err
                time.sleep(0.2)
        return False, False, was_renamed, last_err

    def _run_job_worker(self, cfg: dict[str, Any]) -> None:
        WAKE_LOCK.acquire("ingest")
        start_ts = time.monotonic()
        results_log: list[str] = []
        try:
            scan = scan_card_source(cfg["source"])
            if not scan.get("ok"):
                raise RuntimeError(scan.get("error") or "Không đọc được nguồn thẻ nhớ.")

            items: list[tuple[str, str, int, str]] = []
            for dirpath, dirnames, filenames in os.walk(cfg["source"]):
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d.lower() not in IGNORED_DIR_NAMES]
                for fname in filenames:
                    if not is_media_file(fname):
                        continue
                    full = os.path.join(dirpath, fname)
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    if cfg["filter_date"]:
                        fdate = date.fromtimestamp(st.st_mtime).isoformat()
                        if fdate != cfg["filter_date"]:
                            continue
                    items.append((full, fname, int(st.st_size), get_media_subfolder(fname)))

            if not items:
                raise RuntimeError("Không tìm thấy file ảnh/video hợp lệ nào để chép.")

            primary_job_root = build_job_root_dir(
                cfg["primary_root"],
                cfg["shoot_date"],
                cfg["client_name"],
                cfg["enable_job_type"],
                cfg["job_type"],
            )
            primary_media_dir = build_job_dest_dir(
                cfg["primary_root"],
                cfg["shoot_date"],
                cfg["client_name"],
                cfg["enable_job_type"],
                cfg["job_type"],
                cfg["multi_cam"],
                cfg["photographer"],
                cfg["camera_model"] or (scan.get("exif") or {}).get("model", ""),
            )
            backup_media_dir = (
                build_job_dest_dir(
                    cfg["backup_root"],
                    cfg["shoot_date"],
                    cfg["client_name"],
                    cfg["enable_job_type"],
                    cfg["job_type"],
                    cfg["multi_cam"],
                    cfg["photographer"],
                    cfg["camera_model"] or (scan.get("exif") or {}).get("model", ""),
                )
                if cfg["enable_backup"]
                else ""
            )

            total_bytes = sum(x[2] for x in items)
            needed_primary = 0
            needed_backup = 0
            for _, fname, sz, kind in items:
                sub = kind if cfg["split_by_type"] else ""
                p_dst = os.path.join(primary_media_dir, sub, fname) if sub else os.path.join(primary_media_dir, fname)
                if not (cfg["skip_existing"] and os.path.isfile(p_dst) and os.path.getsize(p_dst) == sz):
                    needed_primary += sz
                if backup_media_dir:
                    b_dst = os.path.join(backup_media_dir, sub, fname) if sub else os.path.join(backup_media_dir, fname)
                    if not (cfg["skip_existing"] and os.path.isfile(b_dst) and os.path.getsize(b_dst) == sz):
                        needed_backup += sz

            os.makedirs(primary_media_dir, exist_ok=True)
            p_space = get_local_disk_space(primary_media_dir)
            if p_space.get("ok") and needed_primary > int(p_space.get("free") or 0):
                raise RuntimeError(
                    f"Ổ chính không đủ dung lượng: cần {format_bytes_vi(needed_primary)}, "
                    f"còn trống {format_bytes_vi(p_space.get('free', 0))}."
                )
            if backup_media_dir:
                os.makedirs(backup_media_dir, exist_ok=True)
                b_space = get_local_disk_space(backup_media_dir)
                if b_space.get("ok") and needed_backup > int(b_space.get("free") or 0):
                    raise RuntimeError(
                        f"Ổ Backup không đủ dung lượng: cần {format_bytes_vi(needed_backup)}, "
                        f"còn trống {format_bytes_vi(b_space.get('free', 0))}."
                    )

            with self._lock:
                self._state.update({
                    "total_files": len(items),
                    "total_bytes": total_bytes,
                    "primary_job_dir": primary_job_root,
                    "backup_job_dir": backup_media_dir,
                    "phase": f"Đang chép & kiểm tra xxHash64 ({cfg['client_name']})...",
                })
            self._emit_state()
            self._emit_log("info", f"Bắt đầu đổ {len(items)} file ({format_bytes_vi(total_bytes)}) -> {primary_media_dir}")

            copied_bytes = 0
            completed = 0
            verified = 0
            skipped = 0
            renamed = 0
            failed = 0
            last_emit = 0.0

            def _report_bytes(delta: int) -> None:
                nonlocal copied_bytes, last_emit
                copied_bytes = max(0, copied_bytes + delta)
                now = time.monotonic()
                if now - last_emit >= 0.2:
                    last_emit = now
                    elapsed = max(0.05, now - start_ts)
                    speed = copied_bytes / elapsed
                    eta = estimate_eta_seconds(max(0, total_bytes - copied_bytes), speed, copied_bytes, elapsed)
                    pct = round(min(100.0, (copied_bytes / max(1, total_bytes)) * 100.0), 1)
                    with self._lock:
                        self._state.update({
                            "copied_bytes": copied_bytes,
                            "percent": pct,
                            "speed_bps": speed,
                            "eta_sec": eta,
                        })
                    self._emit_state()

            for src_path, fname, sz, kind in items:
                if self._cancel_event.is_set():
                    raise InterruptedError("Đã huỷ theo yêu cầu người dùng.")
                with self._lock:
                    self._state["current_file"] = fname
                sub = kind if cfg["split_by_type"] else ""
                p_dst = os.path.join(primary_media_dir, sub, fname) if sub else os.path.join(primary_media_dir, fname)
                b_dst = (os.path.join(backup_media_dir, sub, fname) if sub else os.path.join(backup_media_dir, fname)) if backup_media_dir else None

                ok, was_skipped, was_renamed, status_text = self._copy_and_verify_file(
                    src_path, p_dst, b_dst, sz, cfg["skip_existing"], _report_bytes
                )
                completed += 1
                if ok:
                    verified += 1
                    if was_skipped:
                        skipped += 1
                    if was_renamed:
                        renamed += 1
                else:
                    failed += 1
                    self._emit_log("error", f"Lỗi file {fname}: {status_text}")

                results_log.append(f"{fname:34s} | {format_bytes_vi(sz):>10s} | {status_text}")
                elapsed = max(0.05, time.monotonic() - start_ts)
                speed = copied_bytes / elapsed
                pct = round(min(100.0, (copied_bytes / max(1, total_bytes)) * 100.0), 1)
                with self._lock:
                    self._state.update({
                        "completed_files": completed,
                        "verified_files": verified,
                        "skipped_files": skipped,
                        "renamed_files": renamed,
                        "failed_files": failed,
                        "copied_bytes": copied_bytes,
                        "percent": pct,
                        "speed_bps": speed,
                        "eta_sec": estimate_eta_seconds(max(0, total_bytes - copied_bytes), speed, copied_bytes, elapsed),
                    })
                self._emit_state()

            report_path = os.path.join(primary_job_root, "ingest_report.txt")
            try:
                job_label = cfg["job_type"] if (cfg["enable_job_type"] and cfg["job_type"]) else "Tắt (Không gắn loại job)"
                lines = [
                    "BÁO CÁO ĐỔ THẺ & KIỂM TRA TOÀN VẸN xxHash64 (DriveFlow)",
                    "=" * 78,
                    f"Thời gian hoàn tất : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                    f"Nguồn thẻ          : {cfg['source']}",
                    f"Thư mục Job        : {primary_job_root}",
                    f"Thư mục ảnh        : {primary_media_dir}",
                    f"Thư mục Backup     : {backup_media_dir or 'Không bật'}",
                    f"Tên khách          : {cfg['client_name']}",
                    f"Loại Job           : {job_label}",
                    f"Ngày chụp          : {cfg['shoot_date']}",
                    f"Thợ chụp           : {cfg['photographer'] or 'N/A'}",
                    f"Tổng file          : {verified}/{len(items)} OK (Trùng bỏ qua: {skipped}, Đổi tên tránh đè: {renamed}, Lỗi: {failed})",
                    "-" * 78,
                    *results_log[:5000],
                ]
                Path(report_path).write_text("\n".join(lines), encoding="utf-8")
            except Exception:
                report_path = ""

            eject_msg = ""
            # Only eject if no pending queued job still reads from the same source root
            with self._lock:
                same_src_queued = any(q["source"] == cfg["source"] for q in self._pending_queue)
            if cfg["auto_eject"] and failed == 0 and not same_src_queued:
                ej_ok, ej_txt = eject_drive(cfg["source"])
                eject_msg = f" • {ej_txt}"
                self._emit_log("info" if ej_ok else "warn", ej_txt)

            elapsed_total = max(0.1, time.monotonic() - start_ts)
            avg_speed = copied_bytes / elapsed_total
            phase_msg = (
                f"Hoàn tất {verified}/{len(items)} file ({format_bytes_vi(total_bytes)})"
                f" • TB {format_bytes_vi(avg_speed)}/s{eject_msg}"
            )
            hist_entry = {
                "id": cfg["job_id"],
                "completed_at": datetime.now().strftime("%d/%m/%Y %H:%M"),
                "client_name": cfg["client_name"],
                "job_type": cfg["job_type"] if cfg["enable_job_type"] else "",
                "shoot_date": cfg["shoot_date"],
                "photographer": cfg["photographer"],
                "total_files": len(items),
                "verified_files": verified,
                "renamed_files": renamed,
                "failed_files": failed,
                "total_bytes_text": format_bytes_vi(total_bytes),
                "primary_dir": primary_job_root,
                "backup_dir": backup_media_dir,
            }
            with self._lock:
                self._state.update({
                    "status": "done" if failed == 0 else "error",
                    "phase": phase_msg,
                    "percent": 100.0,
                    "eta_sec": 0.0,
                    "current_file": "",
                    "report_path": report_path,
                    "error": f"Có {failed} file lỗi khi kiểm tra checksum." if failed else "",
                })
                self._history.insert(0, hist_entry)
                self._history = self._history[:MAX_HISTORY_ENTRIES]
            self._save_history()
            self._emit_state()
            self._emit_log("info", phase_msg)

            if failed == 0 and cfg.get("auto_upload_drive") and self._on_job_done is not None:
                try:
                    self._on_job_done({
                        "primary_job_dir": primary_job_root,
                        "client_name": cfg["client_name"],
                        "drive_folder_id": cfg.get("drive_folder_id") or "root",
                        "drive_folder_name": cfg.get("drive_folder_name") or "My Drive",
                    })
                except Exception as ex:
                    self._emit_log("warn", f"Không thể tự đẩy lên Drive: {ex}")

            if self._get_settings().get("notify_on_done", True):
                notify_desktop("DriveFlow — Đổ thẻ hoàn tất", f"{cfg['client_name']}: {verified}/{len(items)} file OK.")

        except InterruptedError:
            with self._lock:
                self._state.update({
                    "status": "cancelled",
                    "phase": "Đã huỷ tiến trình đổ thẻ.",
                    "eta_sec": 0.0,
                    "current_file": "",
                })
            self._emit_state()
            self._emit_log("warn", "Đã huỷ tiến trình đổ thẻ nhớ.")
        except Exception as exc:
            err = str(exc)
            with self._lock:
                self._state.update({
                    "status": "error",
                    "phase": f"Lỗi: {err}",
                    "eta_sec": 0.0,
                    "current_file": "",
                    "error": err,
                })
            self._emit_state()
            self._emit_log("error", f"Lỗi đổ thẻ: {err}")
        finally:
            WAKE_LOCK.release("ingest")
