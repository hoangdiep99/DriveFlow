"""GitHub Releases auto-update checker & 1-click Windows silent installer launcher."""

from __future__ import annotations

import os
import platform
import re
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from core.config import APP_VERSION, format_network_error_vi, maybe_enable_ipv4_fallback

GITHUB_REPO = "hoangdiep99/DriveFlow"
LANDING_PAGE_URL = "https://hoangdiep99.github.io/DriveFlow/"
R2_MIRROR_BASE = "https://pub-aee4bd130ff54b7b98e4ea7eb853fea5.r2.dev"


def parse_version(tag: str) -> tuple[int, ...]:
    """Parse a semver tag like 'v2.5.0' into a comparable integer tuple."""
    nums = re.findall(r"\d+", tag or "")
    return tuple(int(n) for n in nums) if nums else (0,)


def is_newer_version(latest_tag: str, current_version: str = APP_VERSION) -> bool:
    """Return True if latest_tag is strictly newer than current_version."""
    latest = parse_version(latest_tag)
    current = parse_version(current_version)
    max_len = max(len(latest), len(current))
    latest_padded = latest + (0,) * (max_len - len(latest))
    current_padded = current + (0,) * (max_len - len(current))
    return latest_padded > current_padded


def pick_download_url(assets: list[dict[str, Any]], fallback_url: str = LANDING_PAGE_URL) -> str:
    """Pick the best release asset URL for the current OS and CPU architecture."""
    system = platform.system()
    machine = (platform.machine() or "").lower()
    asset_map = {a.get("name", ""): a.get("browser_download_url", "") for a in assets}

    if system == "Windows":
        if asset_map.get("DriveFlow-Setup.exe"):
            return asset_map["DriveFlow-Setup.exe"]
        if asset_map.get("DriveFlow.exe"):
            return asset_map["DriveFlow.exe"]
    if system == "Darwin":
        if "arm" in machine or "aarch64" in machine:
            if asset_map.get("DriveFlow-macOS-arm64.dmg"):
                return asset_map["DriveFlow-macOS-arm64.dmg"]
        elif asset_map.get("DriveFlow-macOS-x86_64.dmg"):
            return asset_map["DriveFlow-macOS-x86_64.dmg"]
    return fallback_url


def pick_mirror_url(
    assets: list[dict[str, Any]], tag: str, mirror_base: str = R2_MIRROR_BASE
) -> str:
    """Return Cloudflare R2 mirror URL matching the best asset for this OS/arch, or empty string."""
    if not mirror_base or not tag:
        return ""
    gh_url = pick_download_url(assets, fallback_url="")
    if not gh_url:
        return ""
    filename = gh_url.rsplit("/", 1)[-1]
    return f"{mirror_base.rstrip('/')}/{tag}/{filename}"


def check_for_updates(current_version: str = APP_VERSION, timeout: int = 8) -> dict[str, Any]:
    """Query GitHub latest release and return update info."""
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    try:
        resp = requests.get(
            api_url,
            headers={"Accept": "application/vnd.github+json", "User-Agent": f"DriveFlow/{current_version}"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return {"ok": False, "has_update": False, "current_version": current_version}
        data = resp.json()
        latest_tag = data.get("tag_name") or ""
        has_update = is_newer_version(latest_tag, current_version)
        assets = data.get("assets") or []
        github_url = pick_download_url(assets, data.get("html_url") or LANDING_PAGE_URL)
        r2_url = pick_mirror_url(assets, latest_tag)
        download_url = r2_url or github_url
        can_auto_install = (
            platform.system() == "Windows" and download_url.lower().endswith("-setup.exe")
        )
        return {
            "ok": True,
            "has_update": has_update,
            "current_version": current_version,
            "latest_version": latest_tag.lstrip("v"),
            "tag": latest_tag,
            "download_url": download_url,
            "fallback_url": github_url,
            "can_auto_install": can_auto_install,
            "page_url": LANDING_PAGE_URL,
            "notes": (data.get("body") or "")[:300],
        }
    except Exception as exc:
        maybe_enable_ipv4_fallback(exc)
        return {
            "ok": False,
            "has_update": False,
            "current_version": current_version,
            "error": str(exc),
        }


def _download_installer_multistream(
    final_url: str,
    total: int,
    part: Path,
    streams: int = 8,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> bool:
    """Download installer using parallel HTTP Range streams. Returns False if server lacks Range support."""
    with open(part, "wb") as f:
        f.truncate(total)

    base = total // streams
    ranges = [
        (i * base, (total - 1) if i == streams - 1 else ((i + 1) * base - 1))
        for i in range(streams)
    ]
    prog_lock = threading.Lock()
    downloaded = [0]
    last_cb = [0.0]
    range_unsupported = threading.Event()

    def _fetch_segment(seg_start: int, seg_end: int) -> None:
        cur = seg_start
        sess = requests.Session()
        for seg_attempt in range(3):
            if range_unsupported.is_set():
                return
            try:
                with sess.get(
                    final_url,
                    headers={
                        "User-Agent": f"DriveFlow/{APP_VERSION}",
                        "Range": f"bytes={cur}-{seg_end}",
                    },
                    stream=True,
                    timeout=(10, 45),
                ) as resp:
                    if resp.status_code == 200:
                        range_unsupported.set()
                        return
                    if resp.status_code in (429, 500, 502, 503, 504):
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    resp.raise_for_status()

                    with open(part, "r+b", buffering=256 * 1024) as f:
                        f.seek(cur)
                        for chunk in resp.iter_content(chunk_size=131072):
                            if range_unsupported.is_set():
                                return
                            if not chunk:
                                continue
                            need = seg_end - cur + 1
                            if need <= 0:
                                break
                            if len(chunk) > need:
                                chunk = chunk[:need]
                            f.write(chunk)
                            cur += len(chunk)
                            with prog_lock:
                                downloaded[0] += len(chunk)
                                now = time.monotonic()
                                if on_progress and (
                                    now - last_cb[0] >= 0.15 or downloaded[0] >= total
                                ):
                                    last_cb[0] = now
                                    on_progress(downloaded[0], total)
                if cur > seg_end:
                    return
                raise RuntimeError("Luồng tải bộ cài bị ngắt sớm.")
            except Exception as exc:
                maybe_enable_ipv4_fallback(exc)
                if seg_attempt < 2 and not range_unsupported.is_set():
                    time.sleep(0.8 * (seg_attempt + 1))
                    continue
                raise

    with ThreadPoolExecutor(max_workers=streams) as pool:
        futs = [pool.submit(_fetch_segment, s, e) for s, e in ranges]
        for fut in as_completed(futs):
            fut.result()

    if range_unsupported.is_set():
        return False

    if downloaded[0] != total or part.stat().st_size != total:
        raise RuntimeError(f"Tải bộ cài chưa đầy đủ ({downloaded[0]}/{total} byte).")

    with open(part, "rb") as f:
        if f.read(2) != b"MZ":
            raise RuntimeError("File tải về không phải bộ cài Windows hợp lệ.")
    return True


def download_installer(
    url: str,
    version: str = "",
    on_progress: Optional[Callable[[int, int], None]] = None,
    streams: int = 8,
    fallback_url: str = "",
) -> Path:
    """Download the Windows Inno Setup installer (trying R2 mirror first, auto-falling back to GitHub)."""
    update_dir = Path(tempfile.gettempdir()) / "DriveFlow-Update"
    update_dir.mkdir(parents=True, exist_ok=True)
    safe_ver = re.sub(r"[^0-9A-Za-z._-]", "", version or "latest") or "latest"
    dest = update_dir / f"DriveFlow-Setup-{safe_ver}.exe"
    part = dest.with_suffix(".exe.part")

    candidate_urls = [u for u in (url, fallback_url) if u]
    last_exc: Optional[Exception] = None

    for cand_url in candidate_urls:
        max_attempts = 2 if (len(candidate_urls) > 1 and cand_url == url) else 3
        for attempt in range(max_attempts):
            try:
                # Resolve redirect & check if CDN supports HTTP Range multi-stream download
                final_url = cand_url
                head_len = 0
                accepts_range = False
                try:
                    head_resp = requests.head(
                        cand_url,
                        headers={"User-Agent": f"DriveFlow/{APP_VERSION}"},
                        allow_redirects=True,
                        timeout=10,
                    )
                    if head_resp.status_code == 404 and cand_url != candidate_urls[-1]:
                        raise RuntimeError("HTTP 404")
                    if head_resp.ok:
                        final_url = head_resp.url or cand_url
                        head_len = int(head_resp.headers.get("Content-Length") or 0)
                        accepts_range = "bytes" in (head_resp.headers.get("Accept-Ranges") or "").lower()
                except RuntimeError:
                    raise
                except Exception:
                    pass

                if streams >= 2 and accepts_range and head_len >= 2 * 1024 * 1024:
                    if _download_installer_multistream(
                        final_url, head_len, part, streams=streams, on_progress=on_progress
                    ):
                        os.replace(part, dest)
                        if on_progress:
                            on_progress(head_len, head_len)
                        return dest
                    part.unlink(missing_ok=True)

                with requests.get(
                    final_url,
                    headers={"User-Agent": f"DriveFlow/{APP_VERSION}"},
                    stream=True,
                    allow_redirects=True,
                    timeout=(12, 60),
                ) as resp:
                    resp.raise_for_status()
                    total = int(resp.headers.get("Content-Length") or head_len or 0)
                    downloaded = 0
                    last_cb = 0.0
                    first_two = b""

                    with open(part, "wb", buffering=512 * 1024) as f:
                        for chunk in resp.iter_content(chunk_size=131072):
                            if not chunk:
                                continue
                            if len(first_two) < 2:
                                first_two += chunk[: 2 - len(first_two)]
                            f.write(chunk)
                            downloaded += len(chunk)
                            now = time.monotonic()
                            if on_progress and (now - last_cb >= 0.15 or (total and downloaded >= total)):
                                last_cb = now
                                on_progress(downloaded, total)

                    if first_two != b"MZ":
                        part.unlink(missing_ok=True)
                        raise RuntimeError("File tải về không phải bộ cài Windows hợp lệ.")
                    if total > 0 and downloaded != total:
                        part.unlink(missing_ok=True)
                        raise RuntimeError(f"Tải bộ cài chưa đầy đủ ({downloaded}/{total} byte).")

                    os.replace(part, dest)
                    if on_progress:
                        on_progress(downloaded, total or downloaded)
                    return dest
            except Exception as exc:
                last_exc = exc
                part.unlink(missing_ok=True)
                maybe_enable_ipv4_fallback(exc)
                # Fast-fail to fallback URL if primary R2 returns 404
                if "404" in str(exc) and cand_url != candidate_urls[-1]:
                    break
                if attempt < max_attempts - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue

    assert last_exc is not None
    raise RuntimeError(format_network_error_vi(last_exc)) from last_exc


def build_installer_command(installer_path: Path, autostart_enabled: bool = True) -> list[str]:
    """Build Inno Setup silent-upgrade command line preserving desktop shortcut and autostart choice."""
    tasks_arg = (
        "/MERGETASKS=desktopicon,autostart"
        if autostart_enabled
        else "/MERGETASKS=desktopicon,!autostart"
    )
    return [
        str(installer_path),
        "/SILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/SP-",
        "/CLOSEAPPLICATIONS",
        "/FORCECLOSEAPPLICATIONS",
        tasks_arg,
    ]


def launch_windows_installer(installer_path: Path, autostart_enabled: bool = True) -> None:
    """Spawn the downloaded Inno Setup installer detached so it survives DriveFlow exiting."""
    cmd = build_installer_command(installer_path, autostart_enabled=autostart_enabled)
    flags = 0
    if platform.system() == "Windows":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    subprocess.Popen(cmd, creationflags=flags, close_fds=True)
