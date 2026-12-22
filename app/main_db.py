"""Central database — users and tenants."""
import logging, os, re, sqlite3
from werkzeug.security import generate_password_hash

# Use file-based database for persistence
db_path = os.path.join(os.environ.get("AUTOSTACK_DATA_DIR", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")), "main.db")
os.makedirs(os.path.dirname(db_path), exist_ok=True)
MAIN_DB = db_path

# Ensure database file exists
sqlite3.connect(MAIN_DB).close()


logger = logging.getLogger(__name__)


def get_conn():
    conn = sqlite3.connect(MAIN_DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_main_db():
    try:
        conn = get_conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tenants (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                business_name TEXT NOT NULL,
                username     TEXT UNIQUE NOT NULL,
                email        TEXT DEFAULT '',
                password_hash TEXT NOT NULL,
                is_admin     INTEGER DEFAULT 0,
                is_active    INTEGER DEFAULT 1,
                created_at   TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS password_events (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id  INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                method     TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_password_events_tenant ON password_events(tenant_id);
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id  INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                used_at    INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_tenant ON password_reset_tokens(tenant_id);
            CREATE TABLE IF NOT EXISTS local_file_pairing_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER NOT NULL,
                connection_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                created_at TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (tenant_id) REFERENCES tenants(id) ON DELETE CASCADE
            );
        """)
        # An administrator is never created here: only manage_admin.py, run on the server, can do that.
        if not conn.execute("SELECT 1 FROM tenants WHERE is_admin=1 AND is_active=1").fetchone():
            logger.warning("No active administrator account. Shops keep working. To create or recover one, run "
                           "manage_admin.py on the server.")
        if shops_without_account(conn):
            logger.warning("Shop databases exist that belong to no account. New accounts never open them. If the main "
                           "database was lost or replaced, restore the right one from a backup.")
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error("Main database not ready. %s", database_problem(e))


class AccountStorageError(Exception):
    """A new account could not be given a shop database that is certainly unused. Nothing was created."""


def database_problem(exc):
    """A safe description of why a database could not be used: no paths, SQL or data."""
    text = str(exc).lower()
    if "locked" in text or "busy" in text:
        return "The database is busy. Try again in a minute."
    if "malformed" in text or "not a database" in text or "corrupt" in text:
        return "The database is damaged. Restore it from a backup."
    if "no such table" in text:
        return "The database is missing or incomplete. Restore it from a backup, or start AutoStack once on a new installation."
    return "The database cannot be opened. Check that its folder is available and not read-only."


def _data_dir():
    return os.environ.get("AUTOSTACK_DATA_DIR", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data"))


def _used_numbers(folder, pattern):
    try:
        return {int(m.group(1)) for m in (re.match(pattern, name) for name in os.listdir(folder)) if m}
    except FileNotFoundError:
        return set()


def shops_without_account(conn):
    """Numbers of shop databases holding data that no account in this main database owns."""
    folder = os.path.join(_data_dir(), "tenants")
    known = {row[0] for row in conn.execute("SELECT id FROM tenants")}
    return {n for n in _used_numbers(folder, r"(\d+)\.db$") - known if os.path.getsize(os.path.join(folder, f"{n}.db"))}


def insert_account(conn, business_name, username, email, password_hash, is_admin=0):
    """The only way an account is created. Returns (account number, claimed shop file).

    The caller holds BEGIN IMMEDIATE on the main database, so other workers wait. The number is above every number this
    database has ever used and every shop database, shop backup and invoice folder on disk. The shop file is then
    created exclusively: if it already exists, even because of a different main database, the number is not used.
    Anything that cannot be checked refuses the account. If the caller does not commit: release_shop_file(file).
    """
    if not conn.in_transaction:
        raise AccountStorageError("account numbers need the write lock")
    try:
        data, shops = _data_dir(), os.path.join(_data_dir(), "tenants")
        if not os.path.isdir(shops):
            if conn.execute("SELECT 1 FROM tenants LIMIT 1").fetchone():
                raise AccountStorageError("accounts exist but the shop database folder is missing")
            os.makedirs(shops, exist_ok=True)
        invoices = os.environ.get("AUTOSTACK_INVOICE_DIR") or os.path.join(data, "invoices")
        used = (_used_numbers(shops, r"(\d+)\.db") | _used_numbers(os.path.join(shops, ".backups"), r"(\d+)__")
                | _used_numbers(invoices, r"(\d+)$"))
        sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='tenants'").fetchone()
        highest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM tenants").fetchone()[0]
        number = max(used | {highest, sequence[0] if sequence else 0})
        for _ in range(50):
            number += 1
            shop_file = os.path.join(shops, f"{number}.db")
            try:
                os.close(os.open(shop_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                break
            except FileExistsError:
                continue
        else:
            raise AccountStorageError("no unused shop number could be claimed")
    except OSError as exc:
        raise AccountStorageError(f"shop storage could not be checked ({type(exc).__name__})") from exc
    try:
        conn.execute("""INSERT INTO tenants (id, business_name, username, email, password_hash, is_admin)
                        VALUES (?,?,?,?,?,?)""", (number, business_name, username, email, password_hash, is_admin))
    except Exception:
        release_shop_file(shop_file)
        raise
    return number, shop_file


def release_shop_file(shop_file):
    """Give back a file claimed for an account that was not saved. A file holding any data is never removed."""
    try:
        if shop_file and os.path.getsize(shop_file) == 0:
            os.remove(shop_file)
    except OSError:
        pass                          # it stays empty, and its number is simply never used


def get_user_by_id(uid):
    conn = get_conn()
    row = conn.execute("SELECT * FROM tenants WHERE id=?", (uid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_user_by_username(username):
    conn = get_conn()
    row = conn.execute("SELECT * FROM tenants WHERE username=?", (username,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_all_tenants():
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM tenants WHERE is_admin=0 ORDER BY business_name"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


ACCOUNT_NOT_CREATED = ("The account could not be created safely, so nothing was saved. "
                       "Please try again in a few minutes, or contact support.")


def create_tenant(business_name, username, email, password):
    """Returns (account number, None), or (None, a message that is safe to show)."""
    password_hash = generate_password_hash(password)
    conn = shop_file = None
    try:
        if not os.path.isfile(MAIN_DB):
            raise AccountStorageError("the main database is missing")
        conn = get_conn()
        conn.execute("BEGIN IMMEDIATE")
        tid, shop_file = insert_account(conn, business_name, username, email, password_hash)
        conn.commit()
        return tid, None
    except sqlite3.IntegrityError:
        problem = "Username already exists."
    except (AccountStorageError, sqlite3.Error) as exc:
        logger.error("Account not created: %s", exc if isinstance(exc, AccountStorageError) else database_problem(exc))
        problem = ACCOUNT_NOT_CREATED
    finally:
        if conn is not None:
            conn.close()              # closing without a commit undoes the insert
    release_shop_file(shop_file)
    return None, problem


def update_tenant(tid, **kwargs):
    """Update a shop account. Administrator accounts are refused here, whatever the caller checked: they change their
    own password in Account & Security, or manage_admin.py recovers them. Returns whether a row was updated."""
    password_changed = "password" in kwargs
    if password_changed:
        kwargs["password_hash"] = generate_password_hash(kwargs.pop("password"))
    sets = ", ".join(f"{k}=?" for k in kwargs)
    vals = list(kwargs.values()) + [tid]
    conn = get_conn()
    try:
        updated = conn.execute(f"UPDATE tenants SET {sets} WHERE id=? AND is_admin=0", vals).rowcount == 1
        if updated and password_changed:
            # Recorded so that sessions and reset links from before the change stop working (no password is stored).
            conn.execute("INSERT INTO password_events (tenant_id, method) VALUES (?, 'set by administrator')", (tid,))
            conn.execute("""UPDATE password_reset_tokens SET used_at=strftime('%s','now')
                            WHERE tenant_id=? AND used_at IS NULL""", (tid,))
        conn.commit()
        return updated
    finally:
        conn.close()


def delete_tenant(tid, remove_files=None):
    """Delete a shop account; administrator accounts are refused. remove_files runs only once the account is known to be
    deletable, and the account stays if it fails. Returns whether the account was deleted."""
    conn = get_conn()
    try:
        if conn.execute("DELETE FROM tenants WHERE id=? AND is_admin=0", (tid,)).rowcount != 1:
            return False
        if remove_files:
            remove_files()
        conn.commit()
        return True
    finally:
        conn.close()                  # closing without a commit undoes the delete
