"""GitHub Releases auto-update checker for DriveFlow (Windows & macOS)."""

from __future__ import annotations

import platform
import re
from typing import Any

import requests

from core.config import APP_VERSION

GITHUB_REPO = "hoangdiep99/DriveFlow"
LANDING_PAGE_URL = "https://hoangdiep99.github.io/DriveFlow/"


def parse_version(tag: str) -> tuple[int, ...]:
    """Parse a semver tag like 'v2.4.0' into a comparable integer tuple."""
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

    if system == "Windows" and asset_map.get("DriveFlow.exe"):
        return asset_map["DriveFlow.exe"]
    if system == "Darwin":
        if "arm" in machine or "aarch64" in machine:
            if asset_map.get("DriveFlow-macOS-arm64.dmg"):
                return asset_map["DriveFlow-macOS-arm64.dmg"]
        elif asset_map.get("DriveFlow-macOS-x86_64.dmg"):
            return asset_map["DriveFlow-macOS-x86_64.dmg"]
    return fallback_url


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
        download_url = pick_download_url(data.get("assets") or [], data.get("html_url") or LANDING_PAGE_URL)
        return {
            "ok": True,
            "has_update": has_update,
            "current_version": current_version,
            "latest_version": latest_tag.lstrip("v"),
            "tag": latest_tag,
            "download_url": download_url,
            "page_url": LANDING_PAGE_URL,
            "notes": (data.get("body") or "")[:300],
        }
    except Exception as exc:
        return {
            "ok": False,
            "has_update": False,
            "current_version": current_version,
            "error": str(exc),
        }
