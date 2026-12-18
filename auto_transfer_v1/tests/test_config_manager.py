"""Unit tests for config_manager.py."""

from __future__ import annotations

import json
from pathlib import Path

import keyring
import pytest
from keyring.errors import PasswordDeleteError

import config_manager


def test_load_missing_config_returns_defaults(tmp_path: Path) -> None:
    cfg = config_manager.load_config(tmp_path / "missing_config.json")
    assert cfg == config_manager.DEFAULT_CONFIG
    assert cfg is not config_manager.DEFAULT_CONFIG


def test_save_and_load_strips_unauthorized_keys(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    src = str(tmp_path / "Folder_A")
    dst = str(tmp_path / "Folder_B")
    secret = "SuperSecret!123"

    saved = config_manager.save_config(
        {
            "source_folder": src,
            "destination_folder": dst,
            "schedule_time": "09:30",
            "transfer_mode": "Copy",
            "schedule_enabled": True,
            "last_run_date": "2026-12-18",
            "password": secret,
            "extra_key": "ignored",
        },
        config_path=config_path,
    )

    assert "password" not in saved
    assert "extra_key" not in saved

    raw_text = config_path.read_text(encoding="utf-8")
    assert secret not in raw_text
    assert "password" not in raw_text

    loaded = config_manager.load_config(config_path)
    assert loaded == {
        "source_folder": src,
        "destination_folder": dst,
        "schedule_time": "09:30",
        "time_format": "24h",
        "transfer_mode": "Copy",
        "schedule_enabled": True,
        "last_run_date": "2026-12-18",
    }


def test_load_corrupt_or_non_dict_json_raises(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError):
        config_manager.load_config(bad_json)

    list_json = tmp_path / "list.json"
    list_json.write_text(json.dumps(["a", "b"]), encoding="utf-8")
    with pytest.raises(ValueError):
        config_manager.load_config(list_json)


def test_validate_config_checks_fields_and_overlap(tmp_path: Path) -> None:
    src = tmp_path / "Folder_A"
    dst = tmp_path / "Folder_B"
    src.mkdir()

    valid_cfg = {
        "source_folder": str(src),
        "destination_folder": str(dst),
        "schedule_time": "23:59",
        "transfer_mode": "Move",
    }
    assert config_manager.validate_config(valid_cfg, require_existing_source=True) == []

    # Invalid schedule times and mode
    assert not config_manager.validate_schedule_time("24:00")
    assert not config_manager.validate_schedule_time("8:00")
    assert not config_manager.validate_schedule_time("08:60")
    assert config_manager.validate_schedule_time("00:00")

    bad_cfg = {
        "source_folder": str(tmp_path / "does_not_exist"),
        "destination_folder": "",
        "schedule_time": "99:99",
        "transfer_mode": "DeleteAll",
    }
    errors = config_manager.validate_config(bad_cfg, require_existing_source=True)
    assert len(errors) == 4

    # Same-folder overlap including case difference and trailing slash
    overlap_cfg = {
        "source_folder": str(src),
        "destination_folder": str(src).upper() + "\\",
        "schedule_time": "08:00",
        "transfer_mode": "Copy",
    }
    overlap_errors = config_manager.validate_config(overlap_cfg)
    assert any("same directory" in err.lower() for err in overlap_errors)


def test_keyring_helpers_with_mocked_store(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[tuple[str, str], str] = {}

    def fake_get(service: str, username: str) -> str | None:
        return store.get((service, username))

    def fake_set(service: str, username: str, password: str) -> None:
        store[(service, username)] = password

    def fake_delete(service: str, username: str) -> None:
        if (service, username) not in store:
            raise PasswordDeleteError("not found")
        del store[(service, username)]

    monkeypatch.setattr(keyring, "get_password", fake_get)
    monkeypatch.setattr(keyring, "set_password", fake_set)
    monkeypatch.setattr(keyring, "delete_password", fake_delete)

    assert config_manager.get_password() is None
    assert not config_manager.has_password()

    # Empty / whitespace passwords are rejected
    for bad_pw in ("", "   ", "\t\n"):
        with pytest.raises(ValueError):
            config_manager.set_password(bad_pw)

    # UTF-8 password round-trip
    utf8_pw = "P@sswörd-日本語-2026!"
    config_manager.set_password(utf8_pw)
    assert config_manager.has_password()
    assert config_manager.get_password() == utf8_pw

    # Delete and idempotent delete when absent
    config_manager.delete_password()
    assert config_manager.get_password() is None
    config_manager.delete_password()
