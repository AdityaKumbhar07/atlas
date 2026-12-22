"""CRUD helpers for Project Atlas SQLite 3 tables (Schema v3.5 — Milestone 1.5A)."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

_NODE_UPDATABLE = frozenset(
    {
        "display_name",
        "node_class",
        "connector_type",
        "canonical_origin_id",
        "is_archived",
        "config_json",
        "last_sync_utc",
    }
)
_STORAGE_VOLUME_UPDATABLE = frozenset(
    {
        "volume_fingerprint",
        "last_host_node_id",
        "last_mount_point",
        "case_sensitive",
        "last_scanned_utc",
    }
)
_SCAN_ROOT_UPDATABLE = frozenset(
    {
        "root_path",
        "volume_id",
        "scope_rel_dir",
        "sync_cursor",
        "is_enabled",
        "last_scanned_utc",
    }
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
        "mime_type",
        "width",
        "height",
        "text_hash",
        "visual_hash",
        "thumb_path",
        "status",
        "first_seen_utc",
    }
)
_INSTANCE_UPDATABLE = frozenset(
    {
        "node_id",
        "root_id",
        "volume_id",
        "remote_id",
        "parent_dir",
        "filename",
        "ext",
        "mtime_utc",
        "captured_utc",
        "is_trashed",
        "is_project_internal",
        "project_root",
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


def normalize_rel_dir(path: str | None) -> str:
    """Normalize a volume-relative directory path to POSIX slashes with no edge slashes."""
    if not path:
        return ""
    s = str(path).replace("\\", "/").strip()
    parts = [p for p in s.split("/") if p and p != "."]
    return "/".join(parts)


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


def get_node_by_origin(
    conn: sqlite3.Connection, connector_type: str, canonical_origin_id: str
) -> dict[str, Any] | None:
    return _fetch_one(
        conn,
        "SELECT * FROM nodes WHERE connector_type = ? AND canonical_origin_id = ?",
        (connector_type, canonical_origin_id),
    )


def create_node(
    conn: sqlite3.Connection,
    display_name: str,
    node_class: str,
    connector_type: str,
    *,
    canonical_origin_id: str | None = None,
    is_archived: int = 0,
    config_json: str | None = None,
    last_sync_utc: str | None = None,
    created_utc: str | None = None,
    node_id: str | None = None,
) -> dict[str, Any]:
    """Insert a new node, or reconnect an existing node with the same origin.

    When ``canonical_origin_id`` is non-empty and a node with the same
    ``(connector_type, canonical_origin_id)`` already exists (even if archived),
    that existing row is unarchived, updated, and returned instead of cloning.
    """
    norm_origin = canonical_origin_id.strip() if canonical_origin_id else None
    if norm_origin:
        existing = get_node_by_origin(conn, connector_type, norm_origin)
        if existing is not None:
            updates: dict[str, Any] = {
                "display_name": display_name,
                "node_class": node_class,
                "is_archived": int(bool(is_archived)),
            }
            if config_json is not None:
                updates["config_json"] = config_json
            if last_sync_utc is not None:
                updates["last_sync_utc"] = last_sync_utc
            reconnected = update_node(conn, existing["node_id"], **updates)
            assert reconnected is not None
            return reconnected

    resolved_id = str(uuid.uuid4()) if node_id is None else node_id
    resolved_created = _utc_now() if created_utc is None else created_utc
    conn.execute(
        """
        INSERT INTO nodes (
            node_id, display_name, node_class, connector_type,
            canonical_origin_id, is_archived, config_json, last_sync_utc, created_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            resolved_id,
            display_name,
            node_class,
            connector_type,
            norm_origin,
            int(bool(is_archived)),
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
    include_archived: bool = True,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if node_class is not None:
        clauses.append("node_class = ?")
        params.append(node_class)
    if connector_type is not None:
        clauses.append("connector_type = ?")
        params.append(connector_type)
    if not include_archived:
        clauses.append("is_archived = 0")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return _fetch_all(
        conn, f"SELECT * FROM nodes{where} ORDER BY created_utc, node_id", tuple(params)
    )


def update_node(
    conn: sqlite3.Connection, node_id: str, **fields: Any
) -> dict[str, Any] | None:
    if "is_archived" in fields:
        fields = {**fields, "is_archived": int(bool(fields["is_archived"]))}
    return _update_row(conn, "nodes", "node_id", node_id, _NODE_UPDATABLE, fields)


def archive_node(conn: sqlite3.Connection, node_id: str) -> dict[str, Any] | None:
    return update_node(conn, node_id, is_archived=1)


def delete_node(conn: sqlite3.Connection, node_id: str) -> bool:
    return _delete_row(conn, "nodes", "node_id", node_id)


# ---------------------------------------------------------------------------
# storage_volumes
# ---------------------------------------------------------------------------


def create_storage_volume(
    conn: sqlite3.Connection,
    volume_fingerprint: str,
    *,
    volume_id: str | None = None,
    last_host_node_id: str | None = None,
    last_mount_point: str | None = None,
    case_sensitive: int = 0,
    last_scanned_utc: str | None = None,
) -> dict[str, Any]:
    resolved_id = str(uuid.uuid4()) if volume_id is None else volume_id
    conn.execute(
        """
        INSERT INTO storage_volumes (
            volume_id, volume_fingerprint, last_host_node_id,
            last_mount_point, case_sensitive, last_scanned_utc
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            resolved_id,
            volume_fingerprint,
            last_host_node_id,
            last_mount_point,
            int(bool(case_sensitive)),
            last_scanned_utc,
        ),
    )
    conn.commit()
    row = get_storage_volume(conn, resolved_id)
    assert row is not None
    return row


def get_storage_volume(
    conn: sqlite3.Connection, volume_id: str
) -> dict[str, Any] | None:
    return _fetch_one(
        conn, "SELECT * FROM storage_volumes WHERE volume_id = ?", (volume_id,)
    )


def get_storage_volume_by_fingerprint(
    conn: sqlite3.Connection, volume_fingerprint: str
) -> dict[str, Any] | None:
    return _fetch_one(
        conn,
        "SELECT * FROM storage_volumes WHERE volume_fingerprint = ?",
        (volume_fingerprint,),
    )


def get_or_create_storage_volume(
    conn: sqlite3.Connection,
    volume_fingerprint: str,
    *,
    volume_id: str | None = None,
    last_host_node_id: str | None = None,
    last_mount_point: str | None = None,
    case_sensitive: int = 0,
    last_scanned_utc: str | None = None,
) -> dict[str, Any]:
    existing = get_storage_volume_by_fingerprint(conn, volume_fingerprint)
    if existing is not None:
        updates: dict[str, Any] = {}
        if last_host_node_id is not None:
            updates["last_host_node_id"] = last_host_node_id
        if last_mount_point is not None:
            updates["last_mount_point"] = last_mount_point
        if updates:
            updated = update_storage_volume(conn, existing["volume_id"], **updates)
            assert updated is not None
            return updated
        return existing
    return create_storage_volume(
        conn,
        volume_fingerprint,
        volume_id=volume_id,
        last_host_node_id=last_host_node_id,
        last_mount_point=last_mount_point,
        case_sensitive=case_sensitive,
        last_scanned_utc=last_scanned_utc,
    )


def list_storage_volumes(
    conn: sqlite3.Connection, *, last_host_node_id: str | None = None
) -> list[dict[str, Any]]:
    if last_host_node_id is not None:
        return _fetch_all(
            conn,
            "SELECT * FROM storage_volumes WHERE last_host_node_id = ? ORDER BY volume_id",
            (last_host_node_id,),
        )
    return _fetch_all(conn, "SELECT * FROM storage_volumes ORDER BY volume_id")


def update_storage_volume(
    conn: sqlite3.Connection, volume_id: str, **fields: Any
) -> dict[str, Any] | None:
    if "case_sensitive" in fields:
        fields = {**fields, "case_sensitive": int(bool(fields["case_sensitive"]))}
    return _update_row(
        conn,
        "storage_volumes",
        "volume_id",
        volume_id,
        _STORAGE_VOLUME_UPDATABLE,
        fields,
    )


def delete_storage_volume(conn: sqlite3.Connection, volume_id: str) -> bool:
    return _delete_row(conn, "storage_volumes", "volume_id", volume_id)


# ---------------------------------------------------------------------------
# scan_roots
# ---------------------------------------------------------------------------


def create_scan_root(
    conn: sqlite3.Connection,
    node_id: str,
    root_path: str,
    *,
    volume_id: str | None = None,
    scope_rel_dir: str = "",
    sync_cursor: str | None = None,
    is_enabled: int = 1,
    last_scanned_utc: str | None = None,
    root_id: str | None = None,
) -> dict[str, Any]:
    """Insert a whitelisted scan root (generating a UUIDv4 ``root_id`` by default)."""
    resolved_id = str(uuid.uuid4()) if root_id is None else root_id
    norm_scope = normalize_rel_dir(scope_rel_dir)
    conn.execute(
        """
        INSERT INTO scan_roots (
            root_id, node_id, root_path, volume_id, scope_rel_dir,
            sync_cursor, is_enabled, last_scanned_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            resolved_id,
            node_id,
            root_path,
            volume_id,
            norm_scope,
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
    volume_id: str | None = None,
    enabled_only: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if node_id is not None:
        clauses.append("node_id = ?")
        params.append(node_id)
    if volume_id is not None:
        clauses.append("volume_id = ?")
        params.append(volume_id)
    if enabled_only:
        clauses.append("is_enabled = 1")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return _fetch_all(
        conn, f"SELECT * FROM scan_roots{where} ORDER BY root_path, root_id", tuple(params)
    )


def find_overlapping_scan_roots(
    conn: sqlite3.Connection,
    volume_id: str,
    scope_rel_dir: str,
    *,
    exclude_root_id: str | None = None,
) -> list[dict[str, Any]]:
    """Detect existing scan roots on ``volume_id`` whose scope overlaps ``scope_rel_dir``.

    Returns matching rows annotated with ``overlap_type`` in
    ``{"EXACT", "PARENT_OF", "CHILD_OF"}`` describing the existing root's
    relationship to the candidate ``scope_rel_dir``.
    """
    vol = get_storage_volume(conn, volume_id)
    case_sensitive = bool(vol["case_sensitive"]) if vol is not None else False
    cand = normalize_rel_dir(scope_rel_dir)
    cand_cmp = cand if case_sensitive else cand.lower()

    overlaps: list[dict[str, Any]] = []
    for root in list_scan_roots(conn, volume_id=volume_id):
        if exclude_root_id is not None and root["root_id"] == exclude_root_id:
            continue
        ex = normalize_rel_dir(root.get("scope_rel_dir"))
        ex_cmp = ex if case_sensitive else ex.lower()

        overlap_type: str | None = None
        if cand_cmp == ex_cmp:
            overlap_type = "EXACT"
        elif ex_cmp == "" or cand_cmp.startswith(ex_cmp + "/"):
            overlap_type = "PARENT_OF"
        elif cand_cmp == "" or ex_cmp.startswith(cand_cmp + "/"):
            overlap_type = "CHILD_OF"

        if overlap_type is not None:
            overlaps.append({**root, "overlap_type": overlap_type})
    return overlaps


def find_overlapping_roots_for_node(
    conn: sqlite3.Connection,
    node_id: str,
    root_path: str,
    *,
    volume_id: str | None = None,
    scope_rel_dir: str = "",
    exclude_root_id: str | None = None,
) -> list[dict[str, Any]]:
    """Detect overlapping roots using ``volume_id`` when bound, else normalized ``root_path``."""
    if volume_id:
        return find_overlapping_scan_roots(
            conn,
            volume_id,
            scope_rel_dir,
            exclude_root_id=exclude_root_id,
        )
    cand = normalize_rel_dir(root_path).lower()
    overlaps: list[dict[str, Any]] = []
    for root in list_scan_roots(conn, node_id=node_id):
        if exclude_root_id is not None and root["root_id"] == exclude_root_id:
            continue
        ex = normalize_rel_dir(root.get("root_path")).lower()
        overlap_type: str | None = None
        if cand == ex:
            overlap_type = "EXACT"
        elif cand.startswith(ex + "/"):
            overlap_type = "PARENT_OF"
        elif ex.startswith(cand + "/"):
            overlap_type = "CHILD_OF"
        if overlap_type is not None:
            overlaps.append({**root, "overlap_type": overlap_type})
    return overlaps


def update_scan_root(
    conn: sqlite3.Connection, root_id: str, **fields: Any
) -> dict[str, Any] | None:
    if "is_enabled" in fields:
        fields = {**fields, "is_enabled": int(bool(fields["is_enabled"]))}
    if "scope_rel_dir" in fields:
        fields = {**fields, "scope_rel_dir": normalize_rel_dir(fields["scope_rel_dir"])}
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
    *,
    sha256: str | None = None,
    md5: str | None = None,
    crc32: str | None = None,
    native_ref: str | None = None,
    mime_type: str | None = None,
    width: int | None = None,
    height: int | None = None,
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
            kind, byte_size, sha256, md5, crc32, native_ref,
            mime_type, width, height, text_hash, visual_hash,
            thumb_path, status, first_seen_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            kind,
            byte_size,
            sha256,
            md5,
            crc32,
            native_ref,
            mime_type,
            width,
            height,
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
    volume_id: str | None = None,
    remote_id: str = "",
    ext: str | None = None,
    mtime_utc: str | None = None,
    captured_utc: str | None = None,
    is_trashed: int = 0,
    is_project_internal: int = 0,
    project_root: str | None = None,
    meta_json: str | None = None,
) -> dict[str, Any]:
    resolved_vol_id = volume_id
    if resolved_vol_id is None:
        root_row = get_scan_root(conn, root_id)
        if root_row is None or not root_row.get("volume_id"):
            raise ValueError(
                f"volume_id is required for instances (root {root_id!r} is unbound)."
            )
        resolved_vol_id = str(root_row["volume_id"])

    norm_parent = normalize_rel_dir(parent_dir)
    norm_proj = None if project_root is None else normalize_rel_dir(project_root)

    cur = conn.execute(
        """
        INSERT INTO instances (
            blob_id, node_id, root_id, volume_id, remote_id, parent_dir, filename,
            ext, mtime_utc, captured_utc, is_trashed, is_project_internal,
            project_root, state, first_seen_run_id, last_seen_run_id, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            blob_id,
            node_id,
            root_id,
            resolved_vol_id,
            remote_id,
            norm_parent,
            filename,
            ext,
            mtime_utc,
            captured_utc,
            int(bool(is_trashed)),
            int(bool(is_project_internal)),
            norm_proj,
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
    volume_id: str | None = None,
    state: str | None = None,
    parent_dir: str | None = None,
    is_project_internal: int | None = None,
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
    if volume_id is not None:
        clauses.append("volume_id = ?")
        params.append(volume_id)
    if state is not None:
        clauses.append("state = ?")
        params.append(state)
    if parent_dir is not None:
        clauses.append("parent_dir = ?")
        params.append(normalize_rel_dir(parent_dir))
    if is_project_internal is not None:
        clauses.append("is_project_internal = ?")
        params.append(int(bool(is_project_internal)))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return _fetch_all(
        conn, f"SELECT * FROM instances{where} ORDER BY instance_id", tuple(params)
    )


def update_instance(
    conn: sqlite3.Connection, instance_id: int, **fields: Any
) -> dict[str, Any] | None:
    if "is_trashed" in fields:
        fields = {**fields, "is_trashed": int(bool(fields["is_trashed"]))}
    if "is_project_internal" in fields:
        fields = {
            **fields,
            "is_project_internal": int(bool(fields["is_project_internal"])),
        }
    if "parent_dir" in fields:
        fields = {**fields, "parent_dir": normalize_rel_dir(fields["parent_dir"])}
    return _update_row(
        conn, "instances", "instance_id", instance_id, _INSTANCE_UPDATABLE, fields
    )


def delete_instance(conn: sqlite3.Connection, instance_id: int) -> bool:
    return _delete_row(conn, "instances", "instance_id", instance_id)


# ---------------------------------------------------------------------------
# imported_snapshots
# ---------------------------------------------------------------------------


def create_imported_snapshot(
    conn: sqlite3.Connection,
    snapshot_sha256: str,
    node_id: str,
    *,
    snapshot_uuid: str | None = None,
    volume_id: str | None = None,
    snapshot_utc: str | None = None,
    imported_utc: str | None = None,
) -> dict[str, Any]:
    resolved_imported = _utc_now() if imported_utc is None else imported_utc
    conn.execute(
        """
        INSERT INTO imported_snapshots (
            snapshot_sha256, snapshot_uuid, node_id,
            volume_id, snapshot_utc, imported_utc
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            snapshot_sha256.lower(),
            snapshot_uuid,
            node_id,
            volume_id,
            snapshot_utc,
            resolved_imported,
        ),
    )
    conn.commit()
    row = get_imported_snapshot(conn, snapshot_sha256.lower())
    assert row is not None
    return row


def get_imported_snapshot(
    conn: sqlite3.Connection, snapshot_sha256: str
) -> dict[str, Any] | None:
    return _fetch_one(
        conn,
        "SELECT * FROM imported_snapshots WHERE snapshot_sha256 = ?",
        (snapshot_sha256.lower(),),
    )


def get_imported_snapshot_by_uuid(
    conn: sqlite3.Connection, snapshot_uuid: str
) -> dict[str, Any] | None:
    return _fetch_one(
        conn,
        "SELECT * FROM imported_snapshots WHERE snapshot_uuid = ?",
        (snapshot_uuid,),
    )


def list_imported_snapshots(
    conn: sqlite3.Connection,
    *,
    node_id: str | None = None,
    volume_id: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if node_id is not None:
        clauses.append("node_id = ?")
        params.append(node_id)
    if volume_id is not None:
        clauses.append("volume_id = ?")
        params.append(volume_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return _fetch_all(
        conn,
        f"SELECT * FROM imported_snapshots{where} ORDER BY imported_utc DESC",
        tuple(params),
    )


def delete_imported_snapshot(
    conn: sqlite3.Connection, snapshot_sha256: str
) -> bool:
    return _delete_row(
        conn, "imported_snapshots", "snapshot_sha256", snapshot_sha256.lower()
    )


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
