"""The download-and-run desktop mode: data folder, key, backup and restore, Quit."""

import io
import os
import sqlite3
import stat
import sys
import uuid
import zipfile

import pytest
from fastapi.testclient import TestClient

from cpa_tax import desktop
from cpa_tax.api.app import app


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("CPA_TAX_DATA_DIR", str(tmp_path / "data"))
    return desktop.data_dir()


def _make_db(path, value="hello"):
    con = sqlite3.connect(path)
    con.execute("create table t (v text)")
    con.execute("insert into t values (?)", (value,))
    con.commit()
    con.close()


def test_data_dir_override_is_created(folder):
    assert folder.is_dir() and folder.name == "data"


def test_field_key_is_created_once_and_private(folder):
    first = desktop.field_key(folder)
    assert desktop.field_key(folder) == first
    from cryptography.fernet import Fernet
    Fernet(first.encode())                      # a valid key
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(folder / desktop.KEY_FILE).st_mode) == 0o600


def test_restore_swaps_files_and_keeps_old_ones(folder):
    _make_db(folder / desktop.DB_FILE, "old")
    old_key = desktop.field_key(folder)
    backup = folder / "b.db"
    _make_db(backup, "new")
    with zipfile.ZipFile(folder / desktop.RESTORE_FILE, "w") as z:
        z.write(backup, desktop.DB_FILE)
        z.writestr(desktop.KEY_FILE, "new-key")
    kept = desktop.apply_pending_restore(folder)
    assert kept and not (folder / desktop.RESTORE_FILE).exists()
    assert (folder / desktop.KEY_FILE).read_text() == "new-key"
    assert sqlite3.connect(folder / desktop.DB_FILE).execute("select v from t").fetchone() == ("new",)
    assert (desktop.Path(kept) / desktop.KEY_FILE).read_text().strip() == old_key
    assert desktop.apply_pending_restore(folder) is None


@pytest.fixture
def owner(folder, monkeypatch):
    _make_db(folder / desktop.DB_FILE)
    desktop.field_key(folder)
    monkeypatch.setenv("CPA_TAX_DESKTOP", "1")
    with TestClient(app) as c:
        r = c.post("/app/signup", data={
            "business_name": "Desk Top LLC", "owner_name": "Owner", "email": f"owner-{uuid.uuid4().hex[:8]}@desktop.test",
            "password": "correct-horse", "state": "TX", "entity_type": "single_member_llc", "ein": "",
            "deposit_schedule": "monthly"})
        assert r.status_code == 200
        yield c


def test_settings_shows_data_folder_backup_and_quit(owner, folder):
    page = owner.get("/app/settings").text
    assert str(folder) in page and "Download backup" in page and "Quit app" in page
    assert "Getting started" in owner.get("/app").text


def test_backup_download_contains_db_and_key(owner, folder):
    r = owner.get("/app/settings/backup")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert z.read(desktop.KEY_FILE).decode().strip() == (folder / desktop.KEY_FILE).read_text().strip()
    assert z.read(desktop.DB_FILE).startswith(b"SQLite format 3")


def test_restore_upload_is_validated_then_staged(owner, folder):
    r = owner.post("/app/settings/restore", files={"backup": ("x.zip", b"not a zip", "application/zip")})
    assert "not a CPA Tax Platform backup" in r.text and not (folder / desktop.RESTORE_FILE).exists()
    good = owner.get("/app/settings/backup").content
    r = owner.post("/app/settings/restore", files={"backup": ("b.zip", good, "application/zip")})
    assert "Backup received" in r.text and (folder / desktop.RESTORE_FILE).read_bytes() == good


def test_quit_stops_the_server(owner, monkeypatch):
    class Fake:
        should_exit = False
    fake = Fake()
    monkeypatch.setattr(desktop, "_server", fake)
    r = owner.post("/app/quit")
    assert r.status_code == 200 and "has stopped" in r.text and fake.should_exit


def test_backup_is_off_outside_desktop_mode(owner, monkeypatch):
    monkeypatch.delenv("CPA_TAX_DESKTOP")
    r = owner.get("/app/settings/backup")
    assert "desktop app" in r.text and "Quit app" not in owner.get("/app/settings").text

