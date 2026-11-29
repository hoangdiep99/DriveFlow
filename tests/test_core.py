"""Unit tests for Drive Downloader v2 core logic."""

import hashlib
from pathlib import Path

from core.config import sanitize_filename
from core.downloader import BandwidthLimiter, compute_file_md5, resolve_unique_path
from core.drive_parser import parse_links, parse_single_link


def test_parse_folder_links():
    t1 = parse_single_link("https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrStUvWxYz?usp=sharing")
    assert t1 is not None
    assert t1.item_id == "1AbCdEfGhIjKlMnOpQrStUvWxYz"
    assert t1.kind_hint == "folder"

    t2 = parse_single_link("https://drive.google.com/drive/u/0/folders/1AbCdEfGhIjKlMnOpQrStUvWxYz")
    assert t2 is not None
    assert t2.kind_hint == "folder"


def test_parse_file_and_docs_links():
    f1 = parse_single_link("https://drive.google.com/file/d/1XyZ9876543210AbCdEf/view?usp=drive_link")
    assert f1 is not None
    assert f1.item_id == "1XyZ9876543210AbCdEf"
    assert f1.kind_hint == "file"

    f2 = parse_single_link("https://docs.google.com/spreadsheets/d/1SheetId1234567890/edit")
    assert f2 is not None
    assert f2.item_id == "1SheetId1234567890"
    assert f2.kind_hint == "file"


def test_parse_multiple_links_deduplicates():
    text = """
    https://drive.google.com/drive/folders/1FolderAAAA11111111
    https://drive.google.com/file/d/1FileBBBB22222222/view
    https://drive.google.com/drive/folders/1FolderAAAA11111111
    """
    items = parse_links(text)
    assert len(items) == 2
    assert items[0].item_id == "1FolderAAAA11111111"
    assert items[1].item_id == "1FileBBBB22222222"


def test_sanitize_filename_cross_platform():
    assert sanitize_filename('photo: "test"/1?.jpg') == "photo_ _test__1_.jpg"
    assert sanitize_filename("CON.txt") == "_CON.txt"
    assert sanitize_filename("   ...") == "untitled"


def test_resolve_unique_path_handles_duplicates(tmp_path: Path):
    used = {}
    p1, r1 = resolve_unique_path(tmp_path, "image.png", used, "rename")
    p2, r2 = resolve_unique_path(tmp_path, "image.png", used, "rename")
    p3, r3 = resolve_unique_path(tmp_path, "Image.png", used, "rename")

    assert p1 == tmp_path / "image.png" and not r1
    assert p2 == tmp_path / "image (1).png" and r2
    assert p3 == tmp_path / "Image (2).png" and r3


def test_compute_file_md5(tmp_path: Path):
    f = tmp_path / "sample.bin"
    payload = b"hello drive downloader v2"
    f.write_bytes(payload)
    assert compute_file_md5(f) == hashlib.md5(payload).hexdigest()


def test_bandwidth_limiter_unlimited_returns_immediately():
    limiter = BandwidthLimiter(0)
    limiter.consume(10_000_000, lambda: False)


def test_ui_state_defaults_present():
    from core.config import load_settings

    s = load_settings()
    for key in (
        "window_width",
        "window_height",
        "active_tab",
        "exp_view_mode",
        "exp_sort_by",
        "exp_sort_dir",
        "logs_expanded",
    ):
        assert key in s


def test_log_trim_keeps_recent_lines(tmp_path: Path):
    from core.downloader import DownloadManager
    from core.drive_auth import DriveAuthManager

    mgr = DownloadManager(auth=DriveAuthManager(), on_event=lambda *_: None, get_api_key=lambda: "")
    mgr._log_path = tmp_path / "app.log"
    mgr._log_path.write_text("\n".join(f"line-{i}" for i in range(1500)) + "\n", encoding="utf-8")
    mgr._trim_log_file(max_lines=1000)
    lines = mgr._log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1000
    assert lines[0] == "line-500"
    assert lines[-1] == "line-1499"


def test_updater_semver_comparison():
    from core.updater import is_newer_version

    assert is_newer_version("v2.4.0", "2.3.0") is True
    assert is_newer_version("v2.4.1", "2.4.0") is True
    assert is_newer_version("v2.4.0", "2.4.0") is False
    assert is_newer_version("v2.3.9", "2.4.0") is False
