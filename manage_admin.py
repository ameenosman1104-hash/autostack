#!/usr/bin/env python3
"""Create or recover the AutoStack administrator. Runs only on the server; the web app never imports it.

    python manage_admin.py list               administrators and whether they are active
    python manage_admin.py create             first administrator, only while none exists
    python manage_admin.py reset USERNAME     new password for that administrator

The password is typed at a hidden prompt. It is never accepted as an argument, printed, logged or stored in plain text.
See docs/ADMIN_ACCOUNT_RECOVERY.md.
"""
import argparse
import getpass
import os
import sqlite3
import sys
import warnings
from pathlib import Path


class Refused(Exception):
    """Nothing was changed; the message says why."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse would repeat unknown arguments, which could be a password typed out of habit.
        raise Refused("Usage: manage_admin.py list | create | reset USERNAME. Never type a password on the command line.")


def _database():
    """The app's own database. Checked before importing the app, which would create an empty file."""
    folder = os.environ.get("AUTOSTACK_DATA_DIR", "").strip()
    if not folder:
        if os.environ.get("RENDER"):
            raise Refused("AUTOSTACK_DATA_DIR is not set in this shell, so the live database cannot be identified.")
        folder = Path(__file__).resolve().parent / "data"
    path = Path(folder) / "main.db"
    if not path.is_file() or path.stat().st_size == 0:
        raise Refused(f"No AutoStack database at {path}. Start AutoStack once, or restore a backup, then try again.")
    return path


def _connect(path):
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        healthy = conn.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
    except sqlite3.Error:
        conn.close()
        raise
    if not healthy:
        conn.close()
        raise Refused("The database is damaged. Restore it from a backup.")
    found = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"tenants", "password_events", "password_reset_tokens"} <= found:
        conn.close()
        raise Refused("That database is not ready. Start AutoStack once, then try again.")
    return conn


def _admins(conn):
    return conn.execute("SELECT * FROM tenants WHERE is_admin=1 ORDER BY id").fetchall()


def _new_password(account):
    from app.account_security import password_problem
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            new = getpass.getpass("New password (hidden): ")
            confirm = getpass.getpass("Repeat the new password (hidden): ")
        except getpass.GetPassWarning:
            raise Refused("This terminal cannot hide typing, so no password was accepted.") from None
    problem = password_problem(new, confirm, account)
    if problem:
        raise Refused(problem)
    return new


def list_admins(conn):
    rows = _admins(conn)
    for row in rows:
        print(f"  {row['username']}  ({'active' if row['is_active'] else 'DISABLED'})")
    if not rows:
        print("  No administrator exists. Use: manage_admin.py create")


def create(conn):
    from app.main_db import AccountStorageError, insert_account, release_shop_file, shops_without_account
    from werkzeug.security import generate_password_hash
    if _admins(conn):
        raise Refused("An administrator already exists. Use: manage_admin.py reset USERNAME")
    if shops_without_account(conn):
        print("WARNING: shop databases exist that belong to no account. The main database may have been lost. If so, stop "
              "and restore it from a backup: a new administrator will NOT be connected to that shop data.")
        if input("Type CREATE to continue anyway: ").strip() != "CREATE":
            raise Refused("Cancelled.")
    username = input("Administrator username: ").strip()
    business = input("Business name: ").strip()
    email = input("Email (optional): ").strip()
    if not username or not business:
        raise Refused("A username and business name are required.")
    taken = "SELECT 1 FROM tenants WHERE LOWER(username)=LOWER(?)"
    if conn.execute(taken, (username,)).fetchone():
        raise Refused("That username belongs to a shop account. Choose another; shop accounts are never promoted.")
    new = _new_password({"username": username, "email": email, "business_name": business})
    new_hash = generate_password_hash(new)
    shop_file = None
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if _admins(conn) or conn.execute(taken, (username,)).fetchone():
                raise Refused("Another account was created at the same time. Check with: manage_admin.py list")
            _, shop_file = insert_account(conn, business, username, email, new_hash, is_admin=1)
    except AccountStorageError as exc:
        raise Refused(f"The account could not be created safely: {exc}.") from None
    except Exception:
        release_shop_file(shop_file)
        raise
    print("Administrator created. Sign in on the website with the new username and password.")


def reset(conn, username):
    from app.account_security import _save_password
    from werkzeug.security import generate_password_hash
    row = conn.execute("SELECT * FROM tenants WHERE username=?", (username,)).fetchone()
    if not row or not row["is_admin"]:
        # The name is not repeated: it could be a password typed out of habit.
        raise Refused("That is not an administrator account. See the administrators with: manage_admin.py list")
    print("This changes the administrator's password and signs out every device using the account.")
    if not row["is_active"]:
        print("The account is DISABLED. This also makes it active again.")
    if input("Type the administrator username again to confirm: ").strip() != row["username"]:
        raise Refused("Cancelled: the usernames do not match.")
    new_hash = generate_password_hash(_new_password(dict(row)))
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        # Only if it is still the administrator, with the password it had when this started.
        if conn.execute("UPDATE tenants SET password_hash=?, is_active=1 WHERE id=? AND is_admin=1 AND password_hash=?",
                        (new_hash, row["id"], row["password_hash"])).rowcount != 1:
            raise Refused("The account changed while you were typing. Try again.")
        _save_password(conn, row["id"], new_hash, "reset on the server")
    print("Password changed. Every existing session is signed out. Sign in on the website with the new password.")


def main(argv=None):
    parser = _Parser(description="Create or recover the AutoStack administrator (server only).", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    commands.add_parser("list")
    commands.add_parser("create")
    commands.add_parser("reset").add_argument("username")
    conn = None
    try:
        args = parser.parse_args(argv)
        if args.command != "list" and not sys.stdin.isatty():
            raise Refused("Run this in an interactive terminal, so the password can be typed hidden.")
        path = _database()
        print(f"Database: {path}")
        conn = _connect(path)
        if args.command == "list":
            list_admins(conn)
        elif args.command == "create":
            create(conn)
        else:
            reset(conn, args.username)
        return 0
    except Refused as exc:
        print(f"Nothing was changed. {exc}")
        return 1
    except (sqlite3.Error, OSError) as exc:
        from app.main_db import database_problem
        print(f"Nothing was changed. {database_problem(exc)}")
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nNothing was changed. Cancelled.")
        return 1
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())
