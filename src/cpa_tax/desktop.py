"""Desktop launcher: run the app on this computer with no setup.

Double-clicking the packaged app (or running `cpa-tax-desktop`) does this:

1. Picks a private data folder for this user:
     macOS    ~/Library/Application Support/CPA Tax Platform
     Windows  %APPDATA%\\CPA Tax Platform
     Linux    ~/.local/share/cpa-tax-platform
   (override with CPA_TAX_DATA_DIR).
2. Keeps the database (SQLite) and the field-encryption key there. The key is
   created once, readable only by this user, and reused on every start, so
   SSNs and tax IDs stay readable across restarts.
3. Applies a pending restore, if the user uploaded a backup.
4. Starts the web server on 127.0.0.1 only (not reachable from the network)
   and opens the browser. Starting it again while it runs just reopens the
   browser.

The app stops from the "Quit" button in the sidebar.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import shutil
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
import zipfile
from pathlib import Path

APP_NAME = "CPA Tax Platform"
DEFAULT_PORT = 8765
DB_FILE = "cpa_tax.db"
KEY_FILE = "field.key"
STATE_FILE = "server.json"
RESTORE_FILE = "restore-pending.zip"

_server = None   # the running uvicorn.Server, so the Quit button can stop it


def data_dir() -> Path:
    if override := os.environ.get("CPA_TAX_DATA_DIR"):
        path = Path(override)
    elif sys.platform == "darwin":
        path = Path.home() / "Library" / "Application Support" / APP_NAME
    elif sys.platform.startswith("win"):
        path = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / APP_NAME
    else:
        path = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "cpa-tax-platform"
    path.mkdir(parents=True, exist_ok=True)
    return path


def field_key(folder: Path) -> str:
    """The encryption key for SSNs and tax IDs: created once, then reused."""
    from cryptography.fernet import Fernet

    path = folder / KEY_FILE
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(Fernet.generate_key().decode())
    return path.read_text().strip()


def apply_pending_restore(folder: Path) -> str | None:
    """Swap in a backup uploaded from Settings. The current files are kept in
    a dated folder first, so a restore can itself be undone."""
    pending = folder / RESTORE_FILE
    if not pending.exists():
        return None
    keep = folder / "before-restore" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    keep.mkdir(parents=True)
    for name in (DB_FILE, KEY_FILE):
        if (folder / name).exists():
            shutil.move(str(folder / name), keep / name)
    with zipfile.ZipFile(pending) as z:
        for name in (DB_FILE, KEY_FILE):
            (folder / name).write_bytes(z.read(name))
    os.chmod(folder / KEY_FILE, 0o600)
    pending.unlink()
    return str(keep)


def configure(folder: Path) -> None:
    """Point the app at the data folder. Must run before cpa_tax.db is imported."""
    os.environ["CPA_TAX_DATA_DIR"] = str(folder)
    os.environ["CPA_TAX_DESKTOP"] = "1"
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{(folder / DB_FILE).as_posix()}")
    os.environ["CPA_TAX_FIELD_KEY"] = field_key(folder)


def _alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
            return r.status == 200
    except OSError:
        return False


def _free_port(preferred: int) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if not sys.platform.startswith("win"):     # same as uvicorn: ignore TIME_WAIT from the last run
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    raise RuntimeError("no free port")


def _open_when_ready(url: str, port: int) -> None:
    for _ in range(100):
        if _alive(port):
            webbrowser.open(url)
            return
        time.sleep(0.1)


def request_quit() -> bool:
    """Called by the Quit button. Returns False when not running as the desktop app."""
    if _server is None:
        return False
    _server.should_exit = True
    return True


def main(argv: list[str] | None = None) -> int:
    global _server
    parser = argparse.ArgumentParser(prog="cpa-tax-desktop", description=f"Run {APP_NAME} on this computer.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true", help="don't open a browser window")
    args = parser.parse_args(argv)

    folder = data_dir()
    state = folder / STATE_FILE
    if state.exists():
        with contextlib.suppress(ValueError, OSError):
            running = json.loads(state.read_text())["port"]
            if _alive(running):          # already running: just bring it up
                if not args.no_browser:
                    webbrowser.open(f"http://127.0.0.1:{running}/app")
                return 0

    log = open(folder / "app.log", "a", buffering=1)  # noqa: SIM115 - lives as long as the process
    if sys.stdout is None or not sys.stdout.isatty():   # windowed app: no console to write to
        sys.stdout = sys.stderr = log
    restored = apply_pending_restore(folder)
    if restored:
        print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} restored a backup; previous data kept in {restored}")
    configure(folder)

    import uvicorn

    from cpa_tax.api.app import app

    port = _free_port(args.port)
    state.write_text(json.dumps({"port": port, "pid": os.getpid()}))
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {APP_NAME} on http://127.0.0.1:{port}/app, data in {folder}")
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", log_config=None)
    _server = uvicorn.Server(config)
    if not args.no_browser:
        threading.Thread(target=_open_when_ready, args=(f"http://127.0.0.1:{port}/app", port), daemon=True).start()
    try:
        _server.run()
    finally:
        with contextlib.suppress(OSError):
            state.unlink()
    return 0


if __name__ == "__main__":
    sys.exit(main())
