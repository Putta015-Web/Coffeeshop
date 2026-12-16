"""
database/db.py
SQLite database connection management, query helpers, and schema/seed utilities
for the Coffee Shop Flask application.
"""

import argparse
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generator, Optional, Union

import click
from flask import Flask, current_app, g, has_app_context
from werkzeug.security import generate_password_hash

# Resolve paths relative to this file so scripts work from any working directory
DB_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = DB_DIR / "coffee_shop.db"
SCHEMA_PATH = DB_DIR / "schema.sql"
SEED_PATH = DB_DIR / "seed.sql"


def _resolve_db_path(db_path: Optional[Union[str, Path]] = None) -> Path:
    """Determine the target SQLite file path from explicit args, Flask config, or default."""
    if db_path is not None:
        return Path(db_path)

    if has_app_context() and current_app.config.get("DATABASE_PATH"):
        return Path(current_app.config["DATABASE_PATH"])

    return DEFAULT_DB_PATH


def create_connection(db_path: Optional[Union[str, Path]] = None) -> sqlite3.Connection:
    """
    Create and configure a raw SQLite connection.

    Configures:
    - Row factory to return dictionary-like sqlite3.Row objects
    - Foreign key enforcement (disabled by default in SQLite)
    - Write-Ahead Logging (WAL) to prevent locking during concurrent AJAX calls
    - Busy timeout of 5 seconds before raising OperationalError
    """
    resolved_path = _resolve_db_path(db_path)
    resolved_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(
        str(resolved_path),
        detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
    )
    conn.row_factory = sqlite3.Row

    # SQLite connection-level pragmas
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")

    return conn


# ---------------------------------------------------------------------------
# Flask Request-Scoped Connection Lifecycle
# ---------------------------------------------------------------------------


def get_db() -> sqlite3.Connection:
    """
    Return a request-scoped database connection stored in Flask's `g` object.
    Reuses the same connection across multiple queries within a single HTTP request.
    """
    if "db" not in g:
        g.db = create_connection()
    return g.db


def close_db(exception: Optional[BaseException] = None) -> None:
    """Automatically close the request-scoped connection when the request ends."""
    db: Optional[sqlite3.Connection] = g.pop("db", None)
    if db is not None:
        db.close()


# ---------------------------------------------------------------------------
# Standalone Context Manager & Query Helpers
# ---------------------------------------------------------------------------


@contextmanager
def db_session(
    db_path: Optional[Union[str, Path]] = None,
) -> Generator[sqlite3.Connection, None, None]:
    """
    Context manager for scripts, tests, or background tasks outside a Flask request.
    Commits automatically on success and rolls back if any exception occurs.
    """
    conn = create_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def query_db(
    query: str,
    args: tuple[Any, ...] = (),
    one: bool = False,
) -> Union[dict[str, Any], list[dict[str, Any]], None]:
    """
    Execute a SELECT query and return results as standard Python dicts
    (directly serializable via flask.jsonify).

    Args:
        query: Parameterized SQL SELECT statement using '?' placeholders.
        args: Tuple of bound parameters.
        one: If True, return a single dict (or None); otherwise return a list of dicts.
    """
    if has_app_context():
        cursor = get_db().execute(query, args)
        rows = cursor.fetchall()
    else:
        with db_session() as conn:
            cursor = conn.execute(query, args)
            rows = cursor.fetchall()

    results = [dict(row) for row in rows]
    if one:
        return results[0] if results else None
    return results


def execute_db(
    query: str,
    args: tuple[Any, ...] = (),
    commit: bool = True,
) -> int:
    """
    Execute an INSERT, UPDATE, or DELETE statement safely.

    Returns:
        The `lastrowid` for INSERT statements (or 0 if not applicable).
    """
    if has_app_context():
        conn = get_db()
        cursor = conn.execute(query, args)
        if commit:
            conn.commit()
        return cursor.lastrowid or 0

    with db_session() as conn:
        cursor = conn.execute(query, args)
        return cursor.lastrowid or 0


# ---------------------------------------------------------------------------
# Schema Initialization, Seeding & Maintenance
# ---------------------------------------------------------------------------


def table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    """Check whether a given table exists in the SQLite database."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?;",
        (table_name,),
    ).fetchone()
    return row is not None


def init_db(db_path: Optional[Union[str, Path]] = None) -> None:
    """Create all database tables and constraints from `database/schema.sql`."""
    if not SCHEMA_PATH.exists():
        raise FileNotFoundError(f"Schema file not found at: {SCHEMA_PATH}")

    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    with db_session(db_path) as conn:
        conn.executescript(schema_sql)


def seed_default_admin(
    conn: sqlite3.Connection,
    username: str = "admin",
    email: str = "admin@coffeeshop.local",
    password: str = "admin123",
) -> None:
    """
    Ensure a default staff/admin account exists with a properly salted Werkzeug hash.
    Skips insertion if the username or email is already registered.
    """
    if not table_exists(conn, "users"):
        return

    existing = conn.execute(
        "SELECT id FROM users WHERE username = ? OR email = ?;",
        (username, email),
    ).fetchone()

    if existing is None:
        password_hash = generate_password_hash(password)
        conn.execute(
            """
            INSERT INTO users (username, email, password_hash, role, loyalty_points)
            VALUES (?, ?, ?, 'admin', 0);
            """,
            (username, email, password_hash),
        )


def seed_db(
    db_path: Optional[Union[str, Path]] = None,
    force: bool = False,
) -> None:
    """
    Populate initial categories, sample menu items, and the default admin user.
    Idempotent by default: skips `seed.sql` if categories already exist unless `force=True`.
    """
    resolved_path = _resolve_db_path(db_path)

    with db_session(resolved_path) as conn:
        if not table_exists(conn, "categories"):
            init_db(resolved_path)

    with db_session(resolved_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS count FROM categories;").fetchone()
        already_seeded = (row["count"] > 0) if row else False

        if (not already_seeded or force) and SEED_PATH.exists():
            seed_sql = SEED_PATH.read_text(encoding="utf-8")
            conn.executescript(seed_sql)

        seed_default_admin(conn)


def reset_db(
    db_path: Optional[Union[str, Path]] = None,
    seed: bool = True,
) -> None:
    """Delete the local SQLite database files and rebuild from scratch."""
    resolved_path = _resolve_db_path(db_path)

    # Remove main database file along with SQLite WAL/SHM journal files if present
    for suffix in ("", "-wal", "-shm"):
        target = Path(f"{resolved_path}{suffix}")
        if target.exists():
            target.unlink()

    init_db(resolved_path)
    if seed:
        seed_db(resolved_path, force=True)


def get_db_stats(db_path: Optional[Union[str, Path]] = None) -> dict[str, int]:
    """Return row counts for core tables to verify database state."""
    tables = ["users", "categories", "menu_items", "orders", "order_items"]
    stats: dict[str, int] = {}

    with db_session(db_path) as conn:
        for table in tables:
            if table_exists(conn, table):
                row = conn.execute(f"SELECT COUNT(*) AS count FROM {table};").fetchone()
                stats[table] = int(row["count"]) if row else 0
            else:
                stats[table] = -1  # Indicates table has not been created yet

    return stats


# ---------------------------------------------------------------------------
# Flask App Registration & CLI Commands
# ---------------------------------------------------------------------------


def init_app(app: Flask) -> None:
    """
    Register database teardown handlers and Flask CLI commands on the app instance.
    Usage in app.py:
        from database import db
        db.init_app(app)
    """
    app.teardown_appcontext(close_db)

    @app.cli.command("init-db")
    def init_db_command() -> None:
        """Create database tables from schema.sql."""
        init_db()
        click.echo("Initialized the SQLite database.")

    @app.cli.command("seed-db")
    @click.option("--force", is_flag=True, help="Re-run seed.sql even if data exists.")
    def seed_db_command(force: bool) -> None:
        """Seed initial menu categories, items, and default admin account."""
        seed_db(force=force)
        click.echo("Seeded the SQLite database.")

    @app.cli.command("reset-db")
    def reset_db_command() -> None:
        """Drop and recreate the SQLite database with fresh seed data."""
        reset_db(seed=True)
        click.echo("Reset and re-seeded the SQLite database.")


# ---------------------------------------------------------------------------
# Direct Terminal Execution (`python database/db.py`)
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Manage the Coffee Shop SQLite database."
    )
    parser.add_argument(
        "--init", action="store_true", help="Create tables from schema.sql"
    )
    parser.add_argument(
        "--seed", action="store_true", help="Populate initial data from seed.sql"
    )
    parser.add_argument(
        "--reset", action="store_true", help="Delete existing DB, re-init, and re-seed"
    )
    parser.add_argument(
        "--stats", action="store_true", help="Print current table row counts"
    )
    args = parser.parse_args()

    if args.reset:
        reset_db(seed=True)
        print(f"[OK] Database reset and seeded at: {DEFAULT_DB_PATH}")
    else:
        if args.init:
            init_db()
            print(f"[OK] Schema initialized at: {DEFAULT_DB_PATH}")
        if args.seed:
            seed_db()
            print(f"[OK] Sample data and default admin seeded at: {DEFAULT_DB_PATH}")

    # If no flags were passed or --stats was requested, initialize safely and display counts
    if args.stats or not any([args.init, args.seed, args.reset]):
        if not DEFAULT_DB_PATH.exists():
            init_db()
            seed_db()
            print(f"[OK] Created and seeded new database at: {DEFAULT_DB_PATH}")

        print("\nCurrent Table Row Counts:")
        for table_name, count in get_db_stats().items():
            status = f"{count} rows" if count >= 0 else "not created"
            print(f"  - {table_name:<12}: {status}")