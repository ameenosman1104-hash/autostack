"""A new account never opens an existing shop's data: whatever happened to the main database, whichever way the account
is created, and however many workers create accounts at once. Disposable data only (see conftest)."""
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

import manage_admin
from app import create_app, main_db, tenant_db
from app.main_db import create_tenant, get_user_by_id, get_user_by_username, init_main_db
from test_admin_account_protection import NEW, OLD, make_shop, shop_file, sign_in, signed_in, sql, terminal  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def app():
    app = create_app()
    app.config.update(TESTING=True)
    return app


def marker(tid):
    return tenant_db.get_setting(tid, "marker", "")


def older_main_restored(*later, admin=True):
    """Shops on disk that the main database now in place has never heard of. AutoStack is NOT restarted."""
    init_main_db()
    first = make_shop("first", admin=admin)
    older = Path(main_db.MAIN_DB).with_name("older.db")
    shutil.copy(main_db.MAIN_DB, older)
    lost = [make_shop(name) for name in later]
    shutil.copy(older, main_db.MAIN_DB)
    return first, lost


def register(app, username):
    client = app.test_client()
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/register").get_data(as_text=True)).group(1)
    return client.post("/register", data={"business_name": "New Shop", "username": username, "email": "", "password": NEW,
                                          "confirm_password": NEW, "csrf_token": token}, follow_redirects=True)


def google_sign_up(app, username):
    client = app.test_client()
    client.get("/login")
    with client.session_transaction() as sess:
        sess["google_pending"] = {"sub": f"sub-{username}", "email": f"{username}@example.test", "expires": time.time() + 600}
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/auth/google/complete").get_data(as_text=True)).group(1)
    return client.post("/auth/google/complete", data={"action": "create", "business_name": "New Shop", "username": username,
                                                      "csrf_token": token}, follow_redirects=True)


def panel_create(app, username):
    return sign_in(app, "first").post("/admin/tenants/new", data={"business_name": "New Shop", "username": username,
                                                                  "email": "", "password": NEW}, follow_redirects=True)


# ── The three failures found before deployment ────────────────────────────

@pytest.mark.parametrize("way", [register, google_sign_up, panel_create])
def test_older_main_database_without_restart_every_web_path(app, way):
    first, lost = older_main_restored("second", "third")
    way(app, "newcomer")
    tid = get_user_by_username("newcomer")["id"]
    assert tid not in (first, *lost) and marker(tid) == ""
    assert [marker(t) for t in (first, *lost)] == ["data-of-first", "data-of-second", "data-of-third"]


def test_older_main_database_without_restart_admin_command(terminal, capsys):
    first, lost = older_main_restored("second", "third", admin=False)
    assert terminal(["create"], ["CREATE", "boss", "Main", ""], [NEW, NEW]) == 0
    boss = get_user_by_username("boss")
    assert boss["is_admin"] == 1 and boss["id"] not in (first, *lost) and marker(boss["id"]) == ""
    assert "restore it from a backup" in capsys.readouterr().out
    assert [marker(t) for t in lost] == ["data-of-second", "data-of-third"]


def test_main_database_busy_during_startup():
    first, lost = older_main_restored("second", "third")
    holder = sqlite3.connect(main_db.MAIN_DB, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        init_main_db()
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    tid, err = create_tenant("New", "newcomer", "", NEW)
    assert not err and tid not in (first, *lost) and marker(tid) == ""


# ── Concurrency across processes ──────────────────────────────────────────

WORKER = """
import logging, os, sqlite3, sys, time
logging.disable(50)
from app import main_db as m
m.MAIN_DB = sys.argv[1]
go = sys.argv[3]
open(f"{go}.{sys.argv[2]}", "w").close()
while not os.path.exists(go): time.sleep(0.001)
for i in range(6):
    tid, err = m.create_tenant("n", f"{sys.argv[2]}_{i}", "", "x" * 12)
    if err: print("ERR", err); continue
    path = os.path.join(os.environ["AUTOSTACK_DATA_DIR"], "tenants", f"{tid}.db")
    size = os.path.getsize(path)
    c = sqlite3.connect(path); c.execute("CREATE TABLE claimed (by TEXT)"); c.execute("INSERT INTO claimed VALUES (?)", (sys.argv[2],))
    c.commit(); c.close()
    print("OK", tid, size)
"""


def _race(mains, workers):
    go = Path(main_db.MAIN_DB).with_name("go")             # every worker is loaded and waiting before any starts
    procs = [subprocess.Popen([sys.executable, "-c", WORKER, str(mains[k % len(mains)]), f"w{k}", str(go)], cwd=ROOT,
                              stdout=subprocess.PIPE, text=True) for k in range(workers)]
    deadline = time.time() + 60
    while len(list(go.parent.glob("go.w*"))) < workers and time.time() < deadline:
        time.sleep(0.02)
    go.touch()
    lines = [line.split() for p in procs for line in p.communicate(timeout=90)[0].splitlines()]
    assert all(line[0] == "OK" for line in lines), lines
    return [(int(line[1]), int(line[2])) for line in lines]


@pytest.mark.parametrize("lost", ["whole", "older"])
def test_concurrent_registrations_after_partial_loss(lost):
    first, later = older_main_restored("second", "third")
    if lost == "whole":
        Path(main_db.MAIN_DB).unlink()
        init_main_db()
    before = {t: shop_file(t).read_bytes() for t in (first, *later)}
    made = _race([main_db.MAIN_DB], 5)
    ids = [tid for tid, _ in made]
    assert len(ids) == len(set(ids)) == 30 and min(ids) > max(later) and all(size == 0 for _, size in made)
    assert {t: shop_file(t).read_bytes() for t in before} == before
    assert len(sql("SELECT id FROM tenants WHERE username LIKE 'w%'")) == 30


def test_workers_on_two_different_main_databases_never_share_a_shop():
    """A worker still holding the replaced main database while others use the restored one."""
    first, later = older_main_restored("second", "third")
    other = Path(main_db.MAIN_DB).with_name("older.db")
    ids = [tid for tid, _ in _race([main_db.MAIN_DB, other], 4)]
    assert len(ids) == len(set(ids)) == 24 and not set(ids) & {first, *later}


# ── Numbers used only by leftovers, and storage that cannot be checked ────

def test_numbers_of_backups_and_invoice_folders_are_not_reused(monkeypatch, tmp_path):
    init_main_db()
    data = Path(os.environ["AUTOSTACK_DATA_DIR"])
    (data / "tenants" / ".backups").mkdir(parents=True)
    (data / "tenants" / ".backups" / "7__20260101_000000_ab.db").write_bytes(b"x")
    assert create_tenant("A", "a", "", NEW)[0] == 8
    (data / "tenants" / "11.db-wal").write_bytes(b"x")
    assert create_tenant("B", "b", "", NEW)[0] == 12
    (tmp_path / "inv" / "20").mkdir(parents=True)
    monkeypatch.setenv("AUTOSTACK_INVOICE_DIR", str(tmp_path / "inv"))
    assert create_tenant("C", "c", "", NEW)[0] == 21


def test_creation_is_refused_when_shop_files_cannot_be_checked(app, monkeypatch, caplog):
    make_shop("first")
    before, files = sql("SELECT * FROM tenants"), sorted(shop_file(1).parent.iterdir())
    real = os.listdir
    def denied(path="."):
        if "tenants" in str(path):
            raise PermissionError(13, "denied", str(path))
        return real(path)
    monkeypatch.setattr(main_db.os, "listdir", denied)
    page = register(app, "newcomer").get_data(as_text=True)
    assert "could not be created safely" in page and "denied" not in page and "tenants" not in page
    google_sign_up(app, "newcomer2")
    monkeypatch.setattr(main_db.os, "listdir", real)
    assert sql("SELECT * FROM tenants") == before and sorted(shop_file(1).parent.iterdir()) == files
    assert os.environ["AUTOSTACK_DATA_DIR"] not in caplog.text


def test_creation_is_refused_when_the_shop_folder_disappeared():
    init_main_db()
    make_shop("first")
    folder = shop_file(1).parent
    folder.rename(folder.with_name("moved-away"))
    tid, err = create_tenant("New", "newcomer", "", NEW)
    assert tid is None and "nothing was saved" in err and not folder.exists()
    assert get_user_by_username("newcomer") is None


def test_failed_creation_leaves_no_file_and_never_removes_data(app):
    init_main_db()
    make_shop("first")
    files = sorted(shop_file(1).parent.glob("*.db"))
    assert create_tenant("Again", "first", "", NEW) == (None, "Username already exists.")
    google_sign_up(app, "first")
    assert sorted(shop_file(1).parent.glob("*.db")) == files
    main_db.release_shop_file(str(shop_file(1)))
    assert marker(1) == "data-of-first"


# ── Missing, damaged and locked main database ─────────────────────────────

def _break(kind):
    path = Path(main_db.MAIN_DB)
    if kind == "missing":
        path.unlink()
    elif kind == "empty":
        path.write_bytes(b"")
    elif kind == "junk":
        path.write_bytes(b"not a database" * 500)
    elif kind == "truncated":
        path.write_bytes(path.read_bytes()[:path.stat().st_size // 2])


@pytest.mark.parametrize("kind", ["missing", "empty", "junk", "truncated"])
def test_unusable_main_database_is_refused_clearly_and_left_alone(kind, terminal, capsys):
    init_main_db()
    make_shop("first", admin=True)
    _break(kind)
    path = Path(main_db.MAIN_DB)
    before = path.read_bytes() if path.exists() else None
    shops = sorted(shop_file(1).parent.glob("*.db"))
    for argv in (["list"], ["create"], ["reset", "first"]):
        assert terminal(argv, ["first", "x", ""], [NEW, NEW]) == 1
        out = capsys.readouterr()
        assert "Nothing was changed." in out.out and "Traceback" not in out.out + out.err
        assert re.search("No AutoStack database|damaged", out.out), out.out
    if kind != "truncated":                              # a half file may still accept or refuse; either way see below
        tid, err = create_tenant("New", "newcomer", "", NEW)
        assert tid is None and "nothing was saved" in err
    assert (path.read_bytes() if path.exists() else None) == before
    assert sorted(shop_file(1).parent.glob("*.db")) == shops and marker(1) == "data-of-first"


def test_locked_main_database_is_refused_clearly(app, terminal, capsys, monkeypatch):
    make_shop("first")
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real(*a, **{**k, "timeout": 0.1}))
    before, files = sql("SELECT * FROM tenants"), sorted(shop_file(1).parent.glob("*.db"))
    holder = real(main_db.MAIN_DB, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        assert "could not be created safely" in register(app, "newcomer").get_data(as_text=True)
        assert terminal(["create"], ["boss", "Main", ""], [NEW, NEW]) == 1
        assert "The database is busy" in capsys.readouterr().out
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert sql("SELECT * FROM tenants") == before and sorted(shop_file(1).parent.glob("*.db")) == files


# ── Existing accounts ─────────────────────────────────────────────────────

def test_existing_accounts_keep_their_own_shop_after_an_older_restore(app, terminal):
    first, (second,) = older_main_restored("second")
    register(app, "newcomer")
    assert marker(first) == "data-of-first" and signed_in(sign_in(app, "first"))
    row = get_user_by_id(first)
    assert terminal(["reset", "first"], ["first"], [NEW, NEW]) == 0        # recovery changes no account number
    assert {**get_user_by_id(first), "password_hash": 0} == {**row, "password_hash": 0}
    assert marker(first) == "data-of-first" and marker(second) == "data-of-second"


def test_every_account_is_created_through_the_safe_step():
    found = [p.name for p in [*(ROOT / "app").rglob("*.py"), ROOT / "manage_admin.py"]
             if re.search(r"INSERT\s+(OR\s+\w+\s+)?INTO\s+tenants", p.read_text(encoding="utf-8"), re.I)]
    assert found == ["main_db.py"]
    assert len(re.findall(r"INSERT INTO tenants", (ROOT / "app" / "main_db.py").read_text(encoding="utf-8"))) == 1
