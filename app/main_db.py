"""Central database — users and tenants."""
import sqlite3, os
from werkzeug.security import generate_password_hash

# Use file-based database for persistence
db_path = os.path.join(os.environ.get("AUTOSTACK_DATA_DIR", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")), "main.db")
os.makedirs(os.path.dirname(db_path), exist_ok=True)
MAIN_DB = db_path

# Ensure database file exists
sqlite3.connect(MAIN_DB).close()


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
        # Create default admin if none exists
        exists = conn.execute("SELECT id FROM tenants WHERE is_admin=1").fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO tenants (business_name, username, email, password_hash, is_admin) VALUES (?,?,?,?,1)",
                ("Admin", "admin", "admin@inventorytracker.com",
                 generate_password_hash("admin123"))
            )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Database initialization error: {e}")
        pass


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
    conn = get_conn()
    password_changed = "password" in kwargs
    if password_changed:
        kwargs["password_hash"] = generate_password_hash(kwargs.pop("password"))
    sets = ", ".join(f"{k}=?" for k in kwargs)
    vals = list(kwargs.values()) + [tid]
    conn.execute(f"UPDATE tenants SET {sets} WHERE id=?", vals)
    if password_changed:
        # Recorded so that sessions and reset links from before the change stop working (no password is stored).
        conn.execute("INSERT INTO password_events (tenant_id, method) VALUES (?, 'set by administrator')", (tid,))
        conn.execute("UPDATE password_reset_tokens SET used_at=strftime('%s','now') WHERE tenant_id=? AND used_at IS NULL",
                     (tid,))
    conn.commit()
    conn.close()


def delete_tenant(tid):
    conn = get_conn()
    conn.execute("DELETE FROM tenants WHERE id=?", (tid,))
    conn.commit()
    conn.close()
