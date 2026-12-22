"""CRUD helpers for Project Atlas SQLite 3 tables."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

_NODE_UPDATABLE = frozenset(
    {"display_name", "node_class", "connector_type", "config_json", "last_sync_utc"}
)
_SCAN_ROOT_UPDATABLE = frozenset(
    {"root_path", "volume_id", "sync_cursor", "is_enabled", "last_scanned_utc"}
)
_SCAN_RUN_UPDATABLE = frozenset(
    {"finished_utc", "status", "files_seen", "bytes_scanned"}
)
_BLOB_UPDATABLE = frozenset(
    {
        "kind",
        "byte_size",
        "sha256",
        "md5",
        "crc32",
        "native_ref",
        "tier",
        "mime_type",
        "text_hash",
        "visual_hash",
        "thumb_path",
        "status",
        "first_seen_utc",
    }
)
_INSTANCE_UPDATABLE = frozenset(
    {
        "remote_id",
        "parent_dir",
        "filename",
        "ext",
        "mtime_utc",
        "captured_utc",
        "is_trashed",
        "state",
        "last_seen_run_id",
        "meta_json",
    }
)
_HISTORY_EVENT_UPDATABLE = frozenset(
    {"event_utc", "run_id", "instance_id", "event_type", "path", "target_path"}
)
_SIMILARITY_PAIR_UPDATABLE = frozenset({"match_level", "score", "verdict"})
_POLICY_UPDATABLE = frozenset(
    {"name", "min_copies", "max_copies", "required_nodes_json", "forbidden_nodes_json"}
)
_TAG_UPDATABLE = frozenset({"name", "target_rel_dir", "policy_id"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return None if row is None else dict(row)


def _fetch_one(
    conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]
) -> dict[str, Any] | None:
    return _row_to_dict(conn.execute(sql, params).fetchone())


def _fetch_all(
    conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()
) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _update_row(
    conn: sqlite3.Connection,
    table: str,
    pk_col: str,
    pk_val: Any,
    allowed_fields: frozenset[str],
    fields: dict[str, Any],
) -> dict[str, Any] | None:
    if not fields:
        return _fetch_one(conn, f"SELECT * FROM {table} WHERE {pk_col} = ?", (pk_val,))

    invalid = set(fields) - allowed_fields
    if invalid:
        bad = ", ".join(sorted(invalid))
        raise ValueError(f"Invalid update field(s) for {table}: {bad}")

    assignments = ", ".join(f"{col} = ?" for col in fields)
    values = tuple(fields.values()) + (pk_val,)
    cur = conn.execute(
        f"UPDATE {table} SET {assignments} WHERE {pk_col} = ?",
        values,
    )
    conn.commit()
    if cur.rowcount == 0:
        return None
    return _fetch_one(conn, f"SELECT * FROM {table} WHERE {pk_col} = ?", (pk_val,))


def _delete_row(
    conn: sqlite3.Connection, table: str, pk_col: str, pk_val: Any
) -> bool:
    cur = conn.execute(f"DELETE FROM {table} WHERE {pk_col} = ?", (pk_val,))
    conn.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------------------
# nodes
# ---------------------------------------------------------------------------


def create_node(
    conn: sqlite3.Connection,
    display_name: str,
    node_class: str,
    connector_type: str,
    *,
    config_json: str | None = None,
    last_sync_utc: str | None = None,
    created_utc: str | None = None,
    node_id: str | None = None,
) -> dict[str, Any]:
    """Insert a new node (generating a UUIDv4 ``node_id`` by default)."""
    resolved_id = str(uuid.uuid4()) if node_id is None else node_id
    resolved_created = _utc_now() if created_utc is None else created_utc
    conn.execute(
        """
        INSERT INTO nodes (
            node_id, display_name, node_class, connector_type,
            config_json, last_sync_utc, created_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            resolved_id,
            display_name,
            node_class,
            connector_type,
            config_json,
            last_sync_utc,
            resolved_created,
        ),
    )
    conn.commit()
    row = get_node(conn, resolved_id)
    assert row is not None
    return row


def get_node(conn: sqlite3.Connection, node_id: str) -> dict[str, Any] | None:
    return _fetch_one(conn, "SELECT * FROM nodes WHERE node_id = ?", (node_id,))


def list_nodes(
    conn: sqlite3.Connection,
    *,
    node_class: str | None = None,
    connector_type: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if node_class is not None:
        clauses.append("node_class = ?")
        params.append(node_class)
    if connector_type is not None:
        clauses.append("connector_type = ?")
        params.append(connector_type)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return _fetch_all(
        conn, f"SELECT * FROM nodes{where} ORDER BY created_utc, node_id", tuple(params)
    )


def update_node(
    conn: sqlite3.Connection, node_id: str, **fields: Any
) -> dict[str, Any] | None:
    return _update_row(conn, "nodes", "node_id", node_id, _NODE_UPDATABLE, fields)


def delete_node(conn: sqlite3.Connection, node_id: str) -> bool:
    return _delete_row(conn, "nodes", "node_id", node_id)


# ---------------------------------------------------------------------------
# scan_roots
# ---------------------------------------------------------------------------


def create_scan_root(
    conn: sqlite3.Connection,
    node_id: str,
    root_path: str,
    *,
    volume_id: str | None = None,
    sync_cursor: str | None = None,
    is_enabled: int = 1,
    last_scanned_utc: str | None = None,
    root_id: str | None = None,
) -> dict[str, Any]:
    """Insert a whitelisted scan root (generating a UUIDv4 ``root_id`` by default)."""
    resolved_id = str(uuid.uuid4()) if root_id is None else root_id
    conn.execute(
        """
        INSERT INTO scan_roots (
            root_id, node_id, root_path, volume_id,
            sync_cursor, is_enabled, last_scanned_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            resolved_id,
            node_id,
            root_path,
            volume_id,
            sync_cursor,
            int(bool(is_enabled)),
            last_scanned_utc,
        ),
    )
    conn.commit()
    row = get_scan_root(conn, resolved_id)
    assert row is not None
    return row


def get_scan_root(conn: sqlite3.Connection, root_id: str) -> dict[str, Any] | None:
    return _fetch_one(conn, "SELECT * FROM scan_roots WHERE root_id = ?", (root_id,))


def list_scan_roots(
    conn: sqlite3.Connection,
    *,
    node_id: str | None = None,
    enabled_only: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if node_id is not None:
        clauses.append("node_id = ?")
        params.append(node_id)
    if enabled_only:
        clauses.append("is_enabled = 1")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return _fetch_all(
        conn, f"SELECT * FROM scan_roots{where} ORDER BY root_path, root_id", tuple(params)
    )


def update_scan_root(
    conn: sqlite3.Connection, root_id: str, **fields: Any
) -> dict[str, Any] | None:
    if "is_enabled" in fields:
        fields = {**fields, "is_enabled": int(bool(fields["is_enabled"]))}
    return _update_row(
        conn, "scan_roots", "root_id", root_id, _SCAN_ROOT_UPDATABLE, fields
    )


def delete_scan_root(conn: sqlite3.Connection, root_id: str) -> bool:
    return _delete_row(conn, "scan_roots", "root_id", root_id)


# ---------------------------------------------------------------------------
# scan_runs
# ---------------------------------------------------------------------------


def create_scan_run(
    conn: sqlite3.Connection,
    node_id: str,
    *,
    status: str = "RUNNING",
    started_utc: str | None = None,
    finished_utc: str | None = None,
    files_seen: int = 0,
    bytes_scanned: int = 0,
) -> dict[str, Any]:
    resolved_started = _utc_now() if started_utc is None else started_utc
    cur = conn.execute(
        """
        INSERT INTO scan_runs (
            node_id, started_utc, finished_utc, status, files_seen, bytes_scanned
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (node_id, resolved_started, finished_utc, status, files_seen, bytes_scanned),
    )
    conn.commit()
    row = get_scan_run(conn, int(cur.lastrowid))
    assert row is not None
    return row


def get_scan_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    return _fetch_one(conn, "SELECT * FROM scan_runs WHERE run_id = ?", (run_id,))


def list_scan_runs(
    conn: sqlite3.Connection,
    *,
    node_id: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if node_id is not None:
        clauses.append("node_id = ?")
        params.append(node_id)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return _fetch_all(
        conn, f"SELECT * FROM scan_runs{where} ORDER BY run_id", tuple(params)
    )


def update_scan_run(
    conn: sqlite3.Connection, run_id: int, **fields: Any
) -> dict[str, Any] | None:
    return _update_row(
        conn, "scan_runs", "run_id", run_id, _SCAN_RUN_UPDATABLE, fields
    )


def delete_scan_run(conn: sqlite3.Connection, run_id: int) -> bool:
    return _delete_row(conn, "scan_runs", "run_id", run_id)


# ---------------------------------------------------------------------------
# blobs
# ---------------------------------------------------------------------------


def create_blob(
    conn: sqlite3.Connection,
    kind: str,
    byte_size: int,
    tier: int,
    *,
    sha256: str | None = None,
    md5: str | None = None,
    crc32: str | None = None,
    native_ref: str | None = None,
    mime_type: str | None = None,
    text_hash: str | None = None,
    visual_hash: str | None = None,
    thumb_path: str | None = None,
    status: str = "ACTIVE",
    first_seen_utc: str | None = None,
) -> dict[str, Any]:
    resolved_first_seen = _utc_now() if first_seen_utc is None else first_seen_utc
    cur = conn.execute(
        """
        INSERT INTO blobs (
            kind, byte_size, sha256, md5, crc32, native_ref, tier,
            mime_type, text_hash, visual_hash, thumb_path, status, first_seen_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            kind,
            byte_size,
            sha256,
            md5,
            crc32,
            native_ref,
            tier,
            mime_type,
            text_hash,
            visual_hash,
            thumb_path,
            status,
            resolved_first_seen,
        ),
    )
    conn.commit()
    row = get_blob(conn, int(cur.lastrowid))
    assert row is not None
    return row


def get_blob(conn: sqlite3.Connection, blob_id: int) -> dict[str, Any] | None:
    return _fetch_one(conn, "SELECT * FROM blobs WHERE blob_id = ?", (blob_id,))


def get_blob_by_sha256_size(
    conn: sqlite3.Connection, sha256: str, byte_size: int
) -> dict[str, Any] | None:
    return _fetch_one(
        conn,
        "SELECT * FROM blobs WHERE sha256 = ? AND byte_size = ?",
        (sha256, byte_size),
    )


def get_blob_by_native_ref(
    conn: sqlite3.Connection, native_ref: str
) -> dict[str, Any] | None:
    return _fetch_one(
        conn, "SELECT * FROM blobs WHERE native_ref = ?", (native_ref,)
    )


def list_blobs(
    conn: sqlite3.Connection,
    *,
    kind: str | None = None,
    status: str | None = None,
    crc32: str | None = None,
    byte_size: int | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if kind is not None:
        clauses.append("kind = ?")
        params.append(kind)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if crc32 is not None:
        clauses.append("crc32 = ?")
        params.append(crc32)
    if byte_size is not None:
        clauses.append("byte_size = ?")
        params.append(byte_size)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return _fetch_all(
        conn, f"SELECT * FROM blobs{where} ORDER BY blob_id", tuple(params)
    )


def update_blob(
    conn: sqlite3.Connection, blob_id: int, **fields: Any
) -> dict[str, Any] | None:
    return _update_row(conn, "blobs", "blob_id", blob_id, _BLOB_UPDATABLE, fields)


def delete_blob(conn: sqlite3.Connection, blob_id: int) -> bool:
    return _delete_row(conn, "blobs", "blob_id", blob_id)


# ---------------------------------------------------------------------------
# instances
# ---------------------------------------------------------------------------


def create_instance(
    conn: sqlite3.Connection,
    blob_id: int,
    node_id: str,
    root_id: str,
    parent_dir: str,
    filename: str,
    state: str,
    first_seen_run_id: int,
    last_seen_run_id: int,
    *,
    remote_id: str = "",
    ext: str | None = None,
    mtime_utc: str | None = None,
    captured_utc: str | None = None,
    is_trashed: int = 0,
    meta_json: str | None = None,
) -> dict[str, Any]:
    cur = conn.execute(
        """
        INSERT INTO instances (
            blob_id, node_id, root_id, remote_id, parent_dir, filename,
            ext, mtime_utc, captured_utc, is_trashed, state,
            first_seen_run_id, last_seen_run_id, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            blob_id,
            node_id,
            root_id,
            remote_id,
            parent_dir,
            filename,
            ext,
            mtime_utc,
            captured_utc,
            int(bool(is_trashed)),
            state,
            first_seen_run_id,
            last_seen_run_id,
            meta_json,
        ),
    )
    conn.commit()
    row = get_instance(conn, int(cur.lastrowid))
    assert row is not None
    return row


def get_instance(conn: sqlite3.Connection, instance_id: int) -> dict[str, Any] | None:
    return _fetch_one(
        conn, "SELECT * FROM instances WHERE instance_id = ?", (instance_id,)
    )


def list_instances(
    conn: sqlite3.Connection,
    *,
    blob_id: int | None = None,
    node_id: str | None = None,
    root_id: str | None = None,
    state: str | None = None,
    parent_dir: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if blob_id is not None:
        clauses.append("blob_id = ?")
        params.append(blob_id)
    if node_id is not None:
        clauses.append("node_id = ?")
        params.append(node_id)
    if root_id is not None:
        clauses.append("root_id = ?")
        params.append(root_id)
    if state is not None:
        clauses.append("state = ?")
        params.append(state)
    if parent_dir is not None:
        clauses.append("parent_dir = ?")
        params.append(parent_dir)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return _fetch_all(
        conn, f"SELECT * FROM instances{where} ORDER BY instance_id", tuple(params)
    )


def update_instance(
    conn: sqlite3.Connection, instance_id: int, **fields: Any
) -> dict[str, Any] | None:
    if "is_trashed" in fields:
        fields = {**fields, "is_trashed": int(bool(fields["is_trashed"]))}
    return _update_row(
        conn, "instances", "instance_id", instance_id, _INSTANCE_UPDATABLE, fields
    )


def delete_instance(conn: sqlite3.Connection, instance_id: int) -> bool:
    return _delete_row(conn, "instances", "instance_id", instance_id)


# ---------------------------------------------------------------------------
# history_events
# ---------------------------------------------------------------------------


def create_history_event(
    conn: sqlite3.Connection,
    blob_id: int,
    node_id: str,
    event_type: str,
    path: str,
    *,
    run_id: int | None = None,
    instance_id: int | None = None,
    target_path: str | None = None,
    event_utc: str | None = None,
) -> dict[str, Any]:
    resolved_utc = _utc_now() if event_utc is None else event_utc
    cur = conn.execute(
        """
        INSERT INTO history_events (
            event_utc, run_id, blob_id, instance_id,
            node_id, event_type, path, target_path
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            resolved_utc,
            run_id,
            blob_id,
            instance_id,
            node_id,
            event_type,
            path,
            target_path,
        ),
    )
    conn.commit()
    row = get_history_event(conn, int(cur.lastrowid))
    assert row is not None
    return row


def get_history_event(
    conn: sqlite3.Connection, event_id: int
) -> dict[str, Any] | None:
    return _fetch_one(
        conn, "SELECT * FROM history_events WHERE event_id = ?", (event_id,)
    )


def list_history_events(
    conn: sqlite3.Connection,
    *,
    blob_id: int | None = None,
    node_id: str | None = None,
    run_id: int | None = None,
    event_type: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if blob_id is not None:
        clauses.append("blob_id = ?")
        params.append(blob_id)
    if node_id is not None:
        clauses.append("node_id = ?")
        params.append(node_id)
    if run_id is not None:
        clauses.append("run_id = ?")
        params.append(run_id)
    if event_type is not None:
        clauses.append("event_type = ?")
        params.append(event_type)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return _fetch_all(
        conn,
        f"SELECT * FROM history_events{where} ORDER BY event_utc DESC, event_id DESC",
        tuple(params),
    )


def update_history_event(
    conn: sqlite3.Connection, event_id: int, **fields: Any
) -> dict[str, Any] | None:
    return _update_row(
        conn,
        "history_events",
        "event_id",
        event_id,
        _HISTORY_EVENT_UPDATABLE,
        fields,
    )


def delete_history_event(conn: sqlite3.Connection, event_id: int) -> bool:
    return _delete_row(conn, "history_events", "event_id", event_id)


# ---------------------------------------------------------------------------
# similarity_pairs
# ---------------------------------------------------------------------------


def create_similarity_pair(
    conn: sqlite3.Connection,
    blob_id_a: int,
    blob_id_b: int,
    match_level: int,
    match_method: str,
    score: float,
    *,
    verdict: str = "PENDING",
) -> dict[str, Any]:
    """Insert a similarity pair without reordering IDs so CHECK enforces order."""
    cur = conn.execute(
        """
        INSERT INTO similarity_pairs (
            blob_id_a, blob_id_b, match_level, match_method, score, verdict
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (blob_id_a, blob_id_b, match_level, match_method, score, verdict),
    )
    conn.commit()
    row = get_similarity_pair(conn, int(cur.lastrowid))
    assert row is not None
    return row


def get_similarity_pair(
    conn: sqlite3.Connection, pair_id: int
) -> dict[str, Any] | None:
    return _fetch_one(
        conn, "SELECT * FROM similarity_pairs WHERE pair_id = ?", (pair_id,)
    )


def list_similarity_pairs(
    conn: sqlite3.Connection,
    *,
    blob_id: int | None = None,
    match_level: int | None = None,
    match_method: str | None = None,
    verdict: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if blob_id is not None:
        clauses.append("(blob_id_a = ? OR blob_id_b = ?)")
        params.extend((blob_id, blob_id))
    if match_level is not None:
        clauses.append("match_level = ?")
        params.append(match_level)
    if match_method is not None:
        clauses.append("match_method = ?")
        params.append(match_method)
    if verdict is not None:
        clauses.append("verdict = ?")
        params.append(verdict)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return _fetch_all(
        conn, f"SELECT * FROM similarity_pairs{where} ORDER BY pair_id", tuple(params)
    )


def update_similarity_pair(
    conn: sqlite3.Connection, pair_id: int, **fields: Any
) -> dict[str, Any] | None:
    return _update_row(
        conn,
        "similarity_pairs",
        "pair_id",
        pair_id,
        _SIMILARITY_PAIR_UPDATABLE,
        fields,
    )


def delete_similarity_pair(conn: sqlite3.Connection, pair_id: int) -> bool:
    return _delete_row(conn, "similarity_pairs", "pair_id", pair_id)


# ---------------------------------------------------------------------------
# policies
# ---------------------------------------------------------------------------


def create_policy(
    conn: sqlite3.Connection,
    name: str,
    *,
    min_copies: int = 1,
    max_copies: int = 1,
    required_nodes_json: str | None = None,
    forbidden_nodes_json: str | None = None,
    policy_id: str | None = None,
) -> dict[str, Any]:
    resolved_id = str(uuid.uuid4()) if policy_id is None else policy_id
    conn.execute(
        """
        INSERT INTO policies (
            policy_id, name, min_copies, max_copies,
            required_nodes_json, forbidden_nodes_json
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            resolved_id,
            name,
            min_copies,
            max_copies,
            required_nodes_json,
            forbidden_nodes_json,
        ),
    )
    conn.commit()
    row = get_policy(conn, resolved_id)
    assert row is not None
    return row


def get_policy(conn: sqlite3.Connection, policy_id: str) -> dict[str, Any] | None:
    return _fetch_one(conn, "SELECT * FROM policies WHERE policy_id = ?", (policy_id,))


def get_policy_by_name(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    return _fetch_one(conn, "SELECT * FROM policies WHERE name = ?", (name,))


def list_policies(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return _fetch_all(conn, "SELECT * FROM policies ORDER BY name, policy_id")


def update_policy(
    conn: sqlite3.Connection, policy_id: str, **fields: Any
) -> dict[str, Any] | None:
    return _update_row(
        conn, "policies", "policy_id", policy_id, _POLICY_UPDATABLE, fields
    )


def delete_policy(conn: sqlite3.Connection, policy_id: str) -> bool:
    return _delete_row(conn, "policies", "policy_id", policy_id)


# ---------------------------------------------------------------------------
# tags
# ---------------------------------------------------------------------------


def create_tag(
    conn: sqlite3.Connection,
    name: str,
    *,
    target_rel_dir: str | None = None,
    policy_id: str | None = None,
) -> dict[str, Any]:
    cur = conn.execute(
        """
        INSERT INTO tags (name, target_rel_dir, policy_id)
        VALUES (?, ?, ?)
        """,
        (name, target_rel_dir, policy_id),
    )
    conn.commit()
    row = get_tag(conn, int(cur.lastrowid))
    assert row is not None
    return row


def get_tag(conn: sqlite3.Connection, tag_id: int) -> dict[str, Any] | None:
    return _fetch_one(conn, "SELECT * FROM tags WHERE tag_id = ?", (tag_id,))


def get_tag_by_name(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    return _fetch_one(conn, "SELECT * FROM tags WHERE name = ?", (name,))


def list_tags(
    conn: sqlite3.Connection, *, policy_id: str | None = None
) -> list[dict[str, Any]]:
    if policy_id is not None:
        return _fetch_all(
            conn,
            "SELECT * FROM tags WHERE policy_id = ? ORDER BY name, tag_id",
            (policy_id,),
        )
    return _fetch_all(conn, "SELECT * FROM tags ORDER BY name, tag_id")


def update_tag(
    conn: sqlite3.Connection, tag_id: int, **fields: Any
) -> dict[str, Any] | None:
    return _update_row(conn, "tags", "tag_id", tag_id, _TAG_UPDATABLE, fields)


def delete_tag(conn: sqlite3.Connection, tag_id: int) -> bool:
    return _delete_row(conn, "tags", "tag_id", tag_id)
