"""Read-only access to one tenant's database.

The calculations open the tenant database with SQLite's read-only mode, so they physically cannot write.
The tenant id always comes from the signed-in user (current_user.tenant_id), never from a request.
"""
import sqlite3

from ... import tenant_db


def ensure_current(tenant_id):
    """Run the normal migration path once (it is a no-op for current databases) so tables exist."""
    tenant_db.get_conn(tenant_id).close()


def get_readonly_conn(tenant_id):
    path = tenant_db._db_path(tenant_id)
    if path.startswith(":memory:"):
        raise RuntimeError("Tenant database is not available")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn
