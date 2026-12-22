"""Administrator accounts: none is created automatically, only the server command creates or recovers one, and no web
request can delete, disable or edit one. Every test uses its own disposable data folder (see conftest)."""
import logging
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import manage_admin
from app import create_app, main_db, tenant_db
from app.main_db import create_tenant, delete_tenant, get_user_by_id, init_main_db, update_tenant
from werkzeug.security import check_password_hash, generate_password_hash

ROOT = Path(__file__).resolve().parent.parent
OLD = "old-password-for-tests"
NEW = "brave kettle orbit lantern"
CODE = "owner-1234"


@pytest.fixture
def app():
    app = create_app()
    app.config.update(TESTING=True)
    return app


def sql(query, params=()):
    conn = main_db.get_conn()
    try:
        rows = [tuple(r) for r in conn.execute(query, params).fetchall()]
        conn.commit()
        return rows
    finally:
        conn.close()


def make_shop(username, admin=False):
    tid, err = create_tenant(f"{username} Tyres", username, f"{username}@example.test", OLD)
    assert not err
    tenant_db.init_tenant_db(tid)
    tenant_db.save_setting(tid, "marker", f"data-of-{username}")
    if admin:
        sql("UPDATE tenants SET is_admin=1 WHERE id=?", (tid,))
    return tid


def shop_file(tid):
    return Path(os.environ["AUTOSTACK_DATA_DIR"]) / "tenants" / f"{tid}.db"


def sign_in(app, username, password=OLD):
    client = app.test_client()
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").get_data(as_text=True)).group(1)
    page = client.post("/login", data={"username": username, "password": password, "csrf_token": token},
                       follow_redirects=True)
    meta = re.search(r'name="csrf-token" content="([^"]+)"', page.get_data(as_text=True))
    if meta:
        client.environ_base["HTTP_X_CSRFTOKEN"] = meta.group(1)
    return client


def signed_in(client):
    return client.get("/settings/account").status_code == 200


@pytest.fixture
def terminal(monkeypatch):
    """Answers for the visible prompts and the hidden password prompts, in order."""
    def run(argv, answers=(), passwords=()):
        answers, passwords = iter(answers), iter(passwords)
        monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
        monkeypatch.setattr(manage_admin.getpass, "getpass", lambda prompt="": next(passwords))
        monkeypatch.setattr(manage_admin.sys, "stdin", type("Tty", (), {"isatty": lambda self: True})())
        return manage_admin.main(argv)
    return run


# ── Startup ───────────────────────────────────────────────────────────────

def test_fresh_install_has_no_account_and_warns_without_details(caplog):
    with caplog.at_level(logging.WARNING):
        app = create_app()
    assert sql("SELECT * FROM tenants") == []
    assert "No active administrator account" in caplog.text
    assert "password" not in caplog.text.lower() and os.environ["AUTOSTACK_DATA_DIR"] not in caplog.text
    assert not signed_in(sign_in(app, "admin", "admin123"))
    source = "".join(p.read_text(encoding="utf-8") for p in [ROOT / "manage_admin.py", *(ROOT / "app").glob("*.py")])
    assert '"admin123"' not in source and "inventorytracker.com" not in source


def test_shops_work_without_an_administrator_and_none_is_added(app):
    tid = make_shop("plainshop")
    before = sql("SELECT * FROM tenants")
    init_main_db(); init_main_db()
    assert sql("SELECT * FROM tenants") == before
    client = sign_in(app, "plainshop")
    for path in ("/", "/inventory/", "/pos/", "/debtors/", "/settings/"):
        assert client.get(path, follow_redirects=True).status_code == 200, path
    assert tenant_db.get_setting(tid, "marker") == "data-of-plainshop"


def test_existing_administrator_is_untouched_by_startup(caplog):
    init_main_db()
    make_shop("owner", admin=True)
    before = sql("SELECT * FROM tenants")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        app = create_app()
    assert sql("SELECT * FROM tenants") == before and "No active administrator" not in caplog.text
    assert signed_in(sign_in(app, "owner"))


def test_new_account_never_inherits_an_existing_shop_database():
    init_main_db()
    make_shop("first"); lost = make_shop("second")
    Path(main_db.MAIN_DB).unlink()                      # only the main database is lost
    init_main_db(); init_main_db()
    newcomer, err = create_tenant("New", "newcomer", "", OLD)
    assert not err and newcomer > lost
    assert tenant_db.get_setting(newcomer, "marker", "") == ""


# ── Web requests ──────────────────────────────────────────────────────────

def test_direct_requests_cannot_delete_disable_or_edit_any_administrator(app):
    own, other, shop = make_shop("owner", admin=True), make_shop("second", admin=True), make_shop("shop")
    client = sign_in(app, "owner")
    accounts, files = sql("SELECT * FROM tenants"), {t: shop_file(t).read_bytes() for t in (own, other)}
    attacks = [{"business_name": "x", "email": "x@example.test"},                       # is_active missing: disables
               {"business_name": "x", "email": "", "is_active": "1", "password": NEW},
               {"business_name": "x", "is_active": "0", "is_admin": "0"}]
    for viewing_as in (None, shop):                     # also while viewing as a shop
        if viewing_as:
            client.get(f"/admin/impersonate/{viewing_as}")
        for target in (own, other):
            assert client.post(f"/admin/tenants/{target}/delete").status_code == 403
            assert client.get(f"/admin/tenants/{target}/delete").status_code == 405
            assert client.get(f"/admin/tenants/{target}/edit").status_code == 403
            for data in attacks:
                assert client.post(f"/admin/tenants/{target}/edit", data=data).status_code == 403
    assert sql("SELECT * FROM tenants") == accounts
    assert {t: shop_file(t).read_bytes() for t in (own, other)} == files
    assert sql("SELECT * FROM password_events") == []
    assert signed_in(client) and signed_in(sign_in(app, "second"))


def test_database_layer_refuses_administrators_even_without_the_page_check():
    init_main_db()
    tid, called = make_shop("owner", admin=True), []
    before = sql("SELECT * FROM tenants")
    assert update_tenant(tid, is_active=0) is False and update_tenant(tid, password=NEW) is False
    assert delete_tenant(tid, lambda: called.append(1)) is False
    assert sql("SELECT * FROM tenants") == before and not called and sql("SELECT * FROM password_events") == []


def test_unknown_account_and_non_administrators_change_nothing(app):
    make_shop("owner", admin=True); victim = make_shop("victim"); make_shop("nosy")
    before = sql("SELECT * FROM tenants")
    owner = sign_in(app, "owner")
    assert owner.post("/admin/tenants/999/delete").status_code == 302
    assert owner.post("/admin/tenants/999/edit", data={"business_name": "x"}).status_code == 302
    assert not shop_file(999).exists()
    for client in (sign_in(app, "nosy"), app.test_client()):
        client.post(f"/admin/tenants/{victim}/delete")
        client.post(f"/admin/tenants/{victim}/edit", data={"business_name": "x"})
    assert sql("SELECT * FROM tenants") == before and shop_file(victim).exists()


def test_ordinary_shop_administration_still_works(app):
    make_shop("owner", admin=True); shop = make_shop("shop"); keep = make_shop("keep")
    client = sign_in(app, "owner")
    shop_client = sign_in(app, "shop")
    client.post("/admin/tenants/new", data={"business_name": "Made", "username": "made", "password": NEW})
    assert signed_in(sign_in(app, "made", NEW))
    assert client.get(f"/admin/tenants/{shop}/edit").status_code == 200
    edit = {"business_name": "Renamed", "email": "r@example.test"}
    client.post(f"/admin/tenants/{shop}/edit", data={**edit, "is_active": "1", "password": NEW})
    assert not signed_in(shop_client) and signed_in(sign_in(app, "shop", NEW))
    client.post(f"/admin/tenants/{shop}/edit", data=edit)
    assert get_user_by_id(shop)["is_active"] == 0 and not signed_in(sign_in(app, "shop", NEW))
    client.post(f"/admin/tenants/{shop}/edit", data={**edit, "is_active": "1"})
    assert signed_in(sign_in(app, "shop", NEW))
    assert client.post(f"/admin/tenants/{shop}/delete").status_code == 302
    assert get_user_by_id(shop) is None and not shop_file(shop).exists()
    assert get_user_by_id(keep) and tenant_db.get_setting(keep, "marker") == "data-of-keep"


def test_account_stays_if_its_file_cannot_be_removed():
    init_main_db()
    tid = make_shop("shop")
    def fail():
        raise PermissionError("in use")
    with pytest.raises(PermissionError):
        delete_tenant(tid, fail)
    assert get_user_by_id(tid) and shop_file(tid).exists()


# ── Server command ────────────────────────────────────────────────────────

def test_create_first_administrator_only_once(app, terminal, capsys):
    make_shop("shop")
    assert terminal(["create"], ["SHOP", "Main", ""]) == 1                        # an existing shop is not promoted
    assert terminal(["create"], ["boss", "Main", ""], ["short", "short"]) == 1
    assert terminal(["create"], ["boss", "Main", ""], [NEW, NEW + "x"]) == 1
    assert sql("SELECT COUNT(*) FROM tenants WHERE is_admin=1") == [(0,)]
    assert terminal(["create"], ["boss", "Main", ""], [NEW, NEW]) == 0
    assert sql("SELECT username, is_active FROM tenants WHERE is_admin=1") == [("boss", 1)]
    client = sign_in(app, "boss", NEW)
    assert signed_in(client) and client.get("/admin/").status_code == 200 and client.get("/inventory/").status_code == 200
    assert terminal(["create"], ["boss2", "Main", ""], [NEW, NEW]) == 1
    assert sql("SELECT COUNT(*) FROM tenants") == [(2,)]
    assert NEW not in capsys.readouterr().out


def test_create_warns_when_the_main_database_was_lost(terminal, capsys):
    init_main_db()
    make_shop("owner")
    Path(main_db.MAIN_DB).unlink()
    init_main_db()
    assert terminal(["create"], ["no"]) == 1
    assert "restore it from a backup" in capsys.readouterr().out and sql("SELECT * FROM tenants") == []


def test_reset_recovers_only_the_named_administrator(app, terminal, capsys, caplog):
    owner, other, shop = make_shop("owner", admin=True), make_shop("second", admin=True), make_shop("shop")
    devices = [sign_in(app, "owner"), sign_in(app, "owner")]
    unaffected = [sign_in(app, "second"), sign_in(app, "shop")]
    csrf = devices[0].environ_base["HTTP_X_CSRFTOKEN"]
    assert devices[0].post("/ai/setup", data={"password": OLD, "code": CODE, "confirm": CODE, "csrf_token": csrf}).status_code == 303
    code_hash = tenant_db.get_setting(owner, "ai_owner_code_hash")
    sql("INSERT INTO password_reset_tokens (tenant_id, token_hash, created_at, expires_at) VALUES (?, 'h', 1, 9999999999)", (owner,))
    others = "SELECT * FROM tenants WHERE id<>?"
    rest, profile = sql(others, (owner,)), {k: v for k, v in get_user_by_id(owner).items() if k != "password_hash"}

    for answers, passwords in ((["wrong"], []), (["owner"], ["short", "short"]), (["owner"], [NEW, "different-one"]),
                               (["owner"], [OLD, OLD]), (["owner"], ["owner-password-1", "owner-password-1"])):
        assert terminal(["reset", "owner"], answers, passwords) == 1
    assert signed_in(devices[0])

    with caplog.at_level(logging.DEBUG):
        assert terminal(["reset", "owner"], ["owner"], [NEW, NEW]) == 0
    assert not any(signed_in(d) for d in devices) and all(signed_in(c) for c in unaffected)
    assert not signed_in(sign_in(app, "owner", OLD))
    fresh = sign_in(app, "owner", NEW)
    assert signed_in(fresh) and fresh.get("/admin/").status_code == 200
    assert sql(others, (owner,)) == rest
    assert {k: v for k, v in get_user_by_id(owner).items() if k != "password_hash"} == profile
    assert sql("SELECT method FROM password_events") == [("reset on the server",)]
    assert sql("SELECT used_at IS NOT NULL FROM password_reset_tokens") == [(1,)]
    # The owner code and shop data survive; the advisor is locked until the code is entered again.
    assert tenant_db.get_setting(owner, "ai_owner_code_hash") == code_hash and tenant_db.get_setting(owner, "marker")
    assert "/ai/unlock" in fresh.get("/ai/").headers["Location"]
    csrf = fresh.environ_base["HTTP_X_CSRFTOKEN"]
    assert fresh.post("/ai/unlock", data={"code": CODE, "csrf_token": csrf}).status_code == 303
    assert fresh.get("/ai/").status_code == 200

    out = capsys.readouterr()
    for text in (out.out, out.err, caplog.text):
        assert NEW not in text and get_user_by_id(owner)["password_hash"] not in text
    for path in Path(os.environ["AUTOSTACK_DATA_DIR"]).rglob("*"):
        assert not path.is_file() or NEW.encode() not in path.read_bytes(), path


def test_reset_refuses_shop_accounts_and_reactivates_a_disabled_administrator(app, terminal):
    owner = make_shop("owner", admin=True); make_shop("shop")
    before = sql("SELECT * FROM tenants")
    for name in ("shop", "nobody", "OWNER"):
        assert terminal(["reset", name], [name], [NEW, NEW]) == 1
    assert sql("SELECT * FROM tenants") == before
    sql("UPDATE tenants SET is_active=0 WHERE id=?", (owner,))
    assert terminal(["reset", "owner"], ["owner"], [NEW, NEW]) == 0
    assert signed_in(sign_in(app, "owner", NEW))


def test_reset_stops_if_the_account_changes_while_typing(app, terminal, monkeypatch):
    owner = make_shop("owner", admin=True)
    changed = generate_password_hash("changed elsewhere meanwhile")
    real = manage_admin._new_password
    def slow(account):
        new = real(account)
        sql("UPDATE tenants SET password_hash=? WHERE id=?", (changed, owner))
        return new
    monkeypatch.setattr(manage_admin, "_new_password", slow)
    assert terminal(["reset", "owner"], ["owner"], [NEW, NEW]) == 1
    assert get_user_by_id(owner)["password_hash"] == changed


def _run(args, env, cwd, stdin=""):
    base = {k: v for k, v in os.environ.items() if k not in ("AUTOSTACK_DATA_DIR", "RENDER")}
    return subprocess.run([sys.executable, str(ROOT / "manage_admin.py"), *args], input=stdin, env={**base, **env}, cwd=cwd,
                          capture_output=True, text=True, timeout=60)


def test_command_uses_the_configured_database_and_never_echoes_arguments(app, tmp_path):
    make_shop("owner", admin=True)
    data = os.environ["AUTOSTACK_DATA_DIR"]
    listed = _run(["list"], {"AUTOSTACK_DATA_DIR": data}, tmp_path)               # run from an unrelated folder
    assert listed.returncode == 0 and str(Path(data) / "main.db") in listed.stdout and "owner  (active)" in listed.stdout
    before = sql("SELECT * FROM tenants")
    for args in (["reset", "owner", NEW], ["reset", "owner", "--password", NEW], [NEW], ["reset", NEW], ["reset", "owner"]):
        result = _run(args, {"AUTOSTACK_DATA_DIR": data}, tmp_path, stdin=f"owner\n{NEW}\n{NEW}\n")    # piped, not typed
        assert result.returncode == 1 and NEW not in result.stdout + result.stderr, args
    assert sql("SELECT * FROM tenants") == before
    empty = tmp_path / "empty"; empty.mkdir()
    missing = _run(["list"], {"AUTOSTACK_DATA_DIR": str(empty)}, tmp_path)
    assert missing.returncode == 1 and list(empty.iterdir()) == []                # no new database is created
    live = _run(["list"], {"RENDER": "true"}, tmp_path)
    assert live.returncode == 1 and "AUTOSTACK_DATA_DIR is not set" in live.stdout


def test_no_web_route_exposes_the_command(app):
    assert all("manage" not in str(r) or "admin" not in str(r) for r in app.url_map.iter_rules())
    for path in (ROOT / "app").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "import manage_admin" not in text and "from manage_admin" not in text, path
    assert app.test_client().get("/manage_admin.py").status_code == 404
