"""Unit tests for logger_setup.py."""

from __future__ import annotations

from pathlib import Path

from logger_setup import close_logger_handlers, set_ui_callback, setup_logger


def test_dual_logging_and_ui_callback_swap(tmp_path: Path) -> None:
    log_path = tmp_path / "transfer.log"
    ui_lines: list[str] = []
    logger = setup_logger(
        name="test_dual_logger",
        log_path=log_path,
        ui_callback=ui_lines.append,
    )
    try:
        logger.info("First event")
        assert len(ui_lines) == 1
        assert "First event" in ui_lines[0]

        # Detach UI callback and attach a new one
        set_ui_callback(logger, None)
        logger.info("File only event")
        assert len(ui_lines) == 1

        new_ui_lines: list[str] = []
        set_ui_callback(logger, new_ui_lines.append)
        logger.warning("Second UI event")
        assert len(new_ui_lines) == 1
        assert "Second UI event" in new_ui_lines[0]
    finally:
        close_logger_handlers(logger)

    file_text = log_path.read_text(encoding="utf-8")
    assert "First event" in file_text
    assert "File only event" in file_text
    assert "Second UI event" in file_text


def test_failing_ui_callback_does_not_break_file_logging(tmp_path: Path) -> None:
    log_path = tmp_path / "transfer.log"

    def broken_callback(_msg: str) -> None:
        raise RuntimeError("UI widget destroyed")

    logger = setup_logger(
        name="test_broken_ui_logger",
        log_path=log_path,
        ui_callback=broken_callback,
    )
    try:
        logger.info("Still written to disk")
    finally:
        close_logger_handlers(logger)

    assert "Still written to disk" in log_path.read_text(encoding="utf-8")


def test_log_rotation_creates_backup_files(tmp_path: Path) -> None:
    log_path = tmp_path / "transfer.log"
    logger = setup_logger(
        name="test_rotation_logger",
        log_path=log_path,
        max_bytes=200,
        backup_count=2,
    )
    try:
        for i in range(25):
            logger.info("Log entry number %02d with padding text", i)
    finally:
        close_logger_handlers(logger)

    assert log_path.exists()
    assert (tmp_path / "transfer.log.1").exists()
    assert (tmp_path / "transfer.log.2").exists()
    assert not (tmp_path / "transfer.log.3").exists()
