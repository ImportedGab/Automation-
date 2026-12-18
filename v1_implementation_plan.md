# V1 Implementation Plan: Scheduled Encrypted File Transfer App

## 1. Objective & V1 Scope
Build a lightweight Windows desktop application in Python to save time on repetitive manual transfers by automatically archiving, encrypting, and transferring completed files from a single **Source Folder (Folder A)** to a single **Destination Folder (Folder B)** on a daily schedule.

* **In Scope (V1):**
  * Single Source Folder (**top-level files only**; nested subfolders are ignored) → Single Destination Folder.
  * Daily schedule timer + manual **Run Now** trigger + **Stop Schedule** control.
  * `Copy` and `Move` transfer modes.
  * AES-256 `.7z` compression & encryption with encrypted headers (`py7zr`, `header_encryption=True`), hiding filenames and prompting for a password immediately when opened in 7-Zip / WinRAR.
  * Secure credential storage in Windows Credential Manager (`keyring`).
  * Rotating local log file (`transfer.log`) + live UI Activity Log.
  * Windows system tray integration (`pystray` + `Pillow`) so clicking the window close button (`X`) minimizes to the tray and keeps the background schedule running, with tray **Open** and **Quit** options.
  * Automated test suite (`pytest`) + manual End-to-End QA checklist.
* **Out of Scope / Deferred to V1.1+:**
  * Recursive subfolder transfers, multi-folder/multi-job parallel scheduling, retention/auto-delete rules, and web admin dashboards.
  * Standalone Windows `.exe` packaging (`PyInstaller`).
* **Performance Constraint:** Perform all compression, verification, and transfer work on a background worker thread using lightweight Python file operations—never blocking the UI thread or invoking Windows Explorer-style file copying.

---

## 2. Tech Stack & Packages
Install packages only from verified HTTPS sources (PyPI):

* **Language:** Python 3.10+ *(verified local environment: Python 3.12.10)*
* **Desktop UI:** `customtkinter` (modern dark/light desktop interface)
* **Compression & Encryption:** `py7zr>=0.22.0` (AES-256 `.7z` encryption with `header_encryption=True`, compatible with 7-Zip / WinRAR; hides filenames and prompts for password immediately on archive open)
* **Secrets Management:** `keyring` (stores default encryption password securely in Windows Credential Manager)
* **System Tray:** `pystray` + `Pillow` (minimizes to Windows system tray on window close so the daily schedule keeps running, with a clean tray **Quit** exit)
* **Testing (Dev/QA):** `pytest` (automated unit & integration tests for engine, encryption, locks, and scheduler)
* **Deferred (V1.1+):** `pyinstaller`

---

## 3. Project Structure
```text
auto_transfer_v1/
├── main.py              # App entry point (initializes UI, config, logger, and scheduler)
├── ui.py                # CustomTkinter main window, inputs, status bar, and log viewer
├── config_manager.py    # Read/write config.json + keyring password get/set helpers
├── transfer_worker.py   # Core Validate -> Compress -> Verify -> Clean engine (py7zr)
├── scheduler.py         # Background 30-second polling thread + last_run_date guard
├── logger_setup.py      # Dual logger (rotating transfer.log + UI log queue/callback)
├── requirements.txt     # Pinned V1 dependencies
├── tests/               # Automated pytest unit & integration tests
├── config.json          # Auto-generated at runtime (no secrets; anchored to app dir)
└── transfer.log         # Auto-generated rotating log (anchored to app dir)
```

> **Path Anchoring:** Resolve `config.json` and `transfer.log` relative to `Path(__file__).resolve().parent` (not the process working directory) so the app reads/writes consistently no matter how `main.py` is launched.

---

## 4. Data Persistence & Security Rules
* **`config.json` (Non-Sensitive Settings Only):**
  ```json
  {
    "source_folder": "C:\\Folder_A",
    "destination_folder": "C:\\Folder_B",
    "schedule_time": "08:00",
    "transfer_mode": "Move",
    "schedule_enabled": false,
    "last_run_date": ""
  }
  ```
* **Windows Credential Manager (`keyring`):** Store and retrieve the default encryption password under a fixed service/account key (e.g., `service="AutoTransferV1"`, `username="default_zip_password"`). Pass UTF-8 `str` passwords directly to `py7zr` and reject empty or whitespace-only passwords.
* **Zero Plaintext Leakage:** Never write, print, log, or serialize the encryption password into `config.json`, `transfer.log`, exception messages, or the UI Activity Log.
* **Log Rotation:** Use `RotatingFileHandler` (e.g., 1 MB max size, 3 backup files) so `transfer.log` stays bounded over long-term daily use.

---

## 5. UI & Core Execution Flow

### UI Layout (`ui.py`)
* **Folder Pickers:** Source Folder (Folder A) and Destination Folder (Folder B) text fields with **Browse** buttons.
* **Schedule & Mode Controls:** 24-hour time input (`HH:MM`, e.g., `08:00`) and **Transfer Mode** selector (`Copy` or `Move`).
* **Encryption Settings:** **Default Encryption Password** field (masked `••••••`), **Confirm Password** field, and a Show/Hide toggle.
  * When a password is already saved in Windows Credential Manager, display a clear hint (*"Password saved — leave blank to keep current"*) so users can change folders, schedule time, or transfer mode without re-typing the password.
* **Action Buttons:**
  * **Save & Start Schedule** (validates inputs, saves `config.json`, updates `keyring` only if a new password was entered, and activates the scheduler).
  * **Stop Schedule** (pauses/stops the daily schedule without erasing saved config).
  * **Run Now** (triggers an immediate background transfer; disabled while a transfer is running).
* **Live Feedback:** Status indicator (`Active — Next run at 08:00` / `Stopped` / `Running...`) and a read-only scrollable **Activity Log** panel updated thread-safely via `after()`.
* **Minimize to Tray & Clean Shutdown:**
  * Clicking the window close button (`X`) hides the window to the Windows system tray (`pystray` + `Pillow`) without stopping the background scheduler.
  * The tray icon menu provides **Open / Restore** (shows the window again) and **Quit** (stops the tray icon, signals the scheduler's `threading.Event` to exit immediately without overwriting `schedule_enabled`, closes log handlers, and exits cleanly).

### Safe Execution Pipeline (`Validate → Compress → Verify → Clean`)
1. **Pre-Run Validation:**
   * Verify `source_folder` exists and `destination_folder` exists (create Destination if missing).
   * Reject configurations where `source_folder` and `destination_folder` resolve to the same directory (prevents re-zipping or deleting output archives).
   * Fetch the default password from `keyring`. If missing/empty, **abort immediately**, log an `ERROR`, and write **no** unencrypted files.
   * Scan **top-level files only** in `source_folder` (subfolders are ignored). Automatically skip Windows/temp helper clutter (`desktop.ini`, `Thumbs.db`, `~$*`, `*.tmp`, `*.part`, `*.crdownload`) so completed user files transfer cleanly.
   * If no eligible files remain, log `INFO: No files found to transfer` and exit cleanly without creating an empty archive.
2. **Compress & Encrypt (`py7zr`):**
   * Create a staging archive in Destination (`Transfer_YYYY-MM-DD_HHMMSS.7z.tmp`, adding a numeric suffix `_1`, `_2` if a file with that timestamp already exists) using AES-256 encryption and `header_encryption=True` (so filenames are hidden and opening/double-clicking the `.7z` triggers an immediate password prompt).
   * Iterate through eligible files one by one:
     * In `Move` mode, perform a non-destructive Windows lock pre-check (`kernel32.CreateFileW` with `GENERIC_READ | DELETE` and `dwShareMode=0`) before packing so a file accidentally left open in an app like Excel (which allows read-sharing but blocks deletion) is skipped cleanly instead of half-processed.
     * Wrap archiving in `try/except PermissionError` as a safety fallback. Track successfully packed files separately; if a file is locked, skip it, log `FAILED: File in use (<filename>)`, and continue with remaining files.
3. **Verify & Finalize:**
   * If zero files were packed, delete the `.7z.tmp` staging file and exit cleanly.
   * Reopen `.7z.tmp` with `py7zr.SevenZipFile(..., mode="r", password=password)`, confirm `size > 0`, verify `getnames()` matches the packed files, and run `zf.testzip()` (validates AES-256 decryption and CRC integrity on every entry).
   * If verification passes (`testzip() is None`), atomically rename `.7z.tmp` → `.7z` via `os.replace()`. If verification fails, delete `.7z.tmp`, log `ERROR`, and **never** delete any source files.
4. **Clean Up (`Move` Mode Only):**
   * Only after Step 3 passes, delete **only** the verified packed source files.
   * Wrap each `os.remove()` in `try/except OSError` so a file locked mid-run logs a warning without crashing cleanup for the remaining files.
   * Never delete locked/skipped files, ignored subfolders, or any source files in `Copy` mode.
5. **Scheduler Guard (`scheduler.py`):**
   * Run a daemon background thread polling every 30 seconds using `stop_event.wait(30)` for instant shutdown.
   * Guard execution with a non-blocking `threading.Lock` so manual **Run Now** and scheduled runs can never overlap.
   * Trigger automatically when `schedule_enabled` is `True`, current `HH:MM` matches `schedule_time`, **and** `last_run_date != today`. Update `last_run_date` immediately on scheduled trigger to prevent double-firing.
   * Manual **Run Now** does **not** update `last_run_date` (so manual runs never block that day's scheduled run).
   * Updating `schedule_time` via **Save & Start Schedule** resets `last_run_date` so a rescheduled time later the same day will still fire.
   * On app relaunch, if `schedule_enabled` is `True` and a valid config + saved password exist, auto-resume the schedule.

---

## 6. Open Decisions (Pending Mentor Confirmation)
* **Missed Schedule Behavior (PC asleep or app closed at scheduled time):** *On hold pending mentor confirmation.*
  * **Temporary V1 Default:** Strict exact-minute match (if missed, wait until the next day's scheduled time).
  * **Implementation Note:** Isolate the time-trigger check in a single helper method (`should_trigger(now, schedule_time, last_run_date)`) so switching to catch-up mode (`now >= schedule_time`) later is a one-line change once mentors confirm.

---

## 7. Build Milestones (V1 Core + QA)
1. **Milestone 1 — Core Engine (`config_manager.py`, `logger_setup.py`, `transfer_worker.py`):**
   Implement anchored `config.json` loading/saving, `keyring` UTF-8 password helpers, rotating dual logging, and the `Validate → Compress → Verify → Clean` pipeline with `py7zr` AES-256 + header encryption, top-level filtering, and lock safety checks. Verify with automated `pytest` tests before adding UI.
2. **Milestone 2 — Background Scheduler (`scheduler.py`):**
   Implement the 30-second `threading.Event` polling loop, `should_trigger()` helper, `last_run_date` rules, and non-blocking `threading.Lock` overlap guard. Verify with automated `pytest` scheduler tests.
3. **Milestone 3 — Desktop UI & System Tray (`ui.py`, `main.py`):**
   Build the `CustomTkinter` window, folder pickers, saved-password UX, **Save & Start / Stop / Run Now** controls, live status label, thread-safe UI log updates (`after()`), and `pystray` + `Pillow` system tray integration (minimize-on-close `X`, tray **Open** / **Quit** clean shutdown).
4. **Milestone 4 — End-to-End QA:**
   Run the full `pytest` suite and verify all 9 manual end-to-end test cases below (including minimize-to-tray + scheduled run + clean tray Quit).
5. **Deferred (V1.1+):**
   Standalone `.exe` packaging (`PyInstaller`).

---

## 8. End-to-End QA Checklist (V1)

| # | Test Case | Action | Expected Result |
| :--- | :--- | :--- | :--- |
| **1** | **Config Save & Reload** | Select `Test_Folder_A`, `Test_Folder_B`, schedule time, and mode; save, close, and reopen app. | All paths, time, mode, and schedule state auto-load from `config.json`; saved password hint displays without needing re-entry. |
| **2** | **Manual Run (Happy Path)** | Place a dummy file (and a nested subfolder) in Folder A and click **Run Now**. | AES-256 `.7z` appears in Folder B (`> 0` bytes, passes integrity verification); top-level file removed in `Move` mode; nested subfolder untouched; log shows `SUCCESS`. |
| **3** | **Scheduled Run** | After a manual run, drop a new file in Folder A, set schedule to `+2 minutes`, click **Save & Start Schedule**, and wait. | Transfers automatically once at the target minute (not blocked by earlier manual run); `last_run_date` prevents double-firing. |
| **4** | **Empty Folder Check** | Leave Folder A empty (or with only `Thumbs.db` / subfolders) and click **Run Now**. | No crash; no empty `.7z` created; log shows `INFO: No files found to transfer`. |
| **5** | **Locked File Safety Test** | Keep an `.xlsx` file open in Excel (or lock a test file via exclusive handle—*not* Notepad, which does not lock files) alongside a closed file; click **Run Now**. | Closed file archives normally; locked file is skipped (`PermissionError`), kept in Folder A, and logged as `FAILED: File in use (...)`. |
| **6** | **No Plaintext Secrets** | Save default password, run a transfer, then inspect `config.json` and `transfer.log` in Notepad. | Password does not appear anywhere; stored only in Windows Credential Manager. |
| **7** | **Wrong Password Rejection** | Open/double-click the generated `.7z` in 7-Zip / WinRAR without a password or with an incorrect password. | Password prompt appears immediately on open (filenames hidden); wrong password is rejected. |
| **8** | **Restart + Clean Decrypt** | Close and reopen app without re-typing password; drop a new file, click **Run Now**, and open/extract `.7z` with default password. | App retrieves saved `keyring` password automatically; opening prompts for password and extracted file opens cleanly with zero corruption. |
| **9** | **Minimize to Tray & Clean Quit** | Start schedule, click window `X` to minimize to tray, wait for scheduled run (or restore via tray **Open**), then click tray **Quit**. | Closing `X` hides window to tray while schedule stays active; **Open** restores window; **Quit** stops scheduler and exits cleanly with no orphan process. |
