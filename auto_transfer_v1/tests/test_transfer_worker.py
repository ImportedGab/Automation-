"""Integration and edge-case tests for transfer_worker.py."""

from __future__ import annotations

import ctypes
import os
from datetime import datetime
from pathlib import Path

import py7zr
import pytest

import config_manager
import transfer_worker
from tests.conftest import LoggerFixture


def _open_read_shared_handle(path: Path) -> int:
    """Open a Windows file handle with FILE_SHARE_READ only (blocks DELETE/exclusive access)."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p

    generic_read = 0x80000000
    file_share_read = 0x00000001
    open_existing = 3
    file_attribute_normal = 0x80

    handle = kernel32.CreateFileW(
        str(path),
        generic_read,
        file_share_read,
        None,
        open_existing,
        file_attribute_normal,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle == invalid or handle is None:
        raise OSError(f"Failed to acquire test lock on {path}: err={ctypes.get_last_error()}")
    return handle


def _close_win_handle(handle: int) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle(handle)


def test_move_mode_happy_path_and_subfolder_preservation(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()
    (src / "report.txt").write_text("Quarterly metrics data", encoding="utf-8")
    (src / "notes.csv").write_text("id,val\n1,42\n", encoding="utf-8")

    nested = src / "Subfolder"
    nested.mkdir()
    (nested / "keep_me.txt").write_text("nested content", encoding="utf-8")

    secret = "CorrectHorse!2026"
    cfg = {
        "source_folder": str(src),
        "destination_folder": str(dst),
        "transfer_mode": "Move",
    }
    fixed_now = datetime(2026, 12, 18, 8, 0, 0)

    result = transfer_worker.run_transfer(
        cfg,
        test_logger.logger,
        password_provider=lambda: secret,
        now_provider=lambda: fixed_now,
    )

    assert result.status == "SUCCESS"
    assert result.archive_path == dst / "Transfer_2026-12-18_080000.7z"
    assert result.archive_path.exists()
    assert result.archive_path.stat().st_size > 0
    assert result.packed_files == ["notes.csv", "report.txt"]
    assert result.ignored_count == 1  # Subfolder

    # Top-level files deleted; nested subfolder untouched
    assert not (src / "report.txt").exists()
    assert not (src / "notes.csv").exists()
    assert (nested / "keep_me.txt").read_text(encoding="utf-8") == "nested content"

    # Verify encrypted archive contents
    extract_dir = tmp_path / "extracted"
    with py7zr.SevenZipFile(result.archive_path, "r", password=secret) as zf:
        assert zf.testzip() is None
        assert sorted(zf.getnames()) == ["notes.csv", "report.txt"]
    with py7zr.SevenZipFile(result.archive_path, "r", password=secret) as zf:
        zf.extractall(path=extract_dir)
    assert (extract_dir / "report.txt").read_text(encoding="utf-8") == "Quarterly metrics data"
    assert (extract_dir / "notes.csv").read_text(encoding="utf-8") == "id,val\n1,42\n"

    assert any("SUCCESS" in line for line in test_logger.ui_lines)


def test_copy_mode_preserves_source_files(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()
    (src / "invoice.txt").write_text("Invoice #1001", encoding="utf-8")

    cfg = {
        "source_folder": str(src),
        "destination_folder": str(dst),
        "transfer_mode": "Copy",
    }

    result = transfer_worker.run_transfer(
        cfg,
        test_logger.logger,
        password_provider=lambda: "CopyPass#1",
    )

    assert result.status == "SUCCESS"
    assert result.archive_path is not None and result.archive_path.exists()
    assert (src / "invoice.txt").exists()


def test_ignored_files_skipped_and_empty_folder_creates_no_zip(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()

    # Only ignored clutter + a nested folder
    for name in (
        "desktop.ini",
        "Thumbs.db",
        "~$Report.xlsx",
        "draft.tmp",
        "download.part",
        "browser.crdownload",
    ):
        (src / name).write_text("clutter", encoding="utf-8")
    (src / "nested_dir").mkdir()

    cfg = {
        "source_folder": str(src),
        "destination_folder": str(dst),
        "transfer_mode": "Move",
    }

    result = transfer_worker.run_transfer(
        cfg,
        test_logger.logger,
        password_provider=lambda: "AnyPass123",
    )

    assert result.status == "NO_FILES"
    assert result.archive_path is None
    assert result.ignored_count == 7
    assert list(dst.iterdir()) == []
    assert any("INFO: No files found to transfer" in line for line in test_logger.ui_lines)


def test_missing_password_aborts_without_creating_files(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()
    (src / "data.txt").write_text("sensitive", encoding="utf-8")

    cfg = {
        "source_folder": str(src),
        "destination_folder": str(dst),
        "transfer_mode": "Move",
    }

    for bad_pw in (None, "", "   "):
        result = transfer_worker.run_transfer(
            cfg,
            test_logger.logger,
            password_provider=lambda pw=bad_pw: pw,
        )
        assert result.status == "ERROR"
        assert result.archive_path is None
        assert (src / "data.txt").exists()
        assert not dst.exists() or list(dst.iterdir()) == []


def test_same_folder_overlap_aborts(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    folder = tmp_path / "Same"
    folder.mkdir()
    (folder / "file.txt").write_text("hello", encoding="utf-8")

    cfg = {
        "source_folder": str(folder),
        "destination_folder": str(folder).upper(),
        "transfer_mode": "Copy",
    }

    result = transfer_worker.run_transfer(
        cfg,
        test_logger.logger,
        password_provider=lambda: "Pass123!",
    )

    assert result.status == "ERROR"
    assert [p.name for p in folder.iterdir()] == ["file.txt"]


def test_small_file_utf8_password_and_wrong_password_rejection(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()
    (src / "tiny.txt").write_text("ok", encoding="utf-8")  # < 20 bytes

    utf8_pw = "Sécure-Päss-2026!"
    cfg = {
        "source_folder": str(src),
        "destination_folder": str(dst),
        "transfer_mode": "Copy",
    }

    result = transfer_worker.run_transfer(
        cfg,
        test_logger.logger,
        password_provider=lambda: utf8_pw,
    )
    assert result.status == "SUCCESS"
    assert result.archive_path is not None

    # Header encryption: opening without password or with wrong password must fail
    with pytest.raises(Exception):
        with py7zr.SevenZipFile(result.archive_path, "r") as zf:
            zf.getnames()

    with pytest.raises(Exception):
        with py7zr.SevenZipFile(result.archive_path, "r", password="wrong-password") as zf:
            zf.testzip()

    extract_dir = tmp_path / "extracted_utf8"
    with py7zr.SevenZipFile(result.archive_path, "r", password=utf8_pw) as zf:
        assert zf.testzip() is None
        assert zf.getnames() == ["tiny.txt"]
    with py7zr.SevenZipFile(result.archive_path, "r", password=utf8_pw) as zf:
        zf.extractall(path=extract_dir)
    assert (extract_dir / "tiny.txt").read_text(encoding="utf-8") == "ok"


@pytest.mark.skipif(os.name != "nt", reason="Windows file-sharing lock test")
def test_locked_file_skipped_while_unlocked_file_moves(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()

    locked_file = src / "open_report.xlsx"
    unlocked_file = src / "ready.txt"
    locked_file.write_bytes(b"simulated xlsx bytes")
    unlocked_file.write_text("ready to archive", encoding="utf-8")

    cfg = {
        "source_folder": str(src),
        "destination_folder": str(dst),
        "transfer_mode": "Move",
    }

    handle = _open_read_shared_handle(locked_file)
    try:
        result = transfer_worker.run_transfer(
            cfg,
            test_logger.logger,
            password_provider=lambda: "LockTestPass!",
        )
    finally:
        _close_win_handle(handle)

    assert result.status == "PARTIAL"
    assert result.packed_files == ["ready.txt"]
    assert result.skipped_locked == ["open_report.xlsx"]
    assert not unlocked_file.exists()
    assert locked_file.exists()
    assert result.archive_path is not None and result.archive_path.exists()
    assert any("FAILED: File in use (open_report.xlsx)" in line for line in test_logger.ui_lines)


@pytest.mark.skipif(os.name != "nt", reason="Windows file-sharing lock test")
def test_all_files_locked_leaves_no_empty_zip_or_tmp(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()

    locked_file = src / "busy.xlsx"
    locked_file.write_bytes(b"locked content")

    cfg = {
        "source_folder": str(src),
        "destination_folder": str(dst),
        "transfer_mode": "Move",
    }

    handle = _open_read_shared_handle(locked_file)
    try:
        result = transfer_worker.run_transfer(
            cfg,
            test_logger.logger,
            password_provider=lambda: "LockTestPass!",
        )
    finally:
        _close_win_handle(handle)

    assert result.status == "ERROR"
    assert result.skipped_locked == ["busy.xlsx"]
    assert locked_file.exists()
    assert list(dst.iterdir()) == []


def test_same_second_collision_appends_numeric_suffix(
    tmp_path: Path,
    test_logger: LoggerFixture,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()
    (src / "item.txt").write_text("content", encoding="utf-8")

    fixed_now = datetime(2026, 12, 18, 12, 0, 0)
    cfg = {
        "source_folder": str(src),
        "destination_folder": str(dst),
        "transfer_mode": "Copy",
    }

    res1 = transfer_worker.run_transfer(
        cfg,
        test_logger.logger,
        password_provider=lambda: "CollisionPass",
        now_provider=lambda: fixed_now,
    )
    res2 = transfer_worker.run_transfer(
        cfg,
        test_logger.logger,
        password_provider=lambda: "CollisionPass",
        now_provider=lambda: fixed_now,
    )

    assert res1.status == "SUCCESS"
    assert res2.status == "SUCCESS"
    assert res1.archive_path == dst / "Transfer_2026-12-18_120000.7z"
    assert res2.archive_path == dst / "Transfer_2026-12-18_120000_1.7z"
    assert res1.archive_path.exists()
    assert res2.archive_path.exists()


def test_verification_failure_cleans_tmp_and_preserves_source(
    tmp_path: Path,
    test_logger: LoggerFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()
    (src / "important.txt").write_text("must not be lost", encoding="utf-8")

    monkeypatch.setattr(py7zr.SevenZipFile, "testzip", lambda self: "important.txt")

    cfg = {
        "source_folder": str(src),
        "destination_folder": str(dst),
        "transfer_mode": "Move",
    }

    result = transfer_worker.run_transfer(
        cfg,
        test_logger.logger,
        password_provider=lambda: "VerifyPass!",
    )

    assert result.status == "ERROR"
    assert (src / "important.txt").exists()
    assert list(dst.iterdir()) == []


def test_zero_plaintext_secret_leakage_in_config_and_logs(
    tmp_path: Path,
    test_logger: LoggerFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()
    (src / "doc.txt").write_text("hello world", encoding="utf-8")

    secret = "UltraSecret_Password_98765!"
    cfg_path = tmp_path / "config.json"

    cfg = config_manager.save_config(
        {
            "source_folder": str(src),
            "destination_folder": str(dst),
            "schedule_time": "08:00",
            "transfer_mode": "Move",
            "password": secret,
        },
        config_path=cfg_path,
    )

    # Run a success case
    res_ok = transfer_worker.run_transfer(
        cfg,
        test_logger.logger,
        password_provider=lambda: secret,
    )
    assert res_ok.status == "SUCCESS"

    # Run an error case (verification failure) with the same secret
    (src / "doc2.txt").write_text("second file", encoding="utf-8")
    monkeypatch.setattr(py7zr.SevenZipFile, "testzip", lambda self: "doc2.txt")
    res_err = transfer_worker.run_transfer(
        cfg,
        test_logger.logger,
        password_provider=lambda: secret,
    )
    assert res_err.status == "ERROR"

    assert secret not in cfg_path.read_text(encoding="utf-8")
    assert secret not in test_logger.log_path.read_text(encoding="utf-8")
    assert all(secret not in line for line in test_logger.ui_lines)
