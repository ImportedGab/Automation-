"""Pytest configuration and shared fixtures for Milestone 1 tests."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import pytest

APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from logger_setup import close_logger_handlers, setup_logger  # noqa: E402


@dataclass
class LoggerFixture:
    """Container holding a configured logger, captured UI messages, and log file path."""

    logger: logging.Logger
    ui_lines: list[str]
    log_path: Path


@pytest.fixture
def test_logger(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[LoggerFixture]:
    """Provide an isolated dual logger per test and close handlers cleanly on teardown."""
    ui_lines: list[str] = []
    log_path = tmp_path / "transfer.log"
    logger_name = f"test_auto_transfer_{request.node.name}"
    logger = setup_logger(name=logger_name, log_path=log_path, ui_callback=ui_lines.append)
    try:
        yield LoggerFixture(logger=logger, ui_lines=ui_lines, log_path=log_path)
    finally:
        close_logger_handlers(logger)
