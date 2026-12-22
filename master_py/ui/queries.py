"""Indexed SQLite read queries and safe DB backup helper for the Qt 6 UI."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from master_py.db.connection import DEFAULT_DB_PATH, get_connection, init_db


def human_bytes(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "-"
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


def fetch_node_folder_tree(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """Return mapping ``node_id -> [{root_id, root_path, parent_dirs: [...]}]``."""
    nodes = conn.execute(
        "SELECT node_id, display_name, node_class, connector_type, last_sync_utc "
        "FROM nodes ORDER BY display_name, node_id"
    ).fetchall()
    result: dict[str, list[dict[str, Any]]] = {}
    for n in nodes:
        nid = n["node_id"]
        roots = conn.execute(
            "SELECT root_id, root_path, volume_id, is_enabled "
            "FROM scan_roots WHERE node_id = ? ORDER BY root_path",
            (nid,),
        ).fetchall()
        root_list: list[dict[str, Any]] = []
        for r in roots:
            dirs = [
                row[0]
                for row in conn.execute(
                    """
                    SELECT DISTINCT parent_dir FROM instances
                    WHERE node_id = ? AND root_id = ? AND state = 'PRESENT'
                    ORDER BY parent_dir
                    """,
                    (nid, r["root_id"]),
                ).fetchall()
            ]
            root_list.append(
                {
                    "root_id": r["root_id"],
                    "root_path": r["root_path"],
                    "volume_id": r["volume_id"],
                    "is_enabled": r["is_enabled"],
                    "parent_dirs": dirs,
                }
            )
        result[nid] = root_list
    return result


def fetch_explorer_rows(
    conn: sqlite3.Connection,
    *,
    node_id: str | None = None,
    root_id: str | None = None,
    parent_dir: str | None = None,
    include_subfolders: bool = True,
    filter_mode: str = "ALL",
    search_text: str = "",
    limit: int = 5_000,
) -> list[dict[str, Any]]:
    """Fetch explorer rows with pre-computed ``also_on`` cross-node presence pills."""
    clauses = ["1 = 1"]
    params: list[Any] = []

    if filter_mode == "ZERO_COPIES":
        clauses.append("b.status = 'ZERO_COPIES'")
    else:
        clauses.append("i.state = 'PRESENT'")

    if node_id:
        clauses.append("i.node_id = ?")
        params.append(node_id)
    if root_id:
        clauses.append("i.root_id = ?")
        params.append(root_id)
    if parent_dir is not None:
        if include_subfolders and parent_dir:
            clauses.append("(i.parent_dir = ? OR i.parent_dir LIKE ?)")
            params.extend((parent_dir, f"{parent_dir}/%"))
        else:
            clauses.append("i.parent_dir = ?")
            params.append(parent_dir)

    if search_text.strip():
        clauses.append("(i.filename LIKE ? OR i.parent_dir LIKE ?)")
        pat = f"%{search_text.strip()}%"
        params.extend((pat, pat))

    if filter_mode == "DUPLICATES":
        clauses.append("b.kind = 'BINARY'")
        clauses.append(
            "b.blob_id IN ("
            "SELECT blob_id FROM instances "
            "WHERE state = 'PRESENT' AND is_trashed = 0 "
            "GROUP BY blob_id HAVING COUNT(*) > 1)"
        )
    elif filter_mode == "UNIQUE":
        clauses.append("b.kind != 'EMPTY'")
        clauses.append(
            "b.blob_id IN ("
            "SELECT blob_id FROM instances "
            "WHERE state = 'PRESENT' AND is_trashed = 0 "
            "GROUP BY blob_id HAVING COUNT(*) = 1)"
        )
    elif filter_mode == "PHOTOS_ONLY":
        clauses.append("n.node_class = 'SNAPSHOT_ONLY'")
        clauses.append(
            "NOT EXISTS ("
            "SELECT 1 FROM instances i2 JOIN nodes n2 ON n2.node_id = i2.node_id "
            "WHERE i2.blob_id = b.blob_id AND i2.state = 'PRESENT' AND i2.is_trashed = 0 "
            "AND n2.node_class = 'CONTROLLABLE'"
            ")"
        )
    elif filter_mode == "EMPTY":
        clauses.append("b.kind = 'EMPTY'")
    elif filter_mode == "TIER_1":
        clauses.append("b.tier = 1")
    elif filter_mode == "TIER_2":
        clauses.append("b.tier = 2")
    elif filter_mode == "TIER_3":
        clauses.append("b.tier = 3")

    where_sql = " AND ".join(clauses)
    sql = f"""
        SELECT
            i.instance_id, i.blob_id, i.node_id, i.root_id, i.remote_id,
            i.parent_dir, i.filename, i.ext, i.mtime_utc, i.captured_utc,
            i.is_trashed, i.state, i.meta_json,
            b.kind, b.byte_size, b.sha256, b.md5, b.crc32, b.tier, b.status AS blob_status,
            b.thumb_path, b.native_ref, b.mime_type,
            n.display_name AS node_name, n.connector_type, n.node_class,
            sr.root_path
        FROM instances i
        JOIN blobs b ON b.blob_id = i.blob_id
        JOIN nodes n ON n.node_id = i.node_id
        JOIN scan_roots sr ON sr.root_id = i.root_id
        WHERE {where_sql}
        ORDER BY i.parent_dir, i.filename
        LIMIT ?
    """
    params.append(limit)
    rows = [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]

    if not rows:
        return rows

    # Fast path: only fetch peer rows for the displayed rows' blob_ids that actually have >1 PRESENT copy.
    row_blob_ids = {int(r["blob_id"]) for r in rows if r.get("kind") != "EMPTY"}
    if not row_blob_ids:
        for row in rows:
            row["also_on"] = []
        return rows

    dup_peers: dict[int, list[dict[str, Any]]] = {}
    id_list = list(row_blob_ids)
    # Single chunked lookup with GROUP BY COUNT(*)>1 keeps even 371-row or folder views < 20ms
    for start in range(0, len(id_list), 900):
        chunk = id_list[start : start + 900]
        ph = ",".join("?" for _ in chunk)
        dup_ids = [
            int(x[0])
            for x in conn.execute(
                f"SELECT blob_id FROM instances WHERE state = 'PRESENT' AND blob_id IN ({ph}) "
                f"GROUP BY blob_id HAVING COUNT(*) > 1",
                tuple(chunk),
            ).fetchall()
        ]
        if not dup_ids:
            continue
        dph = ",".join("?" for _ in dup_ids)
        peer_rows = conn.execute(
            f"""
            SELECT i.instance_id, i.blob_id, i.node_id, i.root_id, i.parent_dir,
                   i.filename, i.is_trashed, i.state, n.display_name AS node_name,
                   n.connector_type, sr.root_path
            FROM instances i
            JOIN nodes n ON n.node_id = i.node_id
            JOIN scan_roots sr ON sr.root_id = i.root_id
            WHERE i.state = 'PRESENT' AND i.blob_id IN ({dph})
            ORDER BY n.display_name, i.parent_dir, i.filename
            """,
            tuple(dup_ids),
        ).fetchall()
        for pr in peer_rows:
            dup_peers.setdefault(int(pr["blob_id"]), []).append(dict(pr))

    for row in rows:
        peers = dup_peers.get(int(row["blob_id"]))
        if not peers:
            row["also_on"] = []
            continue
        seen_nodes: set[str] = set()
        also_on: list[dict[str, Any]] = []
        for cp in peers:
            if cp["instance_id"] == row["instance_id"]:
                continue
            if cp["node_id"] in seen_nodes:
                continue
            seen_nodes.add(cp["node_id"])
            also_on.append(cp)
        row["also_on"] = also_on

    return rows


def fetch_copies_for_blob(conn: sqlite3.Connection, blob_id: int) -> list[dict[str, Any]]:
    """Return all PRESENT copies of a single blob (loaded lazily for Inspector)."""
    rows = conn.execute(
        """
        SELECT i.instance_id, i.blob_id, i.node_id, i.root_id, i.parent_dir,
               i.filename, i.is_trashed, i.state, n.display_name AS node_name,
               n.connector_type, sr.root_path
        FROM instances i
        JOIN nodes n ON n.node_id = i.node_id
        JOIN scan_roots sr ON sr.root_id = i.root_id
        WHERE i.blob_id = ? AND i.state = 'PRESENT'
        ORDER BY n.display_name, i.parent_dir, i.filename
        """,
        (blob_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def fetch_history_events(
    conn: sqlite3.Connection,
    *,
    event_type: str | None = None,
    blob_id: int | None = None,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if event_type and event_type != "ALL":
        clauses.append("h.event_type = ?")
        params.append(event_type)
    if blob_id is not None:
        clauses.append("h.blob_id = ?")
        params.append(blob_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT h.event_id, h.event_utc, h.run_id, h.blob_id, h.instance_id,
               h.node_id, h.event_type, h.path, h.target_path,
               n.display_name AS node_name
        FROM history_events h
        LEFT JOIN nodes n ON n.node_id = h.node_id
        {where}
        ORDER BY h.event_utc DESC, h.event_id DESC
        LIMIT ?
    """
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def fetch_pending_similarity_pairs(
    conn: sqlite3.Connection, *, verdict: str = "PENDING"
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT p.pair_id, p.blob_id_a, p.blob_id_b, p.match_level,
               p.match_method, p.score, p.verdict,
               ba.byte_size AS size_a, ba.thumb_path AS thumb_a, ba.sha256 AS sha_a,
               bb.byte_size AS size_b, bb.thumb_path AS thumb_b, bb.sha256 AS sha_b
        FROM similarity_pairs p
        JOIN blobs ba ON ba.blob_id = p.blob_id_a
        JOIN blobs bb ON bb.blob_id = p.blob_id_b
        WHERE p.verdict = ?
        ORDER BY p.score DESC, p.pair_id
        """,
        (verdict,),
    ).fetchall()

    results: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        for suffix, bid in (("a", r["blob_id_a"]), ("b", r["blob_id_b"])):
            insts = conn.execute(
                """
                SELECT i.parent_dir, i.filename, i.ext, n.display_name, sr.root_path,
                       n.connector_type
                FROM instances i
                JOIN nodes n ON n.node_id = i.node_id
                JOIN scan_roots sr ON sr.root_id = i.root_id
                WHERE i.blob_id = ? AND i.state = 'PRESENT'
                ORDER BY (n.connector_type = 'LOCAL_FS') DESC, i.instance_id
                """,
                (bid,),
            ).fetchall()
            item[f"instances_{suffix}"] = [dict(x) for x in insts]
        results.append(item)
    return results


def backup_database(
    src_db_path: Path | str | None,
    dst_backup_path: Path | str,
) -> Path:
    """Safely back up ``atlas.db`` using SQLite's online ``backup()`` API."""
    src_path = Path(DEFAULT_DB_PATH if src_db_path is None else src_db_path)
    dst_path = Path(dst_backup_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src_conn = get_connection(src_path)
    dst_conn = sqlite3.connect(str(dst_path))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dst_path


def purge_node_catalog(conn: sqlite3.Connection, node_id: str) -> dict[str, int]:
    """Remove a node and its catalog rows from ``atlas.db`` in FK-safe order.

    Purely SQLite metadata cleanup — never touches any files on disk.
    Runs inside one transaction using set-based orphan pruning for speed.
    """
    counts = {
        "scan_runs": int(
            conn.execute("SELECT COUNT(*) FROM scan_runs WHERE node_id = ?", (node_id,)).fetchone()[0]
        ),
        "instances": int(
            conn.execute("SELECT COUNT(*) FROM instances WHERE node_id = ?", (node_id,)).fetchone()[0]
        ),
        "history_events": int(
            conn.execute("SELECT COUNT(*) FROM history_events WHERE node_id = ?", (node_id,)).fetchone()[0]
        ),
    }
    # Temporarily disable per-row FK child scans (unindexed history_events.instance_id
    # turns 53k x 18k into ~1B row scans -> 147s). Explicit FK-safe delete order below
    # preserves full referential integrity, and PRAGMA foreign_keys = ON is restored in finally.
    fk_was_on = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0]) == 1
    if fk_was_on:
        conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM action_items WHERE dst_node_id = ?", (node_id,))
            conn.execute(
                "DELETE FROM action_items WHERE src_instance_id IN (SELECT instance_id FROM instances WHERE node_id = ?)",
                (node_id,),
            )
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS _atlas_cand_blobs (blob_id INTEGER PRIMARY KEY)")
            conn.execute("DELETE FROM _atlas_cand_blobs")
            conn.execute(
                "INSERT OR IGNORE INTO _atlas_cand_blobs (blob_id) "
                "SELECT DISTINCT blob_id FROM instances WHERE node_id = ? "
                "UNION SELECT DISTINCT blob_id FROM history_events WHERE node_id = ?",
                (node_id, node_id),
            )
            conn.execute(
                """
                DELETE FROM history_events
                WHERE node_id = ?
                   OR instance_id IN (SELECT instance_id FROM instances WHERE node_id = ?)
                   OR run_id IN (SELECT run_id FROM scan_runs WHERE node_id = ?)
                """,
                (node_id, node_id, node_id),
            )
            conn.execute("DELETE FROM instances WHERE node_id = ?", (node_id,))
            conn.execute("DELETE FROM scan_runs WHERE node_id = ?", (node_id,))
            conn.execute("DELETE FROM scan_roots WHERE node_id = ?", (node_id,))
            conn.execute("DELETE FROM nodes WHERE node_id = ?", (node_id,))
            conn.execute(
                """
                DELETE FROM blobs
                WHERE blob_id IN (SELECT blob_id FROM _atlas_cand_blobs)
                  AND blob_id NOT IN (
                      SELECT blob_id FROM instances
                      UNION SELECT blob_id FROM history_events
                      UNION SELECT blob_id_a FROM similarity_pairs
                      UNION SELECT blob_id_b FROM similarity_pairs
                      UNION SELECT blob_id FROM action_items
                  )
                """
            )
            conn.execute("DROP TABLE IF EXISTS _atlas_cand_blobs")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if fk_was_on:
            conn.execute("PRAGMA foreign_keys = ON;")
    return counts


def purge_root_catalog(conn: sqlite3.Connection, root_id: str) -> int:
    """Remove a scan root and its catalog rows from ``atlas.db`` in FK-safe order."""
    inst_count = int(
        conn.execute("SELECT COUNT(*) FROM instances WHERE root_id = ?", (root_id,)).fetchone()[0]
    )
    fk_was_on = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0]) == 1
    if fk_was_on:
        conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM action_items WHERE dst_root_id = ?", (root_id,))
            conn.execute(
                "DELETE FROM action_items WHERE src_instance_id IN (SELECT instance_id FROM instances WHERE root_id = ?)",
                (root_id,),
            )
            conn.execute(
                "DELETE FROM history_events WHERE instance_id IN (SELECT instance_id FROM instances WHERE root_id = ?)",
                (root_id,),
            )
            conn.execute("DELETE FROM instances WHERE root_id = ?", (root_id,))
            conn.execute("DELETE FROM scan_roots WHERE root_id = ?", (root_id,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if fk_was_on:
            conn.execute("PRAGMA foreign_keys = ON;")
    return inst_count


def open_readonly_or_init(db_path: Path | str | None = None) -> sqlite3.Connection:
    return init_db(db_path)
