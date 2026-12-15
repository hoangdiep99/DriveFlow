"""Gửi thống kê lượt mở app DriveFlow tới Cloudflare Worker + D1 dùng chung.

- Chỉ gửi sự kiện `app_open` mỗi lần mở ứng dụng (đếm cả số máy riêng biệt và tổng lượt mở).
- Không gửi tên file, link Drive hay dữ liệu tài khoản Google.
- Có công tắc bật/tắt minh bạch trong Tuỳ chọn ứng dụng (`telemetry_enabled`).
- Chạy bất đồng bộ hoàn toàn trên luồng nền (timeout 3.5s); mất mạng hay lỗi server vẫn chạy bình thường.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

import requests

from core.config import APP_NAME, APP_VERSION, get_config_dir

DEFAULT_TELEMETRY_ENDPOINT = "https://diprecover-analytics.diephoang1295-801.workers.dev/api/track"

_SALT = "DriveFlow::AnonDevice::v1"
_CFG_LOCK = threading.Lock()
_ALLOWED_EVENTS = frozenset({"app_open"})


def _config_path(config_path: Optional[Path] = None) -> Path:
    if config_path is not None:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        return config_path
    return get_config_dir() / "telemetry_config.json"


def load_telemetry_config(config_path: Optional[Path] = None) -> dict[str, Any]:
    path = _config_path(config_path)
    cfg: dict[str, Any] = {
        "enabled": True,
        "endpoint": DEFAULT_TELEMETRY_ENDPOINT,
        "local_uuid": "",
    }
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    return cfg


def save_telemetry_config(cfg: dict[str, Any], config_path: Optional[Path] = None) -> None:
    path = _config_path(config_path)
    with _CFG_LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            pass


def is_telemetry_enabled(config_path: Optional[Path] = None) -> bool:
    return bool(load_telemetry_config(config_path).get("enabled", True))


def set_telemetry_enabled(enabled: bool, config_path: Optional[Path] = None) -> None:
    cfg = load_telemetry_config(config_path)
    cfg["enabled"] = bool(enabled)
    save_telemetry_config(cfg, config_path=config_path)


def _read_raw_machine_guid(config_path: Optional[Path] = None) -> str:
    """Đọc mã OS cố định để băm 1 chiều SHA-256 (không bao giờ lưu/gửi giá trị gốc)."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
                val, _ = winreg.QueryValueEx(key, "MachineGuid")
                if val:
                    return str(val).strip()
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            for line in (res.stdout or "").splitlines():
                if "IOPlatformUUID" in line and "=" in line:
                    uid = line.split("=", 1)[1].strip().strip('"')
                    if uid:
                        return uid
        except Exception:
            pass

    cfg = load_telemetry_config(config_path)
    if not cfg.get("local_uuid"):
        cfg["local_uuid"] = str(uuid.uuid4())
        save_telemetry_config(cfg, config_path=config_path)
    return str(cfg["local_uuid"])


def get_anonymous_device_id(raw_id_override: str = "", config_path: Optional[Path] = None) -> str:
    """Trả về mã máy ẩn danh SHA-256 rút gọn 16 ký tự hex (không thể dịch ngược)."""
    raw = raw_id_override or _read_raw_machine_guid(config_path=config_path)
    digest = hashlib.sha256(f"{_SALT}:{raw}".encode("utf-8")).hexdigest()
    return digest[:16]


def get_device_name() -> str:
    """Lấy tên máy (hostname) gọn để thống kê trên bảng quản trị."""
    try:
        name = (platform.node() or os.environ.get("COMPUTERNAME") or "").strip()
        return name[:64]
    except Exception:
        return ""


def build_telemetry_payload(
    event_name: str,
    app_version: str = APP_VERSION,
    count_val: int = 0,
    app_name: str = APP_NAME,
    raw_id_override: str = "",
    device_name_override: Optional[str] = None,
    config_path: Optional[Path] = None,
) -> dict[str, Any]:
    sys_name = platform.system()
    if sys_name == "Darwin":
        os_label = f"macOS {platform.mac_ver()[0] or ''}".strip()
    elif sys_name == "Windows":
        rel = platform.release()
        os_label = f"Windows {rel}" if rel else "Windows"
    else:
        os_label = sys_name or "Unknown"

    dev_name = device_name_override if device_name_override is not None else get_device_name()

    return {
        "app_name": str(app_name or APP_NAME).strip()[:32] or APP_NAME,
        "device_id": get_anonymous_device_id(raw_id_override=raw_id_override, config_path=config_path),
        "device_name": str(dev_name or "").strip()[:64],
        "event": str(event_name or "app_open")[:32],
        "version": str(app_version or APP_VERSION)[:24],
        "os": os_label[:32],
        "arch": (platform.machine() or "x64")[:16],
        "count_val": max(0, int(count_val or 0)),
    }


def track_event(
    event_name: str,
    app_version: str = APP_VERSION,
    count_val: int = 0,
    endpoint_override: str = "",
    config_path: Optional[Path] = None,
) -> bool:
    """Gửi sự kiện `app_open` bất đồng bộ (luồng nền, timeout 3.5s) để thống kê số máy & lượt mở."""
    if event_name not in _ALLOWED_EVENTS:
        return False

    cfg = load_telemetry_config(config_path)
    if not cfg.get("enabled", True):
        return False

    endpoint = (endpoint_override or cfg.get("endpoint") or DEFAULT_TELEMETRY_ENDPOINT or "").strip()
    if not endpoint or not endpoint.startswith("http"):
        return False

    payload = build_telemetry_payload(
        event_name,
        app_version=app_version,
        count_val=count_val,
        config_path=config_path,
    )

    def _post_bg() -> None:
        try:
            requests.post(
                endpoint,
                json=payload,
                headers={"User-Agent": f"{APP_NAME}/{app_version}"},
                timeout=3.5,
            )
        except Exception:
            pass

    threading.Thread(target=_post_bg, daemon=True).start()
    return True
