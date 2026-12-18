"""Configuration persistence, validation, and Credential Manager helpers."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import keyring
from keyring.errors import PasswordDeleteError

APP_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = APP_DIR / "config.json"

KEYRING_SERVICE = "AutoTransferV1"
KEYRING_USERNAME = "default_zip_password"

VALID_TRANSFER_MODES = ("Copy", "Move")
VALID_TIME_FORMATS = ("12h", "24h")

DEFAULT_CONFIG: dict[str, Any] = {
    "source_folder": "",
    "destination_folder": "",
    "schedule_time": "08:00",
    "time_format": "24h",
    "transfer_mode": "Move",
    "schedule_enabled": False,
    "last_run_date": "",
}

_SCHEDULE_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def validate_schedule_time(schedule_time: Any) -> bool:
    """Return True if schedule_time is a strict 24-hour HH:MM string."""
    if not isinstance(schedule_time, str):
        return False
    return _SCHEDULE_TIME_RE.match(schedule_time) is not None


def paths_resolve_same(path_a: str | Path, path_b: str | Path) -> bool:
    """Return True if two non-empty filesystem paths resolve to the same location."""
    str_a = str(path_a).strip() if path_a is not None else ""
    str_b = str(path_b).strip() if path_b is not None else ""
    if not str_a or not str_b:
        return False

    norm_a = os.path.normcase(str(Path(str_a).resolve()))
    norm_b = os.path.normcase(str(Path(str_b).resolve()))
    return norm_a == norm_b


def validate_config(
    config: dict[str, Any],
    *,
    require_existing_source: bool = False,
) -> list[str]:
    """Validate configuration fields and return a list of human-readable error strings."""
    errors: list[str] = []

    source_folder = config.get("source_folder", "")
    destination_folder = config.get("destination_folder", "")
    schedule_time = config.get("schedule_time", "")
    transfer_mode = config.get("transfer_mode", "")

    source_str = source_folder.strip() if isinstance(source_folder, str) else ""
    dest_str = destination_folder.strip() if isinstance(destination_folder, str) else ""

    if not source_str:
        errors.append("Source folder is required.")
    elif require_existing_source:
        source_path = Path(source_str)
        if not source_path.exists() or not source_path.is_dir():
            errors.append(f"Source folder does not exist or is not a directory: {source_str}")

    if not dest_str:
        errors.append("Destination folder is required.")

    if source_str and dest_str and paths_resolve_same(source_str, dest_str):
        errors.append("Source folder and destination folder cannot be the same directory.")

    if not validate_schedule_time(schedule_time):
        errors.append("Schedule time must be in 24-hour HH:MM format (00:00 to 23:59).")

    time_format = config.get("time_format", "24h")
    if time_format not in VALID_TIME_FORMATS:
        errors.append(f"Time format must be one of: {', '.join(VALID_TIME_FORMATS)}.")

    if transfer_mode not in VALID_TRANSFER_MODES:
        errors.append(f"Transfer mode must be one of: {', '.join(VALID_TRANSFER_MODES)}.")

    return errors


def _sanitize_config(config: dict[str, Any]) -> dict[str, Any]:
    """Build a dict containing only allowlisted non-secret configuration keys."""
    sanitized = DEFAULT_CONFIG.copy()
    for key, default_val in DEFAULT_CONFIG.items():
        if key not in config:
            continue
        value = config[key]
        if key == "schedule_enabled":
            sanitized[key] = bool(value)
        elif isinstance(default_val, str):
            sanitized[key] = str(value) if value is not None else ""
        else:
            sanitized[key] = value
    return sanitized


def load_config(config_path: Path | str = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load non-sensitive settings from config.json, returning defaults if missing."""
    path = Path(config_path)
    if not path.exists():
        return DEFAULT_CONFIG.copy()

    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to read configuration JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Configuration file must contain a JSON object.")

    return _sanitize_config(data)


def save_config(
    config: dict[str, Any],
    config_path: Path | str = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Persist allowlisted non-sensitive settings atomically to config.json."""
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    sanitized = _sanitize_config(config)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(json.dumps(sanitized, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)
    return sanitized


def get_password(
    service: str = KEYRING_SERVICE,
    username: str = KEYRING_USERNAME,
) -> str | None:
    """Retrieve the encryption password from Credential Manager, or None if missing/blank."""
    password = keyring.get_password(service, username)
    if not isinstance(password, str) or not password.strip():
        return None
    return password


def set_password(
    password: str,
    service: str = KEYRING_SERVICE,
    username: str = KEYRING_USERNAME,
) -> None:
    """Store a non-empty, non-whitespace encryption password in Credential Manager."""
    if not isinstance(password, str) or not password.strip():
        raise ValueError("Encryption password cannot be empty or whitespace-only.")
    keyring.set_password(service, username, password)


def has_password(
    service: str = KEYRING_SERVICE,
    username: str = KEYRING_USERNAME,
) -> bool:
    """Return True if a non-blank encryption password is stored in Credential Manager."""
    return get_password(service=service, username=username) is not None


def delete_password(
    service: str = KEYRING_SERVICE,
    username: str = KEYRING_USERNAME,
) -> None:
    """Remove the stored encryption password if present."""
    try:
        keyring.delete_password(service, username)
    except PasswordDeleteError:
        pass
