"""CustomTkinter desktop UI and Windows system tray integration."""

from __future__ import annotations

import logging
import queue
import re
import threading
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Any, Callable

import customtkinter as ctk
import pystray
from PIL import Image, ImageDraw

from config_manager import has_password, set_password, validate_config
from logger_setup import close_logger_handlers, set_ui_callback
from scheduler import TransferScheduler
from transfer_worker import TransferResult

MAX_LOG_LINES = 500
_QUEUE_POLL_MS = 150

_SAVED_PASSWORD_HINT = "Password saved in Windows Credential Manager — leave blank to keep current."
_MISSING_PASSWORD_HINT = "No password saved yet — enter and confirm a password."


def resolve_password_update(
    password: str,
    confirm_password: str,
    *,
    password_exists: bool,
) -> tuple[str | None, str | None]:
    """Validate password inputs and return (new_password_to_save, error_message)."""
    if password == "" and confirm_password == "":
        if password_exists:
            return None, None
        return None, "Please enter and confirm a default encryption password."

    if not password.strip():
        return None, "Encryption password cannot be empty or whitespace-only."

    if password != confirm_password:
        return None, "Passwords do not match."

    return password, None


def create_tray_icon_image(size: int = 64) -> Image.Image:
    """Create a clean 64x64 RGBA emblem image for the Windows system tray."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = max(2, size // 16)
    radius = max(6, size // 5)
    border_width = max(2, size // 20)

    # Dark-slate rounded background with bright blue border
    draw.rounded_rectangle(
        [pad, pad, size - pad - 1, size - pad - 1],
        radius=radius,
        fill=(31, 41, 55, 255),
        outline=(59, 130, 246, 255),
        width=border_width,
    )

    # Lock shackle (arc)
    cx = size // 2
    shackle_w = size // 3
    shackle_top = int(size * 0.24)
    shackle_bottom = int(size * 0.50)
    draw.arc(
        [cx - shackle_w // 2, shackle_top, cx + shackle_w // 2, shackle_bottom],
        start=180,
        end=360,
        fill=(255, 255, 255, 255),
        width=max(3, size // 14),
    )

    # Lock body
    body_w = int(size * 0.46)
    body_top = int(size * 0.44)
    body_bottom = int(size * 0.76)
    draw.rounded_rectangle(
        [cx - body_w // 2, body_top, cx + body_w // 2, body_bottom],
        radius=max(3, size // 16),
        fill=(255, 255, 255, 255),
    )

    # Keyhole / accent dot
    dot_r = max(2, size // 14)
    dot_cy = (body_top + body_bottom) // 2
    draw.ellipse(
        [cx - dot_r, dot_cy - dot_r, cx + dot_r, dot_cy + dot_r],
        fill=(31, 41, 55, 255),
    )

    return img


def status_badge_color(status_text: str) -> str:
    """Return the hex badge color corresponding to a scheduler status string."""
    if status_text.startswith("Active"):
        return "#16A34A"
    if status_text.startswith("Running"):
        return "#2563EB"
    return "#6B7280"


def format_folder_label(prefix: str, folder_path: str, *, max_name_len: int = 24) -> str:
    """Format a folder field label using the last folder name when a path is set."""
    cleaned = folder_path.strip()
    if not cleaned:
        return f"{prefix}:"

    parsed = Path(cleaned)
    folder_name = parsed.name or parsed.anchor.rstrip("\\/") or cleaned
    if len(folder_name) > max_name_len:
        folder_name = folder_name[: max_name_len - 3] + "..."
    return f"{prefix} ({folder_name}):"


_TIME_24H_INPUT_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_TIME_12H_INPUT_RE = re.compile(r"^(0?[1-9]|1[0-2]):([0-5]\d)$")
_ACTIVE_STATUS_PREFIX = "Active — Next run at "


def to_24h_time(
    time_str: str,
    time_format: str,
    am_pm: str = "AM",
) -> tuple[str | None, str | None]:
    """Parse a 12h or 24h UI time string and return (canonical_24h_hhmm, error_message)."""
    cleaned = time_str.strip()
    if time_format == "24h":
        match = _TIME_24H_INPUT_RE.match(cleaned)
        if not match:
            return None, "Schedule time must be in 24-hour HH:MM format (00:00 to 23:59)."
        hour, minute = int(match.group(1)), int(match.group(2))
        return f"{hour:02d}:{minute:02d}", None

    if time_format == "12h":
        match = _TIME_12H_INPUT_RE.match(cleaned)
        if not match or am_pm not in ("AM", "PM"):
            return None, "Schedule time must be in 12-hour HH:MM format (01:00 to 12:59)."
        hour12, minute = int(match.group(1)), int(match.group(2))
        if am_pm == "AM":
            hour24 = 0 if hour12 == 12 else hour12
        else:
            hour24 = 12 if hour12 == 12 else hour12 + 12
        return f"{hour24:02d}:{minute:02d}", None

    return None, f"Unsupported time format: {time_format!r}"


def from_24h_time(time_24h: str, target_format: str) -> tuple[str, str]:
    """Convert canonical 24-hour HH:MM into (display_time, am_pm) for the target format."""
    match = _TIME_24H_INPUT_RE.match(time_24h.strip())
    hour24, minute = (int(match.group(1)), int(match.group(2))) if match else (8, 0)
    am_pm = "AM" if hour24 < 12 else "PM"

    if target_format == "12h":
        hour12 = hour24 % 12 or 12
        return f"{hour12:02d}:{minute:02d}", am_pm
    return f"{hour24:02d}:{minute:02d}", am_pm


def format_display_time(time_24h: str, time_format: str) -> str:
    """Format canonical 24-hour HH:MM into a user-facing string (e.g. '03:30 PM' or '15:30')."""
    display_time, am_pm = from_24h_time(time_24h, time_format)
    if time_format == "12h":
        return f"{display_time} {am_pm}"
    return display_time


def format_status_text(status_text: str, time_format: str) -> str:
    """Format an Active scheduler status string in the user's chosen 12h/24h format."""
    if time_format == "12h" and status_text.startswith(_ACTIVE_STATUS_PREFIX):
        raw_time = status_text[len(_ACTIVE_STATUS_PREFIX) :].strip()
        if _TIME_24H_INPUT_RE.match(raw_time):
            return f"{_ACTIVE_STATUS_PREFIX}{format_display_time(raw_time, '12h')}"
    return status_text


class TimePickerPopup(ctk.CTkToplevel):
    """Floating Material-style scrollable column time picker (12h AM/PM or 24h)."""

    _SELECTED_FG = "#90CAF9"
    _SELECTED_HOVER = "#64B5F6"
    _SELECTED_TEXT = "#111827"
    _UNSELECTED_HOVER = ("#E5E7EB", "#3F3F46")
    _UNSELECTED_TEXT = ("#111827", "#F9FAFB")
    _DIVIDER_COLOR = ("#D1D5DB", "#3F3F46")
    _PANEL_BG = ("#F9FAFB", "#242424")
    _PREVIEW_BG = ("#FFFFFF", "#121212")

    def __init__(
        self,
        parent: ctk.CTk,
        *,
        initial_time_24h: str,
        time_format: str,
        anchor_widget: ctk.CTkBaseClass,
        on_confirm: Callable[[str], None],
    ) -> None:
        super().__init__(parent)
        self._time_format = time_format
        self._on_confirm = on_confirm
        self._closed = False

        display_hhmm, am_pm = from_24h_time(initial_time_24h, time_format)
        hour_str, minute_str = display_hhmm.split(":")
        self._selected_hour = hour_str
        self._selected_minute = minute_str
        self._selected_ampm = am_pm

        self._hour_buttons: dict[str, ctk.CTkButton] = {}
        self._minute_buttons: dict[str, ctk.CTkButton] = {}
        self._ampm_buttons: dict[str, ctk.CTkButton] = {}

        self.overrideredirect(True)
        self.transient(parent)
        self.configure(fg_color=self._PANEL_BG)

        self._build_popup()
        self._position_near(anchor_widget)

        self.bind("<Escape>", lambda _e: self._cancel())
        self.bind("<Return>", lambda _e: self._confirm())
        self.bind("<Button-1>", self._on_global_click)

        self.lift()
        self.focus_force()
        self.grab_set()
        self.after(30, self._scroll_to_selection)

    def _build_popup(self) -> None:
        outer = ctk.CTkFrame(
            self,
            fg_color=self._PANEL_BG,
            border_width=1,
            border_color=self._DIVIDER_COLOR,
            corner_radius=8,
        )
        outer.pack(fill="both", expand=True)

        # Live preview header (matching Material input highlight)
        preview_box = ctk.CTkFrame(
            outer,
            fg_color=self._PREVIEW_BG,
            border_width=2,
            border_color=self._SELECTED_FG,
            corner_radius=6,
        )
        preview_box.pack(fill="x", padx=6, pady=(6, 4))
        self._preview_label = ctk.CTkLabel(
            preview_box,
            text=self._current_preview_text(),
            font=ctk.CTkFont(size=16, weight="bold"),
            anchor="w",
        )
        self._preview_label.pack(fill="x", padx=10, pady=6)

        # Columns container
        cols = ctk.CTkFrame(outer, fg_color="transparent")
        cols.pack(fill="both", expand=True, padx=4, pady=2)

        # Hours column
        self._hour_scroll = ctk.CTkScrollableFrame(
            cols,
            width=58,
            height=210,
            fg_color="transparent",
            scrollbar_button_color=("#CBD5E1", "#4B5563"),
            scrollbar_button_hover_color=("#94A3B8", "#6B7280"),
        )
        self._hour_scroll.pack(side="left", fill="y")

        hours = [f"{h:02d}" for h in (range(1, 13) if self._time_format == "12h" else range(24))]
        for h_val in hours:
            btn = ctk.CTkButton(
                self._hour_scroll,
                text=h_val,
                width=46,
                height=36,
                corner_radius=4,
                font=ctk.CTkFont(size=14),
                command=lambda v=h_val: self._select_hour(v),
            )
            btn.pack(pady=2, padx=2)
            self._hour_buttons[h_val] = btn

        # Vertical divider
        ctk.CTkFrame(cols, width=1, fg_color=self._DIVIDER_COLOR).pack(
            side="left", fill="y", padx=2
        )

        # Minutes column (00..59 for exact minute scheduling)
        self._minute_scroll = ctk.CTkScrollableFrame(
            cols,
            width=58,
            height=210,
            fg_color="transparent",
            scrollbar_button_color=("#CBD5E1", "#4B5563"),
            scrollbar_button_hover_color=("#94A3B8", "#6B7280"),
        )
        self._minute_scroll.pack(side="left", fill="y")

        for m_val in (f"{m:02d}" for m in range(60)):
            btn = ctk.CTkButton(
                self._minute_scroll,
                text=m_val,
                width=46,
                height=36,
                corner_radius=4,
                font=ctk.CTkFont(size=14),
                command=lambda v=m_val: self._select_minute(v),
            )
            btn.pack(pady=2, padx=2)
            self._minute_buttons[m_val] = btn

        # AM/PM column (only in 12h mode)
        if self._time_format == "12h":
            ctk.CTkFrame(cols, width=1, fg_color=self._DIVIDER_COLOR).pack(
                side="left", fill="y", padx=2
            )
            ampm_col = ctk.CTkFrame(cols, width=58, fg_color="transparent")
            ampm_col.pack(side="left", fill="y", padx=(2, 4), pady=4)
            for period in ("AM", "PM"):
                btn = ctk.CTkButton(
                    ampm_col,
                    text=period,
                    width=50,
                    height=40,
                    corner_radius=4,
                    font=ctk.CTkFont(size=14, weight="bold"),
                    command=lambda v=period: self._select_ampm(v),
                )
                btn.pack(pady=4)
                self._ampm_buttons[period] = btn

        # Horizontal divider + CANCEL / OK footer
        ctk.CTkFrame(outer, height=1, fg_color=self._DIVIDER_COLOR).pack(
            fill="x", pady=(4, 0)
        )
        footer = ctk.CTkFrame(outer, fg_color="transparent")
        footer.pack(fill="x", padx=8, pady=6)

        ctk.CTkButton(
            footer,
            text="OK",
            width=54,
            height=28,
            fg_color="transparent",
            hover_color=self._UNSELECTED_HOVER,
            text_color=("#2563EB", self._SELECTED_FG),
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._confirm,
        ).pack(side="right")

        ctk.CTkButton(
            footer,
            text="CANCEL",
            width=72,
            height=28,
            fg_color="transparent",
            hover_color=self._UNSELECTED_HOVER,
            text_color=("#2563EB", self._SELECTED_FG),
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._cancel,
        ).pack(side="right", padx=(0, 6))

        self._refresh_highlights()

    def _current_preview_text(self) -> str:
        if self._time_format == "12h":
            return f"{self._selected_hour}:{self._selected_minute} {self._selected_ampm}"
        return f"{self._selected_hour}:{self._selected_minute}"

    def _style_button(self, btn: ctk.CTkButton, selected: bool) -> None:
        if selected:
            btn.configure(
                fg_color=self._SELECTED_FG,
                hover_color=self._SELECTED_HOVER,
                text_color=self._SELECTED_TEXT,
            )
        else:
            btn.configure(
                fg_color="transparent",
                hover_color=self._UNSELECTED_HOVER,
                text_color=self._UNSELECTED_TEXT,
            )

    def _refresh_highlights(self) -> None:
        for val, btn in self._hour_buttons.items():
            self._style_button(btn, val == self._selected_hour)
        for val, btn in self._minute_buttons.items():
            self._style_button(btn, val == self._selected_minute)
        for val, btn in self._ampm_buttons.items():
            self._style_button(btn, val == self._selected_ampm)
        self._preview_label.configure(text=self._current_preview_text())

    def _select_hour(self, value: str) -> None:
        self._selected_hour = value
        self._refresh_highlights()

    def _select_minute(self, value: str) -> None:
        self._selected_minute = value
        self._refresh_highlights()

    def _select_ampm(self, value: str) -> None:
        self._selected_ampm = value
        self._refresh_highlights()

    def _scroll_to_selection(self) -> None:
        if self._closed:
            return
        try:
            hours = list(self._hour_buttons.keys())
            h_idx = hours.index(self._selected_hour)
            h_frac = max(0.0, (h_idx - 2) / max(1, len(hours)))
            self._hour_scroll._parent_canvas.yview_moveto(h_frac)

            m_idx = int(self._selected_minute)
            m_frac = max(0.0, (m_idx - 2) / 60.0)
            self._minute_scroll._parent_canvas.yview_moveto(m_frac)
        except Exception:
            pass

    def _position_near(self, anchor_widget: ctk.CTkBaseClass) -> None:
        self.update_idletasks()
        popup_w = self.winfo_reqwidth()
        popup_h = self.winfo_reqheight()
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()

        x = anchor_widget.winfo_rootx()
        y = anchor_widget.winfo_rooty() + anchor_widget.winfo_height() + 4

        if x + popup_w > screen_w - 12:
            x = max(12, screen_w - popup_w - 12)
        if y + popup_h > screen_h - 40:
            y = max(12, anchor_widget.winfo_rooty() - popup_h - 4)

        self.geometry(f"+{x}+{y}")

    def _on_global_click(self, event: Any) -> None:
        x0 = self.winfo_rootx()
        y0 = self.winfo_rooty()
        x1 = x0 + self.winfo_width()
        y1 = y0 + self.winfo_height()
        if not (x0 <= event.x_root <= x1 and y0 <= event.y_root <= y1):
            self._cancel()

    def _confirm(self) -> None:
        canonical_24h, _err = to_24h_time(
            f"{self._selected_hour}:{self._selected_minute}",
            self._time_format,
            self._selected_ampm,
        )
        self._close_popup()
        if canonical_24h is not None:
            self._on_confirm(canonical_24h)

    def _cancel(self) -> None:
        self._close_popup()

    def _close_popup(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.grab_release()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


class AutoTransferApp(ctk.CTk):
    """Main desktop application window and Windows system tray controller."""

    def __init__(
        self,
        scheduler: TransferScheduler,
        logger: logging.Logger,
        *,
        enable_tray: bool = True,
    ) -> None:
        super().__init__()
        self._scheduler = scheduler
        self._logger = logger
        self._enable_tray = enable_tray

        self._ui_queue: queue.SimpleQueue[tuple[str, Any]] = queue.SimpleQueue()
        self._tray_icon: pystray.Icon | None = None
        self._tray_thread: threading.Thread | None = None
        self._is_closing = False
        self._notified_tray_minimize = False
        self._poll_after_id: str | None = None
        self._current_time_format = "12h"
        self._selected_time_24h = "08:00"
        self._active_time_popup: TimePickerPopup | None = None

        self.title("Auto Transfer V1 — Scheduled Encrypted Backup")
        self.geometry("720x680")
        self.minsize(640, 600)

        self._build_widgets()
        self._load_initial_state()

        set_ui_callback(self._logger, self._enqueue_log)
        self._scheduler.set_callbacks(
            on_state_change=self._enqueue_state,
            on_run_complete=self._enqueue_run_complete,
        )

        self.protocol("WM_DELETE_WINDOW", self._on_window_close)
        if self._enable_tray:
            self._start_tray_icon()

        self._refresh_status_badge(self._scheduler.get_status_text())
        self._poll_after_id = self.after(_QUEUE_POLL_MS, self._drain_ui_queue)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_widgets(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(5, weight=1)

        # 1. Header & Live Status Badge
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, padx=18, pady=(16, 8), sticky="ew")
        header.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            header,
            text="Auto Transfer V1",
            font=ctk.CTkFont(size=20, weight="bold"),
        ).grid(row=0, column=0, sticky="w")

        self._status_label = ctk.CTkLabel(
            header,
            text="Stopped",
            fg_color=status_badge_color("Stopped"),
            text_color="#FFFFFF",
            corner_radius=12,
            padx=12,
            pady=4,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._status_label.grid(row=0, column=1, sticky="e")

        # 2. Folders Card
        folders_card = ctk.CTkFrame(self)
        folders_card.grid(row=1, column=0, padx=18, pady=6, sticky="ew")
        folders_card.grid_columnconfigure(1, weight=1)

        self._source_label = ctk.CTkLabel(folders_card, text="Source Folder:")
        self._source_label.grid(row=0, column=0, padx=(14, 8), pady=(12, 6), sticky="w")
        self._source_entry = ctk.CTkEntry(folders_card, placeholder_text="Select source folder...")
        self._source_entry.grid(row=0, column=1, padx=4, pady=(12, 6), sticky="ew")
        self._source_entry.bind("<KeyRelease>", lambda _event: self._refresh_folder_labels())
        ctk.CTkButton(
            folders_card,
            text="Browse",
            width=88,
            command=lambda: self._browse_folder(self._source_entry, "Select Source Folder"),
        ).grid(row=0, column=2, padx=(6, 14), pady=(12, 6))

        self._dest_label = ctk.CTkLabel(folders_card, text="Destination Folder:")
        self._dest_label.grid(row=1, column=0, padx=(14, 8), pady=(6, 12), sticky="w")
        self._dest_entry = ctk.CTkEntry(
            folders_card, placeholder_text="Select destination folder..."
        )
        self._dest_entry.grid(row=1, column=1, padx=4, pady=(6, 12), sticky="ew")
        self._dest_entry.bind("<KeyRelease>", lambda _event: self._refresh_folder_labels())
        ctk.CTkButton(
            folders_card,
            text="Browse",
            width=88,
            command=lambda: self._browse_folder(self._dest_entry, "Select Destination Folder"),
        ).grid(row=1, column=2, padx=(6, 14), pady=(6, 12))

        # 3. Schedule & Transfer Mode Card
        schedule_card = ctk.CTkFrame(self)
        schedule_card.grid(row=2, column=0, padx=18, pady=6, sticky="ew")
        schedule_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(schedule_card, text="Daily Schedule Time:").grid(
            row=0, column=0, padx=(14, 8), pady=12, sticky="w"
        )
        self._time_picker_btn = ctk.CTkButton(
            schedule_card,
            text="08:00 AM  ▾",
            width=124,
            height=32,
            anchor="center",
            fg_color=("#FFFFFF", "#1F2937"),
            hover_color=("#E5E7EB", "#374151"),
            border_width=1,
            border_color=("#9CA3AF", "#4B5563"),
            text_color=("#111827", "#F9FAFB"),
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._open_time_picker,
        )
        self._time_picker_btn.grid(row=0, column=1, padx=4, pady=12, sticky="w")

        ctk.CTkLabel(schedule_card, text="Transfer Mode:").grid(
            row=0, column=2, padx=(16, 8), pady=12, sticky="e"
        )
        self._mode_selector = ctk.CTkSegmentedButton(schedule_card, values=["Move", "Copy"])
        self._mode_selector.grid(row=0, column=3, padx=(4, 14), pady=12, sticky="e")

        # 4. Encryption Password Card
        pw_card = ctk.CTkFrame(self)
        pw_card.grid(row=3, column=0, padx=18, pady=6, sticky="ew")
        pw_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(pw_card, text="Default Encryption Password:").grid(
            row=0, column=0, padx=(14, 8), pady=(12, 6), sticky="w"
        )
        self._pw_entry = ctk.CTkEntry(pw_card, show="•")
        self._pw_entry.grid(row=0, column=1, padx=4, pady=(12, 6), sticky="ew")

        self._show_pw_var = ctk.BooleanVar(value=False)
        self._show_pw_check = ctk.CTkCheckBox(
            pw_card,
            text="Show",
            width=72,
            variable=self._show_pw_var,
            command=self._toggle_password_visibility,
        )
        self._show_pw_check.grid(row=0, column=2, padx=(8, 14), pady=(12, 6))

        ctk.CTkLabel(pw_card, text="Confirm Password:").grid(
            row=1, column=0, padx=(14, 8), pady=6, sticky="w"
        )
        self._confirm_pw_entry = ctk.CTkEntry(pw_card, show="•")
        self._confirm_pw_entry.grid(row=1, column=1, padx=4, pady=6, sticky="ew")

        self._password_hint_label = ctk.CTkLabel(
            pw_card,
            text=_MISSING_PASSWORD_HINT,
            text_color=("gray35", "gray70"),
            font=ctk.CTkFont(size=12),
        )
        self._password_hint_label.grid(
            row=2, column=0, columnspan=3, padx=14, pady=(2, 10), sticky="w"
        )

        # 5. Action Buttons Row
        btn_row = ctk.CTkFrame(self, fg_color="transparent")
        btn_row.grid(row=4, column=0, padx=18, pady=8, sticky="ew")
        btn_row.grid_columnconfigure((0, 1, 2), weight=1)

        self._save_start_btn = ctk.CTkButton(
            btn_row,
            text="Save & Start Schedule",
            command=self._on_save_and_start,
        )
        self._save_start_btn.grid(row=0, column=0, padx=(0, 6), sticky="ew")

        self._stop_btn = ctk.CTkButton(
            btn_row,
            text="Stop Schedule",
            fg_color="#4B5563",
            hover_color="#374151",
            command=self._on_stop_schedule,
        )
        self._stop_btn.grid(row=0, column=1, padx=6, sticky="ew")

        self._run_now_btn = ctk.CTkButton(
            btn_row,
            text="Run Now",
            fg_color="#16A34A",
            hover_color="#15803D",
            command=self._on_run_now,
        )
        self._run_now_btn.grid(row=0, column=2, padx=(6, 0), sticky="ew")

        # 6. Activity Log Card
        log_card = ctk.CTkFrame(self)
        log_card.grid(row=5, column=0, padx=18, pady=(6, 16), sticky="nsew")
        log_card.grid_columnconfigure(0, weight=1)
        log_card.grid_rowconfigure(1, weight=1)

        log_header = ctk.CTkFrame(log_card, fg_color="transparent")
        log_header.grid(row=0, column=0, padx=12, pady=(10, 4), sticky="ew")
        log_header.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            log_header,
            text="Activity Log",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkButton(
            log_header,
            text="Clear View",
            width=88,
            height=26,
            fg_color="#4B5563",
            hover_color="#374151",
            command=self._clear_log_view,
        ).grid(row=0, column=1, sticky="e")

        self._log_box = ctk.CTkTextbox(
            log_card,
            font=ctk.CTkFont(family="Consolas", size=12),
            wrap="word",
            state="disabled",
        )
        self._log_box.grid(row=1, column=0, padx=12, pady=(0, 12), sticky="nsew")

    def _load_initial_state(self) -> None:
        cfg = self._scheduler.get_config()
        self._source_entry.insert(0, str(cfg.get("source_folder", "")))
        self._dest_entry.insert(0, str(cfg.get("destination_folder", "")))

        self._current_time_format = "12h"
        saved_time = str(cfg.get("schedule_time", "08:00")).strip()
        canonical_time, _err = to_24h_time(saved_time, "24h")
        self._selected_time_24h = canonical_time or "08:00"
        self._refresh_time_picker_button()

        mode = str(cfg.get("transfer_mode", "Move"))
        self._mode_selector.set(mode if mode in ("Move", "Copy") else "Move")
        self._refresh_folder_labels()
        self._refresh_password_hint()

    # ------------------------------------------------------------------
    # Thread-Safe Queue Producers & Main-Thread Consumer
    # ------------------------------------------------------------------

    def _enqueue_log(self, message: str) -> None:
        self._ui_queue.put(("log", message))

    def _enqueue_state(self, status_text: str) -> None:
        self._ui_queue.put(("state", status_text))

    def _enqueue_run_complete(self, result: TransferResult, is_scheduled: bool) -> None:
        self._ui_queue.put(("run_complete", (result, is_scheduled)))

    def _drain_ui_queue(self) -> None:
        if self._is_closing:
            return

        try:
            while True:
                try:
                    event_type, payload = self._ui_queue.get_nowait()
                except queue.Empty:
                    break

                try:
                    if event_type == "log":
                        self._append_log_line(str(payload))
                    elif event_type == "state":
                        self._refresh_status_badge(str(payload))
                    elif event_type == "run_complete":
                        self._refresh_status_badge(self._scheduler.get_status_text())
                    elif event_type == "show":
                        self._restore_window()
                    elif event_type == "run_now":
                        self._on_run_now()
                    elif event_type == "quit":
                        self._quit_app()
                        return
                except Exception as exc:
                    self._logger.error("UI event error (%s): %s", event_type, exc)
        finally:
            if not self._is_closing:
                self._poll_after_id = self.after(_QUEUE_POLL_MS, self._drain_ui_queue)

    # ------------------------------------------------------------------
    # UI Helpers & Actions
    # ------------------------------------------------------------------

    def _browse_folder(self, entry: ctk.CTkEntry, title: str) -> None:
        initial_dir = entry.get().strip() or None
        selected = filedialog.askdirectory(title=title, initialdir=initial_dir)
        if selected:
            entry.delete(0, "end")
            entry.insert(0, selected)
            self._refresh_folder_labels()

    def _refresh_folder_labels(self) -> None:
        self._source_label.configure(
            text=format_folder_label("Source Folder", self._source_entry.get())
        )
        self._dest_label.configure(
            text=format_folder_label("Destination Folder", self._dest_entry.get())
        )

    def _toggle_password_visibility(self) -> None:
        mask = "" if self._show_pw_var.get() else "•"
        self._pw_entry.configure(show=mask)
        self._confirm_pw_entry.configure(show=mask)

    def _refresh_password_hint(self) -> None:
        exists = has_password()
        self._password_hint_label.configure(
            text=_SAVED_PASSWORD_HINT if exists else _MISSING_PASSWORD_HINT
        )

    def _refresh_status_badge(self, status_text: str) -> None:
        formatted_status = format_status_text(status_text, self._current_time_format)
        self._status_label.configure(
            text=formatted_status,
            fg_color=status_badge_color(formatted_status),
        )
        run_state = "disabled" if self._scheduler.is_transfer_active else "normal"
        self._run_now_btn.configure(state=run_state)

    def _refresh_time_picker_button(self) -> None:
        display_text = format_display_time(self._selected_time_24h, self._current_time_format)
        self._time_picker_btn.configure(text=f"{display_text}  ▾")

    def _open_time_picker(self) -> None:
        if self._active_time_popup is not None:
            try:
                self._active_time_popup._close_popup()
            except Exception:
                pass
            self._active_time_popup = None

        self._active_time_popup = TimePickerPopup(
            self,
            initial_time_24h=self._selected_time_24h,
            time_format=self._current_time_format,
            anchor_widget=self._time_picker_btn,
            on_confirm=self._on_time_picked,
        )

    def _on_time_picked(self, new_time_24h: str) -> None:
        self._active_time_popup = None
        self._selected_time_24h = new_time_24h
        self._refresh_time_picker_button()

    def _append_log_line(self, line: str) -> None:
        self._log_box.configure(state="normal")
        try:
            self._log_box.insert("end", line + "\n")
            line_count = int(self._log_box.index("end-1c").split(".")[0])
            if line_count > MAX_LOG_LINES:
                excess = line_count - MAX_LOG_LINES
                self._log_box.delete("1.0", f"{excess + 1}.0")
            self._log_box.see("end")
        finally:
            self._log_box.configure(state="disabled")

    def _clear_log_view(self) -> None:
        self._log_box.configure(state="normal")
        try:
            self._log_box.delete("1.0", "end")
        finally:
            self._log_box.configure(state="disabled")

    def _collect_form_config(self) -> tuple[dict[str, Any], str | None]:
        cfg = {
            "source_folder": self._source_entry.get().strip(),
            "destination_folder": self._dest_entry.get().strip(),
            "schedule_time": self._selected_time_24h,
            "time_format": self._current_time_format,
            "transfer_mode": self._mode_selector.get(),
        }
        return cfg, None

    def _validate_and_apply_form(self, *, start_schedule: bool) -> bool:
        cfg, time_error = self._collect_form_config()
        if time_error:
            # Replace generic 24h validation error with format-specific message
            cfg_for_other_checks = {**cfg, "schedule_time": "08:00"}
            errors = [time_error] + validate_config(
                cfg_for_other_checks, require_existing_source=True
            )
        else:
            errors = validate_config(cfg, require_existing_source=True)

        pw = self._pw_entry.get()
        confirm = self._confirm_pw_entry.get()
        new_password, pw_error = resolve_password_update(
            pw,
            confirm,
            password_exists=has_password(),
        )
        if pw_error:
            errors.append(pw_error)

        if errors:
            messagebox.showerror("Validation Error", "\n".join(errors), parent=self)
            return False

        if new_password is not None:
            set_password(new_password)
            self._pw_entry.delete(0, "end")
            self._confirm_pw_entry.delete(0, "end")
            self._refresh_password_hint()
            self._logger.info("Encryption password updated in Windows Credential Manager.")

        self._scheduler.update_config(cfg, persist=True)
        if start_schedule:
            self._scheduler.start()
        return True

    def _on_save_and_start(self) -> None:
        self._validate_and_apply_form(start_schedule=True)

    def _on_stop_schedule(self) -> None:
        self._scheduler.stop(disable_in_config=True)

    def _on_run_now(self) -> None:
        if self._scheduler.is_transfer_active:
            return
        if not self._validate_and_apply_form(start_schedule=False):
            return
        self._run_now_btn.configure(state="disabled")
        self._scheduler.run_now(async_run=True)

    # ------------------------------------------------------------------
    # System Tray & Clean Shutdown
    # ------------------------------------------------------------------

    def _on_tray_open(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        self._ui_queue.put(("show", None))

    def _on_tray_run_now(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        self._ui_queue.put(("run_now", None))

    def _on_tray_quit(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        self._ui_queue.put(("quit", None))
        try:
            icon.stop()
        except Exception:
            pass

    def _start_tray_icon(self) -> None:
        try:
            menu = pystray.Menu(
                pystray.MenuItem("Open Auto Transfer", self._on_tray_open, default=True),
                pystray.MenuItem("Run Now", self._on_tray_run_now),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit", self._on_tray_quit),
            )
            self._tray_icon = pystray.Icon(
                "AutoTransferV1",
                create_tray_icon_image(),
                "Auto Transfer V1",
                menu=menu,
            )
            self._tray_thread = threading.Thread(
                target=self._tray_icon.run,
                name="SystemTrayThread",
                daemon=True,
            )
            self._tray_thread.start()
        except Exception as exc:
            self._tray_icon = None
            self._tray_thread = None
            self._logger.warning("System tray initialization failed (%s).", exc)

    def _restore_window(self) -> None:
        self.deiconify()
        self.lift()
        self.focus_force()

    def _on_window_close(self) -> None:
        if self._tray_icon is not None:
            self.withdraw()
            self._logger.info("Application minimized to system tray.")
            if not self._notified_tray_minimize:
                self._notified_tray_minimize = True
                try:
                    self._tray_icon.notify(
                        "Still running in the system tray. Right-click the tray icon to open or quit.",
                        "Auto Transfer V1",
                    )
                except Exception:
                    pass
            return

        self._quit_app()

    def _quit_app(self) -> None:
        if self._is_closing:
            return
        self._is_closing = True

        if self._poll_after_id is not None:
            try:
                self.after_cancel(self._poll_after_id)
            except Exception:
                pass
            self._poll_after_id = None

        set_ui_callback(self._logger, None)
        self._scheduler.set_callbacks(on_state_change=None, on_run_complete=None)

        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None

        self._scheduler.stop(disable_in_config=False)
        close_logger_handlers(self._logger)

        try:
            self.quit()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass
