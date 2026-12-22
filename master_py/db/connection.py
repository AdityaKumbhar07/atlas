"""SQLite connection management with enforced runtime pragmas."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from master_py.db.schema import init_schema

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "atlas.db"

RUNTIME_PRAGMAS: tuple[str, ...] = (
    "PRAGMA journal_mode = WAL;",
    "PRAGMA foreign_keys = ON;",
    "PRAGMA synchronous = NORMAL;",
    "PRAGMA temp_store = MEMORY;",
)


def apply_pragmas(conn: sqlite3.Connection) -> None:
    """Enforce the required SQLite runtime pragmas on a connection."""
    for pragma in RUNTIME_PRAGMAS:
        conn.execute(pragma)


def get_connection(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open a SQLite connection to ``db_path`` and apply runtime pragmas.

    Defaults to ``<repo>/data/atlas.db``. Parent directories are created
    automatically for file-backed database paths.
    """
    target: str | Path = DEFAULT_DB_PATH if db_path is None else db_path
    if target != ":memory:":
        path = Path(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        target_str = str(path)
    else:
        target_str = ":memory:"

    conn = sqlite3.connect(target_str, timeout=30.0)
    conn.row_factory = sqlite3.Row
    apply_pragmas(conn)
    conn.execute("PRAGMA busy_timeout = 30000;")
    return conn


def init_db(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open a configured connection and ensure the Atlas schema is initialized."""
    conn = get_connection(db_path)
    init_schema(conn)
    apply_pragmas(conn)
    return conn
