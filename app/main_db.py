"""Central database — users and tenants."""
import logging, os, sqlite3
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
        _reserve_existing_shop_ids(conn)
        # An administrator is never created here: only manage_admin.py, run on the server, can do that.
        if not conn.execute("SELECT 1 FROM tenants WHERE is_admin=1 AND is_active=1").fetchone():
            logger.warning("No active administrator account. Shops keep working. To create or recover one, run "
                           "manage_admin.py on the server.")
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Database initialization error: {e}")
        pass


def shop_file_ids():
    """Ids of the shop database files present on disk."""
    folder = os.path.join(os.path.dirname(MAIN_DB), "tenants")
    names = os.listdir(folder) if os.path.isdir(folder) else []
    return {int(n[:-3]) for n in names if n.endswith(".db") and n[:-3].isdigit()}


def _reserve_existing_shop_ids(conn):
    """Never give a new account the id of a shop database already on disk (possible only if this database was lost
    or replaced), or whoever registered next would open that shop's data."""
    highest = max(shop_file_ids(), default=0)
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='tenants'").fetchone()
    if highest > (row[0] if row else 0):
        if row:
            conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='tenants'", (highest,))
        else:
            conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('tenants', ?)", (highest,))
        logger.warning("Shop databases exist without a matching account. New accounts will not reuse them. If the "
                       "main database was lost, restore it from a backup.")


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


def create_tenant(business_name, username, email, password):
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO tenants (business_name, username, email, password_hash) VALUES (?,?,?,?)",
            (business_name, username, email, generate_password_hash(password))
        )
        conn.commit()
        tid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.close()
        return tid, None
    except sqlite3.IntegrityError:
        conn.close()
        return None, "Username already exists."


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
