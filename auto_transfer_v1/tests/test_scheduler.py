"""Unit and integration tests for scheduler.py."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import config_manager
from scheduler import TransferScheduler, should_trigger
from tests.conftest import LoggerFixture
from transfer_worker import TransferResult


def test_should_trigger_rules() -> None:
    dt_0800 = datetime(2026, 12, 18, 8, 0, 15)
    dt_0801 = datetime(2026, 12, 18, 8, 1, 0)

    # Exact minute match with no previous run today
    assert should_trigger(dt_0800, "08:00", "")
    # Ran yesterday -> should fire today
    assert should_trigger(dt_0800, "08:00", "2026-12-17")
    # Already ran today -> must not double-fire
    assert not should_trigger(dt_0800, "08:00", "2026-12-18")
    # Non-matching minute -> does not fire (temporary V1 exact-minute default)
    assert not should_trigger(dt_0801, "08:00", "")
    # Invalid schedule_time -> never fires
    assert not should_trigger(dt_0800, "25:00", "")
    assert not should_trigger(dt_0800, "8:00", "")


def test_check_once_fires_once_and_persists_last_run_date(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()
    (src / "daily.txt").write_text("daily payload", encoding="utf-8")

    cfg_path = tmp_path / "config.json"
    config_manager.save_config(
        {
            "source_folder": str(src),
            "destination_folder": str(dst),
            "schedule_time": "08:00",
            "transfer_mode": "Move",
            "schedule_enabled": True,
            "last_run_date": "",
        },
        config_path=cfg_path,
    )

    current_time = [datetime(2026, 12, 18, 8, 0, 5)]
    completed_events: list[tuple[str, bool]] = []

    scheduler = TransferScheduler(
        config_path=cfg_path,
        logger=test_logger.logger,
        password_provider=lambda: "SchedPass!2026",
        now_provider=lambda: current_time[0],
        on_run_complete=lambda res, is_sched: completed_events.append((res.status, is_sched)),
    )

    first = scheduler.check_once()
    assert first is not None
    assert first.status == "SUCCESS"
    assert first.archive_path is not None and first.archive_path.exists()
    assert not (src / "daily.txt").exists()

    # Persisted immediately in config.json
    saved_cfg = config_manager.load_config(cfg_path)
    assert saved_cfg["last_run_date"] == "2026-12-18"
    assert completed_events == [("SUCCESS", True)]

    # Drop another file and poll again 30 seconds later in the SAME minute -> must NOT fire again
    (src / "second.txt").write_text("later file", encoding="utf-8")
    current_time[0] = datetime(2026, 12, 18, 8, 0, 35)
    second = scheduler.check_once()
    assert second is None
    assert (src / "second.txt").exists()


def test_manual_run_now_does_not_update_last_run_date_or_block_schedule(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()
    (src / "manual_item.txt").write_text("manual", encoding="utf-8")

    cfg_path = tmp_path / "config.json"
    config_manager.save_config(
        {
            "source_folder": str(src),
            "destination_folder": str(dst),
            "schedule_time": "08:00",
            "transfer_mode": "Move",
            "schedule_enabled": True,
            "last_run_date": "",
        },
        config_path=cfg_path,
    )

    current_time = [datetime(2026, 12, 18, 7, 30, 0)]
    scheduler = TransferScheduler(
        config_path=cfg_path,
        logger=test_logger.logger,
        password_provider=lambda: "ManualPass!2026",
        now_provider=lambda: current_time[0],
    )

    manual_res = scheduler.run_now(async_run=False)
    assert isinstance(manual_res, TransferResult)
    assert manual_res.status == "SUCCESS"
    assert scheduler.get_config()["last_run_date"] == ""
    assert config_manager.load_config(cfg_path)["last_run_date"] == ""

    # Now drop a file and advance clock to 08:00 -> scheduled run must still fire!
    (src / "scheduled_item.txt").write_text("scheduled", encoding="utf-8")
    current_time[0] = datetime(2026, 12, 18, 8, 0, 0)
    sched_res = scheduler.check_once()
    assert sched_res is not None
    assert sched_res.status == "SUCCESS"
    assert config_manager.load_config(cfg_path)["last_run_date"] == "2026-12-18"


def test_changing_schedule_time_resets_last_run_date_for_same_day(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    cfg_path = tmp_path / "config.json"
    config_manager.save_config(
        {
            "source_folder": str(tmp_path / "A"),
            "destination_folder": str(tmp_path / "B"),
            "schedule_time": "08:00",
            "transfer_mode": "Copy",
            "schedule_enabled": True,
            "last_run_date": "2026-12-18",
        },
        config_path=cfg_path,
    )

    calls: list[datetime] = []
    current_time = [datetime(2026, 12, 18, 14, 0, 0)]

    def fake_transfer(cfg: dict[str, Any], logger: Any, **kwargs: Any) -> TransferResult:
        calls.append(kwargs["now_provider"]())
        return TransferResult(status="SUCCESS")

    scheduler = TransferScheduler(
        config_path=cfg_path,
        logger=test_logger.logger,
        transfer_fn=fake_transfer,
        password_provider=lambda: "Pass",
        now_provider=lambda: current_time[0],
    )

    # Updating unrelated field preserves last_run_date
    scheduler.update_config({"transfer_mode": "Move"})
    assert scheduler.get_config()["last_run_date"] == "2026-12-18"

    # Changing schedule_time resets last_run_date so 14:00 triggers today
    scheduler.update_config({"schedule_time": "14:00"})
    assert scheduler.get_config()["last_run_date"] == ""
    assert config_manager.load_config(cfg_path)["last_run_date"] == ""

    res = scheduler.check_once()
    assert res is not None and res.status == "SUCCESS"
    assert len(calls) == 1
    assert config_manager.load_config(cfg_path)["last_run_date"] == "2026-12-18"


def test_overlap_guard_blocks_concurrent_manual_and_scheduled_runs(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    cfg_path = tmp_path / "config.json"
    config_manager.save_config(
        {
            "source_folder": str(tmp_path / "A"),
            "destination_folder": str(tmp_path / "B"),
            "schedule_time": "08:00",
            "transfer_mode": "Copy",
            "schedule_enabled": True,
            "last_run_date": "",
        },
        config_path=cfg_path,
    )

    entered = threading.Event()
    release = threading.Event()
    call_count = 0

    def slow_transfer(cfg: dict[str, Any], logger: Any, **kwargs: Any) -> TransferResult:
        nonlocal call_count
        call_count += 1
        entered.set()
        release.wait(timeout=5.0)
        return TransferResult(status="SUCCESS")

    scheduler = TransferScheduler(
        config_path=cfg_path,
        logger=test_logger.logger,
        transfer_fn=slow_transfer,
        password_provider=lambda: "Pass",
        now_provider=lambda: datetime(2026, 12, 18, 8, 0, 0),
    )

    worker_thread = scheduler.run_now(async_run=True)
    assert isinstance(worker_thread, threading.Thread)
    assert entered.wait(timeout=2.0)
    assert scheduler.is_transfer_active

    # Concurrent manual run and concurrent scheduled tick both skip cleanly
    assert scheduler.run_now(async_run=False) is None
    assert scheduler.check_once() is None
    assert call_count == 1

    # Release first transfer and wait for thread to finish
    release.set()
    worker_thread.join(timeout=2.0)
    assert not scheduler.is_transfer_active

    # Subsequent scheduled run now succeeds
    res = scheduler.check_once()
    assert res is not None and res.status == "SUCCESS"
    assert call_count == 2


def test_background_thread_instant_stop_and_config_preservation(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    cfg_path = tmp_path / "config.json"
    config_manager.save_config(
        {
            "source_folder": str(tmp_path / "A"),
            "destination_folder": str(tmp_path / "B"),
            "schedule_time": "23:59",
            "transfer_mode": "Copy",
            "schedule_enabled": False,
            "last_run_date": "",
        },
        config_path=cfg_path,
    )

    scheduler = TransferScheduler(
        config_path=cfg_path,
        logger=test_logger.logger,
        poll_interval_seconds=30.0,
        password_provider=lambda: "Pass",
        now_provider=lambda: datetime(2026, 12, 18, 10, 0, 0),
    )

    scheduler.start()
    assert scheduler.is_running
    assert "Active — Next run at 23:59" == scheduler.get_status_text()

    # Stop for app exit (disable_in_config=False) -> wakes immediately from 30s wait
    t0 = time.monotonic()
    scheduler.stop(disable_in_config=False)
    elapsed = time.monotonic() - t0

    assert elapsed < 0.5
    assert not scheduler.is_running
    assert config_manager.load_config(cfg_path)["schedule_enabled"] is True

    # Start again and stop via user Stop Schedule (disable_in_config=True)
    scheduler.start()
    scheduler.stop(disable_in_config=True)
    assert not scheduler.is_running
    assert scheduler.get_status_text() == "Stopped"
    assert config_manager.load_config(cfg_path)["schedule_enabled"] is False


def test_auto_resume_if_enabled_checks_validity_and_password(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()
    cfg_path = tmp_path / "config.json"

    # Case 1: Disabled -> does not start
    config_manager.save_config(
        {
            "source_folder": str(src),
            "destination_folder": str(dst),
            "schedule_time": "08:00",
            "transfer_mode": "Move",
            "schedule_enabled": False,
        },
        config_path=cfg_path,
    )
    sched_disabled = TransferScheduler(
        config_path=cfg_path,
        logger=test_logger.logger,
        password_provider=lambda: "Pass",
        now_provider=lambda: datetime(2026, 12, 18, 10, 0, 0),
    )
    assert sched_disabled.auto_resume_if_enabled() is False
    assert not sched_disabled.is_running

    # Case 2: Enabled, missing password -> skips cleanly
    config_manager.save_config(
        {
            "source_folder": str(src),
            "destination_folder": str(dst),
            "schedule_time": "08:00",
            "transfer_mode": "Move",
            "schedule_enabled": True,
        },
        config_path=cfg_path,
    )
    sched_no_pw = TransferScheduler(
        config_path=cfg_path,
        logger=test_logger.logger,
        password_provider=lambda: None,
        now_provider=lambda: datetime(2026, 12, 18, 10, 0, 0),
    )
    assert sched_no_pw.auto_resume_if_enabled() is False
    assert not sched_no_pw.is_running

    # Case 3: Enabled, missing source folder -> skips cleanly
    config_manager.save_config(
        {
            "source_folder": str(tmp_path / "Missing_A"),
            "destination_folder": str(dst),
            "schedule_time": "08:00",
            "transfer_mode": "Move",
            "schedule_enabled": True,
        },
        config_path=cfg_path,
    )
    sched_bad_src = TransferScheduler(
        config_path=cfg_path,
        logger=test_logger.logger,
        password_provider=lambda: "Pass",
        now_provider=lambda: datetime(2026, 12, 18, 10, 0, 0),
    )
    assert sched_bad_src.auto_resume_if_enabled() is False
    assert not sched_bad_src.is_running

    # Case 4: Enabled, valid config + password -> starts cleanly
    config_manager.save_config(
        {
            "source_folder": str(src),
            "destination_folder": str(dst),
            "schedule_time": "08:00",
            "transfer_mode": "Move",
            "schedule_enabled": True,
        },
        config_path=cfg_path,
    )
    sched_ok = TransferScheduler(
        config_path=cfg_path,
        logger=test_logger.logger,
        password_provider=lambda: "Pass",
        now_provider=lambda: datetime(2026, 12, 18, 10, 0, 0),
    )
    try:
        assert sched_ok.auto_resume_if_enabled() is True
        assert sched_ok.is_running
    finally:
        sched_ok.stop(disable_in_config=False)
