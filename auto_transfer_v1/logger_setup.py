"""Dual logging configuration for rotating file logs and thread-safe UI callbacks."""

from __future__ import annotations

import logging
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable

DEFAULT_LOG_PATH = Path(__file__).resolve().parent / "transfer.log"
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


class UICallbackHandler(logging.Handler):
    """Thread-safe logging handler that forwards formatted messages to a UI callback."""

    def __init__(self, callback: Callable[[str], None] | None = None) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._callback = callback

    def set_callback(self, callback: Callable[[str], None] | None) -> None:
        """Replace or clear the UI log callback safely."""
        with self._lock:
            self._callback = callback

    def emit(self, record: logging.LogRecord) -> None:
        """Format and forward a log record without letting UI errors break execution."""
        with self._lock:
            callback = self._callback
        if callback is None:
            return
        try:
            message = self.format(record)
            callback(message)
        except Exception:
            self.handleError(record)


def close_logger_handlers(logger: logging.Logger) -> None:
    """Close and detach all handlers from the given logger."""
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


def setup_logger(
    name: str = "auto_transfer_v1",
    log_path: Path | str = DEFAULT_LOG_PATH,
    ui_callback: Callable[[str], None] | None = None,
    max_bytes: int = 1_048_576,
    backup_count: int = 3,
) -> logging.Logger:
    """Configure and return a dual rotating-file + UI-callback logger."""
    logger = logging.getLogger(name)
    close_logger_handlers(logger)

    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)

    file_handler = RotatingFileHandler(
        str(path),
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    ui_handler = UICallbackHandler(ui_callback)
    ui_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(ui_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def set_ui_callback(
    logger: logging.Logger,
    ui_callback: Callable[[str], None] | None,
) -> None:
    """Attach or detach the UI callback on any UICallbackHandler registered on logger."""
    for handler in logger.handlers:
        if isinstance(handler, UICallbackHandler):
            handler.set_callback(ui_callback)
