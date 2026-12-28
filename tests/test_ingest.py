"""Unit tests for DriveFlow memory-card ingest engine and card watcher."""

from __future__ import annotations

from pathlib import Path
import time

from core.ingest import (
    CardWatcher,
    IngestManager,
    build_job_dest_dir,
    build_job_root_dir,
    compute_xxh64,
    scan_card_source,
)


def test_build_job_root_dir_toggle_and_custom_name(tmp_path: Path):
    p_off = build_job_root_dir(
        tmp_path,
        "2026-12-28",
        "Anh Hùng",
        enable_job_type=False,
        job_type="Chân dung - Nàng thơ",
    )
    assert p_off == str(tmp_path / "28-12-2026 - Anh Hùng")

    p_on = build_job_root_dir(
        tmp_path,
        "2026-12-28",
        "Anh Hùng",
        enable_job_type=True,
        job_type="Tiệc Báo Hỷ VIP",
    )
    assert p_on == str(tmp_path / "28-12-2026 - Anh Hùng - Tiệc Báo Hỷ VIP")

    p_multi = build_job_dest_dir(
        tmp_path,
        "2026-12-28",
        "Anh Hùng",
        enable_job_type=False,
        multi_cam=True,
        photographer="Điệp",
        camera_model="NIKON Z5_2",
    )
    assert p_multi == str(tmp_path / "28-12-2026 - Anh Hùng" / "Cam_Điệp_NIKON Z5_2")


def test_compute_xxh64_nocache_matches_standard(tmp_path: Path):
    for size in (512, 8192, 12345, 5_000_000):
        f = tmp_path / f"sample_{size}.bin"
        f.write_bytes((b"A1B2C3D4E5" * (size // 10 + 1))[:size])
        assert compute_xxh64(f, bypass_cache=True) == compute_xxh64(f, bypass_cache=False)


def test_scan_card_source_counts_and_ignores_sidecars(tmp_path: Path):
    dcim = tmp_path / "DCIM" / "100NIKON"
    dcim.mkdir(parents=True)
    (dcim / "DSC_0001.NEF").write_bytes(b"RAWDATA" * 100)
    (dcim / "._DSC_0001.NEF").write_bytes(b"junk")
    (dcim / "DSC_0001.JPG").write_bytes(b"JPGDATA" * 50)
    (dcim / "VID_0002.MP4").write_bytes(b"MP4DATA" * 80)
    (dcim / "DSC_0001.THM").write_bytes(b"thumb")

    res = scan_card_source(str(tmp_path))
    assert res["ok"] is True
    assert res["total_files"] == 3
    assert res["raw_count"] == 1
    assert res["jpg_count"] == 1
    assert res["video_count"] == 1
    assert res["total_bytes"] == (7 * 100 + 7 * 50 + 7 * 80)


def test_ingest_manager_copy_verify_dual_backup_and_safe_conflict(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("core.ingest.get_config_dir", lambda: tmp_path / "cfg")

    src = tmp_path / "card" / "DCIM"
    src.mkdir(parents=True)
    raw_bytes = b"NEF_PAYLOAD_" * 5000
    jpg_bytes = b"JPG_PAYLOAD_" * 1000
    (src / "DSC_1001.NEF").write_bytes(raw_bytes)
    (src / "DSC_1001.JPG").write_bytes(jpg_bytes)

    primary = tmp_path / "primary"
    backup = tmp_path / "backup"
    done_callbacks: list[dict] = []
    mgr = IngestManager(
        on_event=lambda et, pl: None,
        get_settings=lambda: {"notify_on_done": False},
        on_job_done=lambda s: done_callbacks.append(s),
    )

    try:
        res = mgr.start_job({
            "source_path": str(tmp_path / "card"),
            "primary_root": str(primary),
            "backup_root": str(backup),
            "enable_backup": True,
            "client_name": "Lan Anh",
            "enable_job_type": True,
            "job_type": "Pre-Wedding",
            "shoot_date": "2026-12-28",
            "photographer": "Hoàng Điệp",
            "split_by_type": True,
            "skip_existing": True,
            "auto_eject": False,
            "auto_upload_drive": True,
            "drive_folder_id": "folder123",
            "drive_folder_name": "Ảnh Cưới",
        })
        assert res["ok"] is True

        deadline = time.monotonic() + 5.0
        while mgr.is_running() and time.monotonic() < deadline:
            time.sleep(0.05)

        state = mgr.get_state()
        job = state["job"]
        assert job["status"] == "done"
        assert job["verified_files"] == 2
        assert job["failed_files"] == 0
        assert len(done_callbacks) == 1
        assert done_callbacks[0]["drive_folder_id"] == "folder123"

        job_dir = primary / "28-12-2026 - Lan Anh - Pre-Wedding"
        bkp_dir = backup / "28-12-2026 - Lan Anh - Pre-Wedding"
        assert (job_dir / "RAW" / "DSC_1001.NEF").exists()
        assert (bkp_dir / "RAW" / "DSC_1001.NEF").exists()
        assert compute_xxh64(job_dir / "RAW" / "DSC_1001.NEF") == compute_xxh64(src / "DSC_1001.NEF")

        # 1) Exact duplicate -> skipped cleanly
        mgr.start_job({
            "source_path": str(tmp_path / "card"),
            "primary_root": str(primary),
            "backup_root": str(backup),
            "enable_backup": True,
            "client_name": "Lan Anh",
            "enable_job_type": True,
            "job_type": "Pre-Wedding",
            "shoot_date": "2026-12-28",
            "split_by_type": True,
            "skip_existing": True,
            "auto_eject": False,
        })
        deadline = time.monotonic() + 5.0
        while mgr.is_running() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert mgr.get_state()["job"]["skipped_files"] == 2

        # 2) Same filename & exact same byte length, DIFFERENT content (second camera collision) -> safe rename!
        src2 = tmp_path / "card2" / "DCIM"
        src2.mkdir(parents=True)
        (src2 / "DSC_1001.NEF").write_bytes(b"CAM2_DIFFER_" * 5000)
        mgr.start_job({
            "source_path": str(tmp_path / "card2"),
            "primary_root": str(primary),
            "backup_root": str(backup),
            "enable_backup": True,
            "client_name": "Lan Anh",
            "enable_job_type": True,
            "job_type": "Pre-Wedding",
            "shoot_date": "2026-12-28",
            "split_by_type": True,
            "skip_existing": True,
            "auto_eject": False,
        })
        deadline = time.monotonic() + 5.0
        while mgr.is_running() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert mgr.get_state()["job"]["renamed_files"] == 1
        assert (job_dir / "RAW" / "DSC_1001 (2).NEF").exists()
        assert compute_xxh64(job_dir / "RAW" / "DSC_1001.NEF") == compute_xxh64(src / "DSC_1001.NEF")
        assert compute_xxh64(job_dir / "RAW" / "DSC_1001 (2).NEF") == compute_xxh64(src2 / "DSC_1001.NEF")
    finally:
        mgr.shutdown()


def test_ingest_manager_fifo_queue(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("core.ingest.get_config_dir", lambda: tmp_path / "cfg")
    c1 = tmp_path / "c1"
    c2 = tmp_path / "c2"
    c1.mkdir()
    c2.mkdir()
    (c1 / "A.JPG").write_bytes(b"AAA" * 100)
    (c2 / "B.JPG").write_bytes(b"BBB" * 100)
    dst = tmp_path / "dst"
    mgr = IngestManager(on_event=lambda e, p: None, get_settings=lambda: {"notify_on_done": False})
    try:
        r1 = mgr.start_job({"source_path": str(c1), "primary_root": str(dst), "client_name": "K1", "shoot_date": "2026-12-28", "auto_eject": False})
        r2 = mgr.start_job({"source_path": str(c2), "primary_root": str(dst), "client_name": "K2", "shoot_date": "2026-12-28", "auto_eject": False})
        assert r1["ok"] and r2["ok"]
        deadline = time.monotonic() + 5.0
        while mgr.is_running() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (dst / "28-12-2026 - K1" / "JPG" / "A.JPG").exists()
        assert (dst / "28-12-2026 - K2" / "JPG" / "B.JPG").exists()
        assert len(mgr.get_state()["history"]) == 2
    finally:
        mgr.shutdown()


def test_card_watcher_detects_new_and_replugged_cards():
    detected: list[str] = []
    probes: list[list[dict]] = [
        [],
        [{"root": "E:\\", "has_media": True}],
        [{"root": "E:\\", "has_media": True}],
        [],
        [{"root": "E:\\", "has_media": True}],
    ]
    idx = {"i": 0}

    def probe():
        val = probes[min(idx["i"], len(probes) - 1)]
        idx["i"] += 1
        return val

    watcher = CardWatcher(on_card_inserted=lambda c: detected.append(c["root"]), probe_fn=probe)
    watcher.poll_once()
    watcher.poll_once()
    watcher.poll_once()
    watcher.poll_once()
    watcher.poll_once()

    assert detected == ["E:\\", "E:\\"]
