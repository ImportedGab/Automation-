"""Unit tests for pure UI helper functions and scheduler callback wiring."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image

import config_manager
from scheduler import TransferScheduler
from tests.conftest import LoggerFixture
from transfer_worker import TransferResult
from ui import (
    create_tray_icon_image,
    format_display_time,
    format_folder_label,
    format_status_text,
    from_24h_time,
    resolve_password_update,
    status_badge_color,
    to_24h_time,
)


def test_resolve_password_update_rules() -> None:
    # Blank + blank with existing saved password -> keep existing
    assert resolve_password_update("", "", password_exists=True) == (None, None)

    # Blank + blank with no saved password -> validation error
    pw, err = resolve_password_update("", "", password_exists=False)
    assert pw is None and err is not None

    # Mismatched fields -> validation error
    pw, err = resolve_password_update("abc123", "xyz789", password_exists=True)
    assert pw is None and err is not None and "match" in err.lower()

    # Whitespace-only password -> validation error
    pw, err = resolve_password_update("   ", "   ", password_exists=True)
    assert pw is None and err is not None

    # Valid matching UTF-8 password -> returns password
    utf8_pw = "Sécure-Päss-2026!"
    assert resolve_password_update(utf8_pw, utf8_pw, password_exists=False) == (utf8_pw, None)


def test_create_tray_icon_image_returns_valid_non_blank_rgba() -> None:
    img = create_tray_icon_image(size=64)
    assert isinstance(img, Image.Image)
    assert img.size == (64, 64)
    assert img.mode == "RGBA"
    # Verify non-blank pixel content via alpha channel extrema
    alpha_min, alpha_max = img.getchannel("A").getextrema()
    assert alpha_max == 255
    assert alpha_min < 255


def test_status_badge_color_mapping() -> None:
    assert status_badge_color("Active — Next run at 08:00") == "#16A34A"
    assert status_badge_color("Running...") == "#2563EB"
    assert status_badge_color("Stopped") == "#6B7280"


def test_format_folder_label_uses_last_folder_name() -> None:
    assert format_folder_label("Source Folder", "") == "Source Folder:"
    assert (
        format_folder_label(
            "Source Folder",
            "C:/Users/impor/OneDrive/Documents/Automation Test/RDR 2",
        )
        == "Source Folder (RDR 2):"
    )
    assert (
        format_folder_label(
            "Destination Folder",
            r"C:\Users\impor\OneDrive\Documents\Automation Test\GTA VI\\",
        )
        == "Destination Folder (GTA VI):"
    )
    long_label = format_folder_label(
        "Source Folder",
        "C:/VeryLongFolderNameThatExceedsTwentyFourChars",
        max_name_len=24,
    )
    assert long_label == "Source Folder (VeryLongFolderNameTha...):"


def test_12h_and_24h_time_conversions_and_status_formatting() -> None:
    # 12h -> 24h edge cases (midnight, noon, AM, PM, single-digit hour)
    assert to_24h_time("12:00", "12h", "AM") == ("00:00", None)
    assert to_24h_time("12:30", "12h", "PM") == ("12:30", None)
    assert to_24h_time("1:05", "12h", "AM") == ("01:05", None)
    assert to_24h_time("11:45", "12h", "PM") == ("23:45", None)

    # Invalid 12h inputs
    assert to_24h_time("00:30", "12h", "AM")[0] is None
    assert to_24h_time("13:00", "12h", "PM")[0] is None

    # 24h -> 24h normalization & validation
    assert to_24h_time("8:00", "24h") == ("08:00", None)
    assert to_24h_time("23:59", "24h") == ("23:59", None)
    assert to_24h_time("24:00", "24h")[0] is None

    # 24h -> 12h / 24h display
    assert from_24h_time("00:15", "12h") == ("12:15", "AM")
    assert from_24h_time("12:00", "12h") == ("12:00", "PM")
    assert from_24h_time("23:30", "12h") == ("11:30", "PM")
    assert from_24h_time("23:30", "24h") == ("23:30", "PM")

    # Display time & status badge formatting
    assert format_display_time("15:30", "12h") == "03:30 PM"
    assert format_display_time("15:30", "24h") == "15:30"
    assert format_status_text("Active — Next run at 23:30", "12h") == "Active — Next run at 11:30 PM"
    assert format_status_text("Active — Next run at 23:30", "24h") == "Active — Next run at 23:30"
    assert format_status_text("Stopped", "12h") == "Stopped"


def test_scheduler_set_callbacks_attach_and_detach(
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
        },
        config_path=cfg_path,
    )

    states: list[str] = []
    completions: list[tuple[str, bool]] = []

    def fake_transfer(cfg: dict[str, Any], logger: Any, **kwargs: Any) -> TransferResult:
        return TransferResult(status="SUCCESS")

    sched = TransferScheduler(
        config_path=cfg_path,
        logger=test_logger.logger,
        transfer_fn=fake_transfer,
        password_provider=lambda: "Pass123",
        now_provider=lambda: datetime(2026, 12, 18, 9, 0, 0),
    )

    sched.set_callbacks(
        on_state_change=states.append,
        on_run_complete=lambda res, is_sched: completions.append((res.status, is_sched)),
    )
    sched.run_now(async_run=False)
    assert "Running..." in states
    assert completions == [("SUCCESS", False)]

    # Detach callbacks and confirm no further notifications arrive
    states.clear()
    completions.clear()
    sched.set_callbacks(on_state_change=None, on_run_complete=None)
    sched.run_now(async_run=False)
    assert states == []
    assert completions == []
