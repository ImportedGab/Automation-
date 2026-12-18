"""Core Validate -> Compress -> Verify -> Clean transfer engine."""

from __future__ import annotations

import ctypes
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import py7zr

from config_manager import VALID_TRANSFER_MODES, get_password, paths_resolve_same

IGNORED_EXACT_NAMES = frozenset({"desktop.ini", "thumbs.db"})
IGNORED_PREFIXES = ("~$",)
IGNORED_SUFFIXES = (".tmp", ".part", ".crdownload")

_GENERIC_READ = 0x80000000
_DELETE = 0x00010000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_LOCK_ERROR_CODES = frozenset({5, 32, 33})  # ACCESS_DENIED, SHARING_VIOLATION, LOCK_VIOLATION
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    _kernel32.CreateFileW.restype = ctypes.c_void_p
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.CloseHandle.restype = ctypes.c_int
else:
    _kernel32 = None


@dataclass
class TransferResult:
    """Outcome summary of a single transfer execution."""

    status: str  # "SUCCESS", "PARTIAL", "NO_FILES", "ERROR"
    archive_path: Path | None = None
    packed_files: list[str] = field(default_factory=list)
    skipped_locked: list[str] = field(default_factory=list)
    cleanup_failed: list[str] = field(default_factory=list)
    ignored_count: int = 0
    error_message: str | None = None


def is_ignored_file(path: Path) -> bool:
    """Return True if path is an ignored Windows metadata or temporary/partial file."""
    lower_name = path.name.lower()
    if lower_name in IGNORED_EXACT_NAMES:
        return True
    if any(lower_name.startswith(prefix) for prefix in IGNORED_PREFIXES):
        return True
    if any(lower_name.endswith(suffix) for suffix in IGNORED_SUFFIXES):
        return True
    return False


def scan_eligible_files(source_dir: Path) -> tuple[list[Path], int]:
    """Scan top-level entries in source_dir, ignoring subdirectories and clutter files."""
    eligible: list[Path] = []
    ignored_count = 0

    with os.scandir(source_dir) as entries:
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                ignored_count += 1
                continue
            entry_path = Path(entry.path)
            if is_ignored_file(entry_path):
                ignored_count += 1
                continue
            eligible.append(entry_path)

    eligible.sort(key=lambda p: p.name.lower())
    return eligible, ignored_count


def is_file_locked_for_move(path: Path) -> bool:
    """Return True on Windows when another process holds an incompatible share lock."""
    if os.name != "nt" or _kernel32 is None:
        return False

    handle = _kernel32.CreateFileW(
        str(path),
        _GENERIC_READ | _DELETE,
        0,
        None,
        _OPEN_EXISTING,
        _FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle == _INVALID_HANDLE_VALUE or handle is None:
        last_error = ctypes.get_last_error()
        return last_error in _LOCK_ERROR_CODES

    _kernel32.CloseHandle(handle)
    return False


def build_archive_paths(dest_dir: Path, now: datetime) -> tuple[Path, Path]:
    """Return unique (staging_tmp_path, final_7z_path) for the given timestamp."""
    base_name = f"Transfer_{now:%Y-%m-%d_%H%M%S}"
    candidate = base_name
    suffix_num = 1
    while (dest_dir / f"{candidate}.7z").exists() or (dest_dir / f"{candidate}.7z.tmp").exists():
        candidate = f"{base_name}_{suffix_num}"
        suffix_num += 1

    return dest_dir / f"{candidate}.7z.tmp", dest_dir / f"{candidate}.7z"


def _error_result(
    logger: logging.Logger,
    message: str,
    *,
    skipped_locked: list[str] | None = None,
    ignored_count: int = 0,
) -> TransferResult:
    """Log an error message and return an ERROR TransferResult."""
    logger.error(message)
    return TransferResult(
        status="ERROR",
        skipped_locked=skipped_locked or [],
        ignored_count=ignored_count,
        error_message=message,
    )


def run_transfer(
    config: dict[str, Any],
    logger: logging.Logger,
    *,
    password_provider: Callable[[], str | None] = get_password,
    now_provider: Callable[[], datetime] = datetime.now,
) -> TransferResult:
    """Execute the Validate -> Compress -> Verify -> Clean transfer pipeline."""
    source_str = str(config.get("source_folder", "") or "").strip()
    dest_str = str(config.get("destination_folder", "") or "").strip()
    transfer_mode = config.get("transfer_mode", "")

    if not source_str:
        return _error_result(logger, "Source folder is not configured.")
    if not dest_str:
        return _error_result(logger, "Destination folder is not configured.")
    if transfer_mode not in VALID_TRANSFER_MODES:
        return _error_result(logger, f"Invalid transfer mode: {transfer_mode!r}")
    if paths_resolve_same(source_str, dest_str):
        return _error_result(
            logger,
            "Source folder and destination folder cannot be the same directory.",
        )

    source_dir = Path(source_str)
    if not source_dir.exists() or not source_dir.is_dir():
        return _error_result(
            logger,
            f"Source folder does not exist or is not a directory: {source_dir}",
        )

    dest_dir = Path(dest_str)
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _error_result(logger, f"Could not access destination folder {dest_dir}: {exc}")

    password = password_provider()
    if not isinstance(password, str) or not password.strip():
        return _error_result(
            logger,
            "Encryption password is missing; transfer aborted without writing any files.",
        )

    try:
        eligible_files, ignored_count = scan_eligible_files(source_dir)
    except OSError as exc:
        return _error_result(logger, f"Failed to scan source folder {source_dir}: {exc}")

    if not eligible_files:
        logger.info("INFO: No files found to transfer")
        return TransferResult(status="NO_FILES", ignored_count=ignored_count)

    tmp_path, final_path = build_archive_paths(dest_dir, now_provider())
    packed_paths: list[Path] = []
    skipped_locked: list[str] = []

    try:
        with py7zr.SevenZipFile(
            tmp_path,
            mode="w",
            password=password,
            header_encryption=True,
        ) as zf:

            for file_path in eligible_files:
                if transfer_mode == "Move" and is_file_locked_for_move(file_path):
                    logger.error("FAILED: File in use (%s)", file_path.name)
                    skipped_locked.append(file_path.name)
                    continue

                try:
                    zf.write(file_path, arcname=file_path.name)
                    packed_paths.append(file_path)
                except PermissionError:
                    logger.error("FAILED: File in use (%s)", file_path.name)
                    skipped_locked.append(file_path.name)
                except OSError as exc:
                    logger.error("FAILED: Could not read %s (%s)", file_path.name, exc)
                    skipped_locked.append(file_path.name)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        return _error_result(
            logger,
            f"Archive creation failed ({type(exc).__name__}: {exc}); source files were not modified.",
            skipped_locked=skipped_locked,
            ignored_count=ignored_count,
        )

    if not packed_paths:
        tmp_path.unlink(missing_ok=True)
        return _error_result(
            logger,
            "No files could be archived (all eligible files were locked or unreadable).",
            skipped_locked=skipped_locked,
            ignored_count=ignored_count,
        )

    expected_names = {p.name for p in packed_paths}
    try:
        if not tmp_path.exists() or tmp_path.stat().st_size <= 0:
            raise ValueError("Staging archive is missing or empty.")

        with py7zr.SevenZipFile(tmp_path, mode="r", password=password) as zf:
            actual_names = set(zf.getnames())
            if actual_names != expected_names:
                raise ValueError(
                    f"Archive entry mismatch (expected {len(expected_names)}, got {len(actual_names)})."
                )
            bad_file = zf.testzip()
            if bad_file is not None:
                raise ValueError(f"Integrity check failed on entry: {bad_file}")

        os.replace(tmp_path, final_path)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        return _error_result(
            logger,
            f"Archive verification failed ({exc}); source files were not modified.",
            skipped_locked=skipped_locked,
            ignored_count=ignored_count,
        )

    cleanup_failed: list[str] = []
    if transfer_mode == "Move":
        for file_path in packed_paths:
            try:
                file_path.unlink()
            except OSError:
                cleanup_failed.append(file_path.name)
                logger.warning(
                    "Archived to %s but could not delete source file (%s)",
                    final_path.name,
                    file_path.name,
                )

    packed_names = [p.name for p in packed_paths]
    status = "PARTIAL" if (skipped_locked or cleanup_failed) else "SUCCESS"
    if status == "SUCCESS":
        logger.info(
            "SUCCESS: Created %s (%d file(s), mode=%s)",
            final_path.name,
            len(packed_names),
            transfer_mode,
        )
    else:
        logger.warning(
            "PARTIAL: Created %s (%d packed, %d skipped, %d cleanup failed, mode=%s)",
            final_path.name,
            len(packed_names),
            len(skipped_locked),
            len(cleanup_failed),
            transfer_mode,
        )

    return TransferResult(
        status=status,
        archive_path=final_path,
        packed_files=packed_names,
        skipped_locked=skipped_locked,
        cleanup_failed=cleanup_failed,
        ignored_count=ignored_count,
    )
