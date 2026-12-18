"""Application entry point for Auto Transfer V1."""

from __future__ import annotations

import customtkinter as ctk

from logger_setup import close_logger_handlers, setup_logger
from scheduler import TransferScheduler
from ui import AutoTransferApp


def main() -> None:
    """Initialize logging, scheduler, and CustomTkinter UI with tray integration."""
    ctk.set_appearance_mode("System")
    ctk.set_default_color_theme("blue")

    logger = setup_logger()
    scheduler = TransferScheduler(logger=logger)
    try:
        scheduler.auto_resume_if_enabled()
        app = AutoTransferApp(scheduler=scheduler, logger=logger, enable_tray=True)
        app.mainloop()
    finally:
        scheduler.stop(disable_in_config=False)
        close_logger_handlers(logger)


if __name__ == "__main__":
    main()
