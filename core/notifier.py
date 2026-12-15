"""Cross-platform non-blocking desktop notifications, power actions, and system sleep prevention."""

from __future__ import annotations

import ctypes
import os
import platform
import subprocess
import threading
from typing import Callable, Optional

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class SystemWakeLock:
    """Prevents OS idle sleep while downloads, uploads, or Drive transfers are active.

    On Windows, SetThreadExecutionState is per-thread, so all hold/release calls execute
    on a single dedicated daemon thread. On macOS, manages a `caffeinate -i -w <pid>` child.
    """

    def __init__(self, os_hook: Optional[Callable[[bool], None]] = None) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._active_tokens: set[str] = set()
        self._enabled: bool = True
        self._holding: bool = False
        self._closed: bool = False
        self._os_hook = os_hook
        self._caffeinate_proc: Optional[subprocess.Popen] = None
        self._thread = threading.Thread(target=self._worker_loop, name="DriveFlowWakeLock", daemon=True)
        self._thread.start()

    def set_enabled(self, enabled: bool) -> None:
        with self._cond:
            self._enabled = bool(enabled)
            self._cond.notify_all()

    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def acquire(self, token: str) -> None:
        if not token:
            return
        with self._cond:
            self._active_tokens.add(str(token))
            self._cond.notify_all()

    def release(self, token: str) -> None:
        if not token:
            return
        with self._cond:
            self._active_tokens.discard(str(token))
            self._cond.notify_all()

    def clear_all(self) -> None:
        with self._cond:
            self._active_tokens.clear()
            self._cond.notify_all()

    def is_holding(self) -> bool:
        with self._lock:
            return self._holding

    def active_count(self) -> int:
        with self._lock:
            return len(self._active_tokens)

    def shutdown(self) -> None:
        with self._cond:
            self._active_tokens.clear()
            self._closed = True
            self._cond.notify_all()

    def _apply_os_state(self, should_hold: bool) -> None:
        if self._os_hook is not None:
            try:
                self._os_hook(should_hold)
            except Exception:
                pass
            return

        system = platform.system()
        if system == "Windows":
            try:
                flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if should_hold else ES_CONTINUOUS
                ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))
            except Exception:
                pass
        elif system == "Darwin":
            if should_hold:
                if self._caffeinate_proc is None or self._caffeinate_proc.poll() is not None:
                    try:
                        self._caffeinate_proc = subprocess.Popen(
                            ["caffeinate", "-i", "-w", str(os.getpid())],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    except Exception:
                        self._caffeinate_proc = None
            else:
                proc = self._caffeinate_proc
                self._caffeinate_proc = None
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass

    def _worker_loop(self) -> None:
        applied = False
        while True:
            with self._cond:
                desired = (not self._closed) and self._enabled and bool(self._active_tokens)
                if desired == applied and not self._closed:
                    # Periodically refresh Windows execution state every 30s while holding
                    self._cond.wait(timeout=30.0 if applied else None)
                    desired = (not self._closed) and self._enabled and bool(self._active_tokens)
                should_exit = self._closed

            if should_exit:
                if applied:
                    self._apply_os_state(False)
                    with self._lock:
                        self._holding = False
                return

            if desired != applied or desired:
                self._apply_os_state(desired)
                applied = desired
                with self._lock:
                    self._holding = desired
                    self._cond.notify_all()


WAKE_LOCK = SystemWakeLock()


def notify_desktop(title: str, message: str) -> None:
    """Send a native desktop notification without blocking the caller."""
    def _send() -> None:
        system = platform.system()
        try:
            if system == "Darwin":
                safe_t = title.replace('"', '\\"')
                safe_m = message.replace('"', '\\"')
                subprocess.run(
                    ["osascript", "-e", f'display notification "{safe_m}" with title "{safe_t}"'],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
            elif system == "Windows":
                safe_t = title.replace("'", "''")
                safe_m = message.replace("'", "''")
                ps_script = (
                    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
                    "$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
                    "$textNodes = $template.GetElementsByTagName('text');"
                    f"$textNodes.Item(0).AppendChild($template.CreateTextNode('{safe_t}')) > $null;"
                    f"$textNodes.Item(1).AppendChild($template.CreateTextNode('{safe_m}')) > $null;"
                    "$toast = [Windows.UI.Notifications.ToastNotification]::new($template);"
                    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Drive Downloader').Show($toast);"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=6,
                )
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()


def trigger_power_action(mode: str) -> None:
    """Trigger OS sleep or shutdown after queue completes."""
    if mode not in ("sleep", "shutdown"):
        return
    WAKE_LOCK.clear_all()

    def _run() -> None:
        system = platform.system()
        try:
            if system == "Windows":
                if mode == "shutdown":
                    subprocess.run(
                        ["shutdown", "/s", "/t", "15", "/c", "DriveFlow da tai xong toan bo file."],
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                elif mode == "sleep":
                    subprocess.run(
                        ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
            elif system == "Darwin":
                if mode == "shutdown":
                    subprocess.run(["osascript", "-e", 'tell application "System Events" to shut down'])
                elif mode == "sleep":
                    subprocess.run(["pmset", "sleepnow"])
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()
