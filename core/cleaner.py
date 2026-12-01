"""Google Drive Storage Analyzer & MD5 Duplicate Cleaner."""

from __future__ import annotations

import gzip
import json
import os
import random
import threading
import time
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from core.config import FOLDER_MIME, format_network_error_vi, get_config_dir, maybe_enable_ipv4_fallback
from core.drive_auth import DriveAuthManager

_IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff",
    ".nef", ".cr2", ".cr3", ".arw", ".dng", ".raf", ".orf", ".rw2", ".srw", ".pef", ".psd", ".psb",
}
_VIDEO_EXTS = {
    ".mp4", ".mov", ".mkv", ".avi", ".wmv", ".flv", ".webm", ".m4v", ".mts", ".m2ts", ".r3d", ".braw",
}
_ARCHIVE_EXTS = {
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso", ".dmg",
}


def _fold_search_text(text: str) -> str:
    """Lowercase and strip Vietnamese/Unicode diacritics for forgiving search matching."""
    if not text:
        return ""
    s = text.replace("đ", "d").replace("Đ", "d").lower()
    decomposed = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def classify_file_category(name: str, mime_type: str = "") -> tuple[str, str]:
    """Return (category_key, Vietnamese label) based on file extension / MIME type."""
    ext = os.path.splitext((name or "").lower())[1]
    mime = (mime_type or "").lower()
    if ext in _IMAGE_EXTS or mime.startswith("image/"):
        return "images", "Ảnh & RAW"
    if ext in _VIDEO_EXTS or mime.startswith("video/"):
        return "videos", "Video"
    if ext in _ARCHIVE_EXTS:
        return "archives", "File nén"
    return "others", "Tài liệu & Khác"


def analyze_drive_items(
    raw_items: list[dict[str, Any]],
    quota_info: Optional[dict[str, Any]] = None,
    root_id: Optional[str] = None,
) -> dict[str, Any]:
    """
    Analyze raw Google Drive file & folder metadata into storage insights and MD5 duplicate groups.
    Pure in-memory transformation — makes zero network calls.
    """
    quota = quota_info or {}
    limit = int(quota.get("limit") or 0)
    used_total = int(quota.get("usage") or 0)
    used_drive = int(quota.get("usageInDrive") or 0)
    trash_bytes = int(quota.get("usageInDriveTrash") or 0)

    folders: dict[str, dict[str, Any]] = {}
    files: list[dict[str, Any]] = []

    for it in raw_items:
        if it.get("trashed"):
            continue
        fid = it.get("id")
        if not fid:
            continue
        mime = it.get("mimeType") or ""
        if mime == FOLDER_MIME:
            folders[fid] = {
                "id": fid,
                "name": it.get("name") or fid,
                "parents": list(it.get("parents") or []),
                "modified_time": (it.get("modifiedTime") or "")[:10],
            }
        else:
            files.append(it)

    path_cache: dict[str, str] = {}

    def resolve_folder_path(folder_id: str) -> str:
        if not folder_id or folder_id == root_id:
            return "My Drive"
        if folder_id in path_cache:
            return path_cache[folder_id]
        parts: list[str] = []
        seen: set[str] = set()
        cur: Optional[str] = folder_id
        reached_known_root = False
        while cur and cur not in seen:
            seen.add(cur)
            if cur == root_id:
                reached_known_root = True
                break
            node = folders.get(cur)
            if not node:
                break
            parts.append(node["name"])
            parents = node.get("parents") or []
            cur = parents[0] if parents else None
            if not cur:
                reached_known_root = True
                break
        parts.reverse()
        prefix = "My Drive" if (reached_known_root or not root_id) else "Thư mục"
        resolved = f"{prefix} / " + " / ".join(parts) if parts else "My Drive"
        path_cache[folder_id] = resolved
        return resolved

    cat_totals: dict[str, dict[str, Any]] = {
        "images": {"key": "images", "label": "Ảnh & RAW", "count": 0, "bytes": 0},
        "videos": {"key": "videos", "label": "Video", "count": 0, "bytes": 0},
        "archives": {"key": "archives", "label": "File nén", "count": 0, "bytes": 0},
        "others": {"key": "others", "label": "Tài liệu & Khác", "count": 0, "bytes": 0},
    }

    folder_bytes: dict[str, int] = defaultdict(int)
    folder_file_counts: dict[str, int] = defaultdict(int)
    dup_buckets: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    normalized_files: list[dict[str, Any]] = []

    for f in files:
        fid = f["id"]
        name = f.get("name") or fid
        size = int(f.get("size") or f.get("quotaBytesUsed") or 0)
        mime = f.get("mimeType") or ""
        md5 = (f.get("md5Checksum") or "").lower().strip()
        parents = list(f.get("parents") or [])
        parent_id = parents[0] if parents else ""
        folder_path = resolve_folder_path(parent_id)
        mod_full = f.get("modifiedTime") or ""
        cat_key, cat_label = classify_file_category(name, mime)

        cat_totals[cat_key]["count"] += 1
        cat_totals[cat_key]["bytes"] += size

        entry = {
            "id": fid,
            "name": name,
            "size": size,
            "mime_type": mime,
            "md5": md5,
            "parent_id": parent_id,
            "folder_path": folder_path,
            "modified_time": mod_full[:10],
            "modified_full": mod_full,
            "category": cat_label,
            "web_link": f.get("webViewLink") or f"https://drive.google.com/open?id={fid}",
            "thumbnail": f.get("thumbnailLink") or "",
        }
        normalized_files.append(entry)

        if md5 and size > 0:
            dup_buckets[(md5, size)].append(entry)

        # Aggregate recursive folder sizes upward along primary parent chain
        if size > 0 and parent_id:
            visited: set[str] = set()
            anc: Optional[str] = parent_id
            while anc and anc in folders and anc not in visited:
                visited.add(anc)
                folder_bytes[anc] += size
                folder_file_counts[anc] += 1
                p_list = folders[anc].get("parents") or []
                anc = p_list[0] if p_list else None

    # Build MD5 duplicate groups (sorted by most reclaimable GB first)
    duplicate_groups: list[dict[str, Any]] = []
    duplicate_extra_files = 0
    reclaimable_bytes = 0

    for (md5, size), grp in dup_buckets.items():
        if len(grp) < 2:
            continue
        # Keep the oldest / shortest-path item by default
        sorted_grp = sorted(
            grp,
            key=lambda x: (x.get("modified_full") or "9999", len(x.get("folder_path") or ""), x["id"]),
        )
        reclaim = size * (len(sorted_grp) - 1)
        reclaimable_bytes += reclaim
        duplicate_extra_files += len(sorted_grp) - 1
        duplicate_groups.append(
            {
                "group_id": f"{md5}_{size}",
                "md5": md5,
                "size": size,
                "count": len(sorted_grp),
                "reclaimable_bytes": reclaim,
                "keep_id": sorted_grp[0]["id"],
                "items": sorted_grp,
            }
        )

    duplicate_groups.sort(key=lambda g: g["reclaimable_bytes"], reverse=True)

    # Top heaviest files
    top_files = sorted(
        (x for x in normalized_files if x["size"] > 0),
        key=lambda x: x["size"],
        reverse=True,
    )[:120]

    # Top heaviest folders
    top_folders_raw = []
    for fid, total_b in folder_bytes.items():
        if total_b <= 0 or fid not in folders:
            continue
        fmeta = folders[fid]
        top_folders_raw.append(
            {
                "id": fid,
                "name": fmeta["name"],
                "path": resolve_folder_path(fid),
                "bytes": total_b,
                "file_count": folder_file_counts.get(fid, 0),
                "modified_time": fmeta.get("modified_time", ""),
            }
        )
    top_folders = sorted(
        top_folders_raw,
        key=lambda x: (-x["bytes"], x["path"].count("/"), x["name"].lower()),
    )[:80]

    if not used_drive:
        used_drive = sum(x["size"] for x in normalized_files)
    if not used_total:
        used_total = used_drive + trash_bytes
    free_bytes = max(0, limit - used_total) if limit > 0 else 0

    return {
        "scanned_at": time.strftime("%H:%M:%S %d/%m/%Y"),
        "summary": {
            "limit": limit,
            "used_total": used_total,
            "used_drive": used_drive,
            "trash_bytes": trash_bytes,
            "free_bytes": free_bytes,
            "total_files": len(normalized_files),
            "total_folders": len(folders),
            "duplicate_groups_count": len(duplicate_groups),
            "duplicate_extra_files": duplicate_extra_files,
            "reclaimable_bytes": reclaimable_bytes,
        },
        "categories": list(cat_totals.values()),
        "duplicate_groups": duplicate_groups[:2000],
        "top_files": top_files,
        "top_folders": top_folders,
    }


class DriveCleaner:
    """Scans Google Drive storage, detects exact MD5 duplicates, and safely trashes unwanted files."""

    def __init__(
        self,
        auth: DriveAuthManager,
        on_event: Callable[[str, Any], None],
        cache_path: Optional[Path] = None,
    ) -> None:
        self.auth = auth
        self.on_event = on_event
        self._lock = threading.Lock()
        self._thread_local = threading.local()
        self._scanning = False
        self._cancel_event = threading.Event()
        self._raw_items: list[dict[str, Any]] = []
        self._quota_info: dict[str, Any] = {}
        self._root_id: Optional[str] = None
        self._last_result: Optional[dict[str, Any]] = None
        cfg_dir = getattr(auth, "config_dir", None) or get_config_dir()
        self._cache_path = Path(cache_path) if cache_path is not None else (cfg_dir / "cleaner_cache.json.gz")
        self._cache_loaded = False

    def _save_cache(
        self,
        raw_items: list[dict[str, Any]],
        quota_info: dict[str, Any],
        root_id: Optional[str],
        result: Optional[dict[str, Any]],
    ) -> None:
        if not result:
            return
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._cache_path.with_name(f"{self._cache_path.name}.tmp")
            payload = {
                "version": 1,
                "root_id": root_id,
                "quota_info": quota_info,
                "raw_items": raw_items,
                "result": result,
            }
            with gzip.open(tmp_path, "wt", encoding="utf-8", compresslevel=4) as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp_path, self._cache_path)
        except Exception:
            pass

    def _ensure_cache_loaded(self) -> None:
        with self._lock:
            if self._cache_loaded or self._last_result is not None:
                self._cache_loaded = True
                return
            self._cache_loaded = True
            cache_file = self._cache_path
        if not cache_file.exists():
            return
        try:
            with gzip.open(cache_file, "rt", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return
            result = data.get("result")
            if not isinstance(result, dict):
                return
            with self._lock:
                if self._last_result is not None:
                    return
                self._raw_items = list(data.get("raw_items") or [])
                self._quota_info = dict(data.get("quota_info") or {})
                self._root_id = data.get("root_id")
                self._last_result = result
        except Exception:
            pass

    def clear_cache(self) -> None:
        with self._lock:
            self._raw_items = []
            self._quota_info = {}
            self._root_id = None
            self._last_result = None
            self._cache_loaded = True
            cache_file = self._cache_path
        try:
            cache_file.unlink(missing_ok=True)
        except Exception:
            pass

    def _get_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            self._thread_local.session = sess
        return sess

    def _api_request(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        sess = self._get_session()
        url = f"https://www.googleapis.com/drive/v3/{path.lstrip('/')}"
        last_exc: Optional[Exception] = None

        for attempt in range(4):
            if self._cancel_event.is_set() and method == "GET":
                raise RuntimeError("Đã dừng quét dung lượng.")
            try:
                token = self.auth.get_access_token()
                if not token:
                    raise RuntimeError("Vui lòng kết nối Google Drive trước khi quét dung lượng.")
                headers = {"Authorization": f"Bearer {token}"}
                resp = sess.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=(10, 35),
                )
                if resp.status_code == 401:
                    self.auth.force_refresh_token()
                    raise RuntimeError("HTTP 401 (đang làm mới token)")
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise RuntimeError(f"HTTP {resp.status_code}")
                resp.raise_for_status()
                return resp.json() if resp.content else {}
            except Exception as exc:
                last_exc = exc
                maybe_enable_ipv4_fallback(exc)
                if attempt < 3:
                    time.sleep((1.2 ** attempt) + random.uniform(0.1, 0.4))
                    continue
                raise RuntimeError(format_network_error_vi(exc)) from exc

        assert last_exc is not None
        raise last_exc

    def get_last_result(self) -> Optional[dict[str, Any]]:
        self._ensure_cache_loaded()
        with self._lock:
            return self._last_result

    def is_scanning(self) -> bool:
        with self._lock:
            return self._scanning

    def cancel_scan(self) -> None:
        self._cancel_event.set()

    def start_scan(self) -> dict[str, Any]:
        if not self.auth.get_access_token():
            return {"ok": False, "error": "Chưa kết nối tài khoản Google Drive."}
        with self._lock:
            if self._scanning:
                return {"ok": False, "error": "Đang quét dung lượng, vui lòng chờ..."}
            self._scanning = True
            self._cancel_event.clear()

        def _worker() -> None:
            try:
                self.on_event("cleaner_state", {"stage": "scanning", "scanned": 0})
                about = self._api_request("GET", "about", params={"fields": "storageQuota"})
                quota = about.get("storageQuota") or {}
                root_meta = self._api_request("GET", "files/root", params={"fields": "id"})
                root_id = root_meta.get("id")

                items: list[dict[str, Any]] = []
                page_token: Optional[str] = None
                while True:
                    if self._cancel_event.is_set():
                        self.on_event("cleaner_state", {"stage": "cancelled"})
                        return
                    params: dict[str, Any] = {
                        "q": "trashed = false and 'me' in owners",
                        "fields": "nextPageToken, files(id, name, mimeType, size, quotaBytesUsed, md5Checksum, parents, modifiedTime, thumbnailLink, webViewLink)",
                        "pageSize": 1000,
                        "supportsAllDrives": "true",
                        "includeItemsFromAllDrives": "true",
                    }
                    if page_token:
                        params["pageToken"] = page_token
                    resp = self._api_request("GET", "files", params=params)
                    batch = resp.get("files") or []
                    items.extend(batch)
                    self.on_event(
                        "cleaner_state",
                        {"stage": "scanning", "scanned": len(items)},
                    )
                    page_token = resp.get("nextPageToken")
                    if not page_token:
                        break

                result = analyze_drive_items(items, quota_info=quota, root_id=root_id)
                with self._lock:
                    self._raw_items = items
                    self._quota_info = quota
                    self._root_id = root_id
                    self._last_result = result
                    self._cache_loaded = True
                self._save_cache(items, quota, root_id, result)
                self.on_event("cleaner_state", {"stage": "done", "result": result})
            except Exception as exc:
                self.on_event("cleaner_state", {"stage": "error", "error": str(exc)})
            finally:
                with self._lock:
                    self._scanning = False

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True}

    def trash_files(self, file_ids: list[str]) -> dict[str, Any]:
        ids = [fid for fid in (file_ids or []) if fid]
        if not ids:
            return {"ok": False, "error": "Chưa chọn mục nào."}

        def _worker() -> None:
            self._ensure_cache_loaded()
            self.on_event(
                "cleaner_state",
                {"stage": "trashing", "done": 0, "total": len(ids)},
            )
            trashed_ids: set[str] = set()
            trashed_bytes = 0
            err_msg = ""
            size_map = {it.get("id"): int(it.get("size") or it.get("quotaBytesUsed") or 0) for it in self._raw_items}

            def _trash_one(fid: str) -> tuple[str, bool, str]:
                try:
                    self._api_request(
                        "PATCH",
                        f"files/{fid}",
                        params={"supportsAllDrives": "true"},
                        json_body={"trashed": True},
                    )
                    return fid, True, ""
                except Exception as exc:
                    return fid, False, str(exc)

            done = 0
            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(_trash_one, fid) for fid in ids]
                for fut in as_completed(futs):
                    fid, ok, err = fut.result()
                    done += 1
                    if ok:
                        trashed_ids.add(fid)
                        trashed_bytes += size_map.get(fid, 0)
                    elif err:
                        err_msg = err
                    self.on_event(
                        "cleaner_state",
                        {"stage": "trashing", "done": done, "total": len(ids)},
                    )

            with self._lock:
                if trashed_ids and self._raw_items:
                    self._raw_items = [it for it in self._raw_items if it.get("id") not in trashed_ids]
                    if self._quota_info:
                        old_trash = int(self._quota_info.get("usageInDriveTrash") or 0)
                        old_drive = int(self._quota_info.get("usageInDrive") or 0)
                        self._quota_info["usageInDriveTrash"] = old_trash + trashed_bytes
                        self._quota_info["usageInDrive"] = max(0, old_drive - trashed_bytes)
                    self._last_result = analyze_drive_items(
                        self._raw_items, quota_info=self._quota_info, root_id=self._root_id
                    )
                updated_res = self._last_result
                snap_items = list(self._raw_items)
                snap_quota = dict(self._quota_info)
                snap_root = self._root_id

            if trashed_ids and updated_res:
                self._save_cache(snap_items, snap_quota, snap_root, updated_res)

            self.on_event(
                "cleaner_state",
                {
                    "stage": "trash_done",
                    "trashed_count": len(trashed_ids),
                    "trashed_bytes": trashed_bytes,
                    "error": err_msg,
                    "result": updated_res,
                },
            )

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True}

    def empty_trash(self) -> dict[str, Any]:
        self._ensure_cache_loaded()
        try:
            self._api_request("DELETE", "files/trash")
            with self._lock:
                if self._quota_info:
                    tr = int(self._quota_info.get("usageInDriveTrash") or 0)
                    ut = int(self._quota_info.get("usage") or 0)
                    self._quota_info["usageInDriveTrash"] = 0
                    self._quota_info["usage"] = max(0, ut - tr)
                if self._raw_items:
                    self._last_result = analyze_drive_items(
                        self._raw_items, quota_info=self._quota_info, root_id=self._root_id
                    )
                updated_res = self._last_result
                snap_items = list(self._raw_items)
                snap_quota = dict(self._quota_info)
                snap_root = self._root_id

            if updated_res:
                self._save_cache(snap_items, snap_quota, snap_root, updated_res)
            return {"ok": True, "result": updated_res}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def search_cached_items(self, query: str, limit: int = 300) -> dict[str, Any]:
        """Instant offline search across cached Google Drive scan metadata."""
        self._ensure_cache_loaded()
        with self._lock:
            raw_items = list(self._raw_items)
            root_id = self._root_id
            scanned_at = (self._last_result or {}).get("scanned_at") or ""

        if not raw_items:
            return {
                "has_cache": False,
                "scanned_at": "",
                "total_indexed": 0,
                "total_matches": 0,
                "items": [],
            }

        folders: dict[str, dict[str, Any]] = {}
        active_items: list[dict[str, Any]] = []
        for it in raw_items:
            if it.get("trashed") or not it.get("id"):
                continue
            active_items.append(it)
            if (it.get("mimeType") or "") == FOLDER_MIME:
                folders[it["id"]] = it

        trail_cache: dict[str, tuple[str, list[dict[str, str]]]] = {}

        def resolve_location(parent_id: str) -> tuple[str, list[dict[str, str]]]:
            if not parent_id or parent_id == "root" or parent_id == root_id:
                return "My Drive", [{"id": "root", "name": "My Drive"}]
            if parent_id in trail_cache:
                return trail_cache[parent_id]

            chain: list[dict[str, str]] = []
            seen: set[str] = set()
            cur: Optional[str] = parent_id
            reached_root = False
            while cur and cur not in seen:
                seen.add(cur)
                if cur == root_id:
                    reached_root = True
                    break
                node = folders.get(cur)
                if not node:
                    break
                chain.append({"id": cur, "name": node.get("name") or cur})
                parents = node.get("parents") or []
                cur = parents[0] if parents else None
                if not cur:
                    reached_root = True
                    break
            chain.reverse()
            if reached_root or not root_id:
                crumbs = [{"id": "root", "name": "My Drive"}] + chain
                path_str = "My Drive" + ((" / " + " / ".join(c["name"] for c in chain)) if chain else "")
            else:
                crumbs = chain or [{"id": "root", "name": "My Drive"}]
                path_str = " / ".join(c["name"] for c in chain) if chain else "My Drive"
            trail_cache[parent_id] = (path_str, crumbs)
            return path_str, crumbs

        q_raw = (query or "").strip().lower()
        q_folded = _fold_search_text(q_raw)
        tokens_folded = [t for t in q_folded.split() if t]
        tokens_raw = [t for t in q_raw.split() if t]

        matches: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
        for it in active_items:
            name = it.get("name") or it["id"]
            name_low = name.lower()
            name_folded = _fold_search_text(name)

            if tokens_folded:
                if not all(tok in name_folded for tok in tokens_folded):
                    continue
                if name_low == q_raw or name_folded == q_folded:
                    rank = 0
                elif name_low.startswith(q_raw) or name_folded.startswith(q_folded):
                    rank = 1
                elif all(tok in name_low for tok in tokens_raw):
                    rank = 2
                else:
                    rank = 3
            else:
                rank = 2

            mime = it.get("mimeType") or ""
            is_folder = mime == FOLDER_MIME
            parents = list(it.get("parents") or [])
            parent_id = parents[0] if parents else ""
            if parent_id == root_id:
                parent_id = "root"
            folder_path, breadcrumbs = resolve_location(parent_id)

            entry = {
                "id": it["id"],
                "name": name,
                "mimeType": mime,
                "is_folder": is_folder,
                "size": int(it.get("size") or it.get("quotaBytesUsed") or 0),
                "modifiedTime": (it.get("modifiedTime") or "")[:16].replace("T", " "),
                "webViewLink": it.get("webViewLink") or f"https://drive.google.com/open?id={it['id']}",
                "shared": bool(it.get("shared", False)),
                "thumbnailLink": it.get("thumbnailLink") or "",
                "hasThumbnail": bool(it.get("thumbnailLink")),
                "parent_id": parent_id or "root",
                "folder_path": folder_path,
                "breadcrumbs": breadcrumbs,
                "from_cache": True,
            }
            matches.append(((rank, 0 if is_folder else 1, name_low), entry))

        matches.sort(key=lambda x: x[0])
        total_matches = len(matches)
        capped = [m[1] for m in matches[: max(1, limit)]]

        return {
            "has_cache": True,
            "scanned_at": scanned_at,
            "total_indexed": len(active_items),
            "total_matches": total_matches,
            "items": capped,
        }

    def sync_cache_rename(self, file_id: str, new_name: str) -> None:
        """Keep cached scan in sync when an item is renamed in Explorer."""
        self._ensure_cache_loaded()
        changed = False
        with self._lock:
            if not self._raw_items:
                return
            for it in self._raw_items:
                if it.get("id") == file_id:
                    it["name"] = new_name
                    changed = True
                    break
            if changed:
                self._last_result = analyze_drive_items(
                    self._raw_items, quota_info=self._quota_info, root_id=self._root_id
                )
            snap_items = list(self._raw_items)
            snap_quota = dict(self._quota_info)
            snap_root = self._root_id
            snap_res = self._last_result
        if changed and snap_res:
            self._save_cache(snap_items, snap_quota, snap_root, snap_res)

    def sync_cache_trash(self, file_ids: list[str]) -> None:
        """Keep cached scan in sync when items are trashed in Explorer."""
        ids = {x for x in (file_ids or []) if x}
        if not ids:
            return
        self._ensure_cache_loaded()
        changed = False
        with self._lock:
            if not self._raw_items:
                return
            before = len(self._raw_items)
            self._raw_items = [it for it in self._raw_items if it.get("id") not in ids]
            changed = len(self._raw_items) != before
            if changed:
                self._last_result = analyze_drive_items(
                    self._raw_items, quota_info=self._quota_info, root_id=self._root_id
                )
            snap_items = list(self._raw_items)
            snap_quota = dict(self._quota_info)
            snap_root = self._root_id
            snap_res = self._last_result
        if changed and snap_res:
            self._save_cache(snap_items, snap_quota, snap_root, snap_res)

    def sync_cache_add_folder(self, folder: dict[str, Any], parent_id: str) -> None:
        """Keep cached scan in sync when a new folder is created in Explorer."""
        if not folder or not folder.get("id"):
            return
        self._ensure_cache_loaded()
        with self._lock:
            if not self._raw_items:
                return
            resolved_parent = self._root_id if parent_id == "root" and self._root_id else parent_id
            self._raw_items.append(
                {
                    "id": folder["id"],
                    "name": folder.get("name") or folder["id"],
                    "mimeType": FOLDER_MIME,
                    "size": 0,
                    "parents": [resolved_parent] if resolved_parent else [],
                    "modifiedTime": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
                    "webViewLink": folder.get("webViewLink") or f"https://drive.google.com/open?id={folder['id']}",
                }
            )
            self._last_result = analyze_drive_items(
                self._raw_items, quota_info=self._quota_info, root_id=self._root_id
            )
            snap_items = list(self._raw_items)
            snap_quota = dict(self._quota_info)
            snap_root = self._root_id
            snap_res = self._last_result
        if snap_res:
            self._save_cache(snap_items, snap_quota, snap_root, snap_res)

    def sync_cache_move(self, file_ids: list[str], target_folder_id: str) -> None:
        """Keep cached scan in sync when items are moved in Explorer."""
        ids = {x for x in (file_ids or []) if x}
        if not ids:
            return
        self._ensure_cache_loaded()
        changed = False
        with self._lock:
            if not self._raw_items:
                return
            resolved_parent = self._root_id if target_folder_id == "root" and self._root_id else target_folder_id
            for it in self._raw_items:
                if it.get("id") in ids:
                    it["parents"] = [resolved_parent] if resolved_parent else []
                    changed = True
            if changed:
                self._last_result = analyze_drive_items(
                    self._raw_items, quota_info=self._quota_info, root_id=self._root_id
                )
            snap_items = list(self._raw_items)
            snap_quota = dict(self._quota_info)
            snap_root = self._root_id
            snap_res = self._last_result
        if changed and snap_res:
            self._save_cache(snap_items, snap_quota, snap_root, snap_res)
