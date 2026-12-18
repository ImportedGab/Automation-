"""Background daily scheduler with overlap guard and last_run_date persistence."""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from config_manager import (
    DEFAULT_CONFIG,
    DEFAULT_CONFIG_PATH,
    get_password,
    load_config,
    save_config,
    validate_config,
    validate_schedule_time,
)
from transfer_worker import TransferResult, run_transfer


def should_trigger(now: datetime, schedule_time: str, last_run_date: str) -> bool:
    """Return True if a scheduled transfer should run at `now`.

    Open Decision (Section 6): Currently uses strict exact-minute matching as the
    temporary V1 default. Switching to missed-schedule catch-up later only requires
    changing `current_hhmm == schedule_time` to `current_hhmm >= schedule_time`.
    """
    if not validate_schedule_time(schedule_time):
        return False

    today = now.strftime("%Y-%m-%d")
    if last_run_date == today:
        return False

    current_hhmm = now.strftime("%H:%M")
    return current_hhmm == schedule_time


class TransferScheduler:
    """Manages daily scheduled transfers and manual Run Now execution safely."""

    def __init__(
        self,
        config_path: Path | str = DEFAULT_CONFIG_PATH,
        logger: logging.Logger | None = None,
        *,
        poll_interval_seconds: float = 30.0,
        transfer_fn: Callable[..., TransferResult] = run_transfer,
        password_provider: Callable[[], str | None] = get_password,
        now_provider: Callable[[], datetime] = datetime.now,
        on_state_change: Callable[[str], None] | None = None,
        on_run_complete: Callable[[TransferResult, bool], None] | None = None,
    ) -> None:
        self._config_path = Path(config_path)
        self._logger = logger or logging.getLogger("auto_transfer_v1")
        self._poll_interval_seconds = float(poll_interval_seconds)
        self._transfer_fn = transfer_fn
        self._password_provider = password_provider
        self._now_provider = now_provider
        self._on_state_change = on_state_change
        self._on_run_complete = on_run_complete

        self._config_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._config: dict[str, Any] = load_config(self._config_path)

    def set_callbacks(
        self,
        *,
        on_state_change: Callable[[str], None] | None = None,
        on_run_complete: Callable[[TransferResult, bool], None] | None = None,
    ) -> None:
        """Attach or clear UI lifecycle callbacks safely."""
        self._on_state_change = on_state_change
        self._on_run_complete = on_run_complete

    @property
    def is_running(self) -> bool:
        """Return True if the background scheduler thread is currently alive."""
        with self._lifecycle_lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def is_transfer_active(self) -> bool:
        """Return True if a transfer (manual or scheduled) is currently running."""
        return self._run_lock.locked()

    def get_config(self) -> dict[str, Any]:
        """Return a thread-safe copy of the current in-memory configuration."""
        with self._config_lock:
            return self._config.copy()

    def get_status_text(self) -> str:
        """Return a human-readable status string suitable for the UI status label."""
        if self.is_transfer_active:
            return "Running..."
        with self._config_lock:
            enabled = bool(self._config.get("schedule_enabled", False))
            schedule_time = str(self._config.get("schedule_time", ""))
        if self.is_running and enabled:
            return f"Active — Next run at {schedule_time}"
        return "Stopped"

    def update_config(
        self,
        new_config: dict[str, Any],
        *,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Update scheduler config; resets last_run_date when schedule_time changes."""
        with self._config_lock:
            old_schedule_time = str(self._config.get("schedule_time", ""))
            merged = self._config.copy()
            for key in DEFAULT_CONFIG:
                if key in new_config:
                    merged[key] = new_config[key]

            new_schedule_time = str(merged.get("schedule_time", ""))
            if new_schedule_time != old_schedule_time:
                merged["last_run_date"] = ""

            if persist:
                self._config = save_config(merged, config_path=self._config_path)
            else:
                self._config = {
                    key: (bool(merged[key]) if key == "schedule_enabled" else str(merged[key] or ""))
                    for key in DEFAULT_CONFIG
                }
            updated_copy = self._config.copy()

        self._notify_state(self.get_status_text())
        return updated_copy

    def start(self) -> bool:
        """Enable the schedule and start the background polling daemon thread."""
        with self._config_lock:
            self._config["schedule_enabled"] = True
            self._config = save_config(self._config, config_path=self._config_path)
            schedule_time = str(self._config.get("schedule_time", ""))

        started_new = False
        with self._lifecycle_lock:
            if self._thread is None or not self._thread.is_alive():
                self._stop_event.clear()
                self._thread = threading.Thread(
                    target=self._poll_loop,
                    name="TransferSchedulerThread",
                    daemon=True,
                )
                self._thread.start()
                started_new = True

        if started_new:
            self._logger.info("Scheduler started (daily at %s).", schedule_time)
        self._notify_state(self.get_status_text())
        return True

    def stop(self, *, disable_in_config: bool = False, timeout: float = 5.0) -> None:
        """Stop the polling thread immediately via Event.

        Pass disable_in_config=True when the user clicks Stop Schedule.
        Pass disable_in_config=False on app exit so schedule_enabled is preserved.
        """
        if disable_in_config:
            with self._config_lock:
                self._config["schedule_enabled"] = False
                self._config = save_config(self._config, config_path=self._config_path)

        with self._lifecycle_lock:
            self._stop_event.set()
            thread = self._thread
            self._thread = None

        was_alive = False
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            was_alive = True
            thread.join(timeout=timeout)

        if was_alive or disable_in_config:
            self._logger.info("Scheduler stopped.")
        self._notify_state(self.get_status_text())

    def auto_resume_if_enabled(self) -> bool:
        """Auto-start the scheduler on app launch if enabled with valid config and password."""
        with self._config_lock:
            self._config = load_config(self._config_path)
            cfg = self._config.copy()

        if not cfg.get("schedule_enabled", False):
            return False

        errors = validate_config(cfg, require_existing_source=True)
        if errors:
            self._logger.warning("Auto-resume skipped: %s", "; ".join(errors))
            return False

        password = self._password_provider()
        if not isinstance(password, str) or not password.strip():
            self._logger.warning("Auto-resume skipped: encryption password is not configured.")
            return False

        return self.start()

    def check_once(self) -> TransferResult | None:
        """Perform a single deterministic schedule check and execute if due."""
        now = self._now_provider()
        with self._config_lock:
            if not self._config.get("schedule_enabled", False):
                return None
            if not should_trigger(
                now,
                str(self._config.get("schedule_time", "")),
                str(self._config.get("last_run_date", "")),
            ):
                return None

        if not self._run_lock.acquire(blocking=False):
            self._logger.warning(
                "Scheduled run skipped because another transfer is already in progress."
            )
            return None

        result: TransferResult | None = None
        try:
            with self._config_lock:
                if not self._config.get("schedule_enabled", False):
                    return None
                if not should_trigger(
                    now,
                    str(self._config.get("schedule_time", "")),
                    str(self._config.get("last_run_date", "")),
                ):
                    return None

                self._config["last_run_date"] = now.strftime("%Y-%m-%d")
                self._config = save_config(self._config, config_path=self._config_path)
                config_snapshot = self._config.copy()

            self._notify_state("Running...")
            self._logger.info(
                "Scheduled transfer triggered for %s.",
                config_snapshot.get("schedule_time", ""),
            )
            result = self._transfer_fn(
                config_snapshot,
                self._logger,
                password_provider=self._password_provider,
                now_provider=self._now_provider,
            )
        finally:
            self._run_lock.release()
            self._notify_state(self.get_status_text())

        if result is not None:
            self._notify_run_complete(result, True)
        return result

    def run_now(self, *, async_run: bool = False) -> TransferResult | threading.Thread | None:
        """Trigger an immediate manual transfer without modifying last_run_date."""
        if not self._run_lock.acquire(blocking=False):
            self._logger.warning("Transfer already in progress; manual run skipped.")
            return None

        config_snapshot = self.get_config()

        def _execute_manual() -> TransferResult:
            try:
                self._notify_state("Running...")
                self._logger.info("Manual transfer started.")
                result = self._transfer_fn(
                    config_snapshot,
                    self._logger,
                    password_provider=self._password_provider,
                    now_provider=self._now_provider,
                )
            finally:
                self._run_lock.release()
                self._notify_state(self.get_status_text())

            self._notify_run_complete(result, False)
            return result

        if async_run:
            worker = threading.Thread(
                target=_execute_manual,
                name="ManualTransferThread",
                daemon=True,
            )
            try:
                worker.start()
            except Exception:
                self._run_lock.release()
                raise
            return worker

        return _execute_manual()

    def _poll_loop(self) -> None:
        """Background daemon polling loop checking schedule state periodically."""
        while not self._stop_event.is_set():
            try:
                self.check_once()
            except Exception as exc:
                self._logger.error("Scheduler poll error: %s", exc)
            if self._stop_event.wait(self._poll_interval_seconds):
                break

    def _notify_state(self, status_text: str) -> None:
        if self._on_state_change is None:
            return
        try:
            self._on_state_change(status_text)
        except Exception:
            pass

    def _notify_run_complete(self, result: TransferResult, is_scheduled: bool) -> None:
        if self._on_run_complete is None:
            return
        try:
            self._on_run_complete(result, is_scheduled)
        except Exception:
            pass
