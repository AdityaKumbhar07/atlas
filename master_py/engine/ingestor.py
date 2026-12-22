"""Pure Set-Difference Ingestion Pipeline (Milestone 1.2 + Milestone 1.5A Hardening).

Implements:
- Pre-flight origin identity guard (``header.origin_id == node.canonical_origin_id``)
  and volume fingerprint verification before writing.
- Snapshot replay guard (reject duplicate ``snapshot_sha256`` / ``snapshot_uuid``)
  and rollback guard (block snapshots older than ``volume.last_scanned_utc`` unless
  ``allow_historical=True``).
- Dual-boot / drive-letter-safe volume binding via ``storage_volumes``.
- Strictly scoped set-difference per ``scope_rel_dir`` subtree so sibling folders
  are never marked ``GONE`` during per-root sub-folder syncs.
- Auto-detection of project bundles (``.uproject``, ``.git``, ``CMakeLists.txt``,
  ``package.json``, ``Engine/``, ``Intermediate/``, ``Saved/``) tagging matching
  instances ``is_project_internal = 1`` with ``project_root``.
- Blob resolution supporting ``BINARY``, ``CLOUD_NATIVE``, ``EMPTY``, ``CLOUD_STUB``,
  and ``SHORTCUT`` plus ``width`` / ``height`` (rigid ``blobs.tier`` removed).

Phase 1 lock: purely read-only with respect to filesystems; only reads the
snapshot ``.jsonl.gz`` and writes to ``atlas.db``.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from master_py.db.repository import (
    get_imported_snapshot,
    get_imported_snapshot_by_uuid,
    get_node,
    get_node_by_origin,
    get_or_create_storage_volume,
    get_storage_volume,
    get_storage_volume_by_fingerprint,
    normalize_rel_dir,
)

_PROJECT_MARKER_FILES = frozenset({"cmakelists.txt", "package.json"})
_PROJECT_MARKER_EXTS = (".uproject",)
_PROJECT_MARKER_DIRS = frozenset({".git", "engine", "intermediate", "saved"})


class IngestGuardError(ValueError):
    """Base exception raised when a pre-flight ingestion guard rejects a snapshot."""


class OriginMismatchError(IngestGuardError):
    """Raised when ``header.origin_id`` does not match ``node.canonical_origin_id``."""


class VolumeMismatchError(IngestGuardError):
    """Raised when a snapshot header's volume fingerprint mismatches a bound volume."""


class DuplicateSnapshotError(IngestGuardError):
    """Raised when ``snapshot_sha256`` or ``snapshot_uuid`` was already imported."""


class StaleSnapshotError(IngestGuardError):
    """Raised when ``snapshot_utc`` is older than ``volume.last_scanned_utc``."""


@dataclass
class IngestResult:
    """Summary metrics returned by ``ingest_snapshot``."""

    run_id: int
    node_id: str
    status: str
    snapshot_sha256: str = ""
    snapshot_uuid: str | None = None
    files_seen: int = 0
    bytes_scanned: int = 0
    roots_diffed: int = 0
    roots_skipped_offline: int = 0
    entries_collapsed: int = 0
    seen_events: int = 0
    gone_events: int = 0
    zero_copies_events: int = 0
    takeout_upgrades: int = 0
    project_internal_count: int = 0
    touched_blob_ids: set[int] = field(default_factory=set)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _max_utc_str(a: str | None, b: str | None) -> str | None:
    if not a:
        return b
    if not b:
        return a
    da = _parse_utc(a)
    db = _parse_utc(b)
    if da is None:
        return b
    if db is None:
        return a
    return a if da >= db else b


def _compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65_536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _norm_hex(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip().lower()
    return s if s else None


def _norm_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _norm_opt_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_meta(meta: Any) -> dict[str, Any]:
    if meta is None:
        return {}
    if isinstance(meta, dict):
        return dict(meta)
    if isinstance(meta, str):
        s = meta.strip()
        if not s:
            return {}
        parsed = json.loads(s)
        return dict(parsed) if isinstance(parsed, dict) else {"value": parsed}
    return {"value": meta}


def _meta_to_json(meta: dict[str, Any]) -> str:
    return json.dumps(meta, sort_keys=True, ensure_ascii=False)


def _rel_path(parent_dir: str, filename: str) -> str:
    p = normalize_rel_dir(parent_dir)
    return f"{p}/{filename}" if p else filename


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def stream_snapshot(
    snapshot_path: str | Path,
) -> tuple[dict[str, Any], Iterator[dict[str, Any]]]:
    """Open a ``.jsonl.gz`` snapshot and return ``(header, entry_iterator)``."""
    path = Path(snapshot_path)
    gz = gzip.open(path, "rt", encoding="utf-8")
    try:
        header_line = ""
        for raw in gz:
            stripped = raw.strip()
            if stripped:
                header_line = stripped
                break
        if not header_line:
            raise ValueError(f"Snapshot is empty: {path}")
        header = json.loads(header_line)
        if not isinstance(header, dict) or (
            header.get("type") not in (None, "header")
        ):
            raise ValueError(f"Snapshot line 1 is not a valid header: {path}")
    except Exception:
        gz.close()
        raise

    def _iter_entries() -> Iterator[dict[str, Any]]:
        try:
            for raw in gz:
                stripped = raw.strip()
                if not stripped:
                    continue
                obj = json.loads(stripped)
                if isinstance(obj, dict) and obj.get("type") in (None, "entry"):
                    yield obj
        finally:
            gz.close()

    return header, _iter_entries()


@contextmanager
def _atomic_root_tx(conn: sqlite3.Connection, sp_name: str) -> Iterator[None]:
    """Run a root's ingestion inside an atomic transaction or savepoint."""
    nested = conn.in_transaction
    if nested:
        conn.execute(f"SAVEPOINT {sp_name}")
    else:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        if nested:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        else:
            conn.execute("ROLLBACK")
        raise
    else:
        if nested:
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        else:
            conn.execute("COMMIT")


def _extract_albums(entry: dict[str, Any], meta: dict[str, Any]) -> list[str]:
    albums: list[str] = []
    existing = meta.get("albums")
    if isinstance(existing, list):
        for item in existing:
            s = str(item).strip()
            if s and s not in albums:
                albums.append(s)
    parent = normalize_rel_dir(entry.get("parent_dir"))
    if parent and parent not in albums:
        albums.append(parent)
    return albums


def _collapse_takeout_duplicates(
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Collapse internal Takeout album double-exports by (filename, byte_size, crc32)."""
    grouped: dict[tuple[str, int, str], dict[str, Any]] = {}
    ordered_out: list[dict[str, Any]] = []
    collapsed_count = 0

    for raw in entries:
        entry = dict(raw)
        meta = _normalize_meta(entry.get("meta_json"))
        filename = _norm_str(entry.get("filename"))
        byte_size = int(entry.get("byte_size") or 0)
        crc32 = _norm_hex(entry.get("crc32"))
        kind = _norm_str(entry.get("kind") or "BINARY").upper()

        if kind == "BINARY" and byte_size > 0 and crc32 is not None:
            key = (filename, byte_size, crc32)
            albums = _extract_albums(entry, meta)
            existing = grouped.get(key)
            if existing is None:
                if albums:
                    meta["albums"] = albums
                entry["meta_json"] = meta
                grouped[key] = entry
                ordered_out.append(entry)
            else:
                collapsed_count += 1
                ex_meta = existing["meta_json"]
                ex_albums: list[str] = list(ex_meta.get("albums") or [])
                for alb in albums:
                    if alb not in ex_albums:
                        ex_albums.append(alb)
                if ex_albums:
                    ex_meta["albums"] = ex_albums
                for k, v in meta.items():
                    if k != "albums" and k not in ex_meta:
                        ex_meta[k] = v
                existing["meta_json"] = ex_meta
        else:
            entry["meta_json"] = meta
            ordered_out.append(entry)

    return ordered_out, collapsed_count


def _detect_project_roots(
    entries: list[dict[str, Any]],
    *,
    existing_project_roots: set[str] | None = None,
) -> set[str]:
    """Detect project bundle roots from marker files and directory segments.

    Marker files: ``.uproject``, ``CMakeLists.txt``, ``package.json``.
    Marker dirs: ``.git``, ``Engine/``, ``Intermediate/``, ``Saved/``.
    """
    detected: set[str] = set(existing_project_roots or ())
    for entry in entries:
        parent_dir = normalize_rel_dir(entry.get("parent_dir"))
        filename_lower = _norm_str(entry.get("filename")).lower()

        if filename_lower in _PROJECT_MARKER_FILES or filename_lower.endswith(
            _PROJECT_MARKER_EXTS
        ):
            detected.add(parent_dir)

        if parent_dir:
            parts = parent_dir.split("/")
            for idx, seg in enumerate(parts):
                if seg.lower() in _PROJECT_MARKER_DIRS:
                    detected.add("/".join(parts[:idx]))
                    break
    return detected


def _match_project_root(
    parent_dir: str,
    project_roots: set[str],
    *,
    case_sensitive: bool,
) -> str | None:
    """Return the deepest detected project root containing ``parent_dir``, or None."""
    if not project_roots:
        return None
    norm_parent = normalize_rel_dir(parent_dir)
    p_cmp = norm_parent if case_sensitive else norm_parent.lower()

    best: str | None = None
    best_len = -1
    for pr in project_roots:
        pr_cmp = pr if case_sensitive else pr.lower()
        if pr_cmp == "":
            matched = True
        else:
            matched = p_cmp == pr_cmp or p_cmp.startswith(pr_cmp + "/")
        if matched and len(pr) > best_len:
            best = pr
            best_len = len(pr)
    return best


def _resolve_blob_id(
    conn: sqlite3.Connection,
    entry: dict[str, Any],
    *,
    node_id: str,
    old_empty_by_slot: dict[tuple[str, str, str], int],
    now_utc: str,
    result: IngestResult,
) -> int:
    """Resolve an entry to a ``blobs.blob_id`` per Stage 2 rules (Schema v3.5)."""
    raw_kind = _norm_str(entry.get("kind") or "BINARY").upper()
    byte_size = int(entry.get("byte_size") or 0)
    sha256 = _norm_hex(entry.get("sha256"))
    md5 = _norm_hex(entry.get("md5"))
    crc32 = _norm_hex(entry.get("crc32"))
    remote_id = _norm_str(entry.get("remote_id"))
    parent_dir = normalize_rel_dir(entry.get("parent_dir"))
    filename = _norm_str(entry.get("filename"))
    mime_type = entry.get("mime_type")
    width = _norm_opt_int(entry.get("width"))
    height = _norm_opt_int(entry.get("height"))
    first_seen = _norm_str(entry.get("captured_utc")) or now_utc

    # Case 1: byte_size == 0 (BINARY) -> EMPTY (never grouped as duplicates)
    if raw_kind == "EMPTY" or (raw_kind == "BINARY" and byte_size == 0):
        slot = (parent_dir, filename, remote_id)
        existing_empty_id = old_empty_by_slot.get(slot)
        if existing_empty_id is not None:
            return existing_empty_id
        cur = conn.execute(
            """
            INSERT INTO blobs (kind, byte_size, sha256, md5, crc32, mime_type, width, height, status, first_seen_utc)
            VALUES ('EMPTY', 0, NULL, NULL, NULL, ?, ?, ?, 'ACTIVE', ?)
            """,
            (mime_type, width, height, first_seen),
        )
        return int(cur.lastrowid)

    # Case 2: CLOUD_NATIVE, CLOUD_STUB, SHORTCUT -> match by native_ref
    if raw_kind in ("CLOUD_NATIVE", "CLOUD_STUB", "SHORTCUT"):
        prefix = "" if raw_kind == "CLOUD_NATIVE" else f"{raw_kind.lower()}:"
        native_ref = _norm_str(entry.get("native_ref")) or (
            f"{prefix}{node_id}:{remote_id}"
            if remote_id
            else f"{prefix}{node_id}:{_rel_path(parent_dir, filename)}"
        )
        row = conn.execute(
            "SELECT blob_id FROM blobs WHERE native_ref = ?", (native_ref,)
        ).fetchone()
        if row is not None:
            return int(row[0])
        cur = conn.execute(
            """
            INSERT INTO blobs (kind, byte_size, sha256, md5, crc32, native_ref, mime_type, width, height, status, first_seen_utc)
            VALUES (?, ?, NULL, NULL, NULL, ?, ?, ?, ?, 'ACTIVE', ?)
            """,
            (raw_kind, byte_size, native_ref, mime_type, width, height, first_seen),
        )
        return int(cur.lastrowid)

    # Case 3: BINARY with sha256 -> match (sha256, byte_size), else upgrade unique Takeout-only blob
    if sha256 is not None:
        row = conn.execute(
            "SELECT blob_id, md5, crc32, width, height FROM blobs WHERE sha256 = ? AND byte_size = ?",
            (sha256, byte_size),
        ).fetchone()
        if row is not None:
            blob_id = int(row[0])
            if (
                (row[1] is None and md5 is not None)
                or (row[2] is None and crc32 is not None)
                or (row[3] is None and width is not None)
                or (row[4] is None and height is not None)
            ):
                conn.execute(
                    """
                    UPDATE blobs
                    SET md5 = COALESCE(md5, ?),
                        crc32 = COALESCE(crc32, ?),
                        width = COALESCE(width, ?),
                        height = COALESCE(height, ?)
                    WHERE blob_id = ?
                    """,
                    (md5, crc32, width, height, blob_id),
                )
            return blob_id

        if crc32 is not None:
            candidates = conn.execute(
                """
                SELECT blob_id FROM blobs
                WHERE kind = 'BINARY' AND sha256 IS NULL AND crc32 = ? AND byte_size = ?
                """,
                (crc32, byte_size),
            ).fetchall()
            if len(candidates) == 1:
                blob_id = int(candidates[0][0])
                conn.execute(
                    """
                    UPDATE blobs
                    SET sha256 = ?,
                        md5 = COALESCE(md5, ?),
                        mime_type = COALESCE(mime_type, ?),
                        width = COALESCE(width, ?),
                        height = COALESCE(height, ?)
                    WHERE blob_id = ?
                    """,
                    (sha256, md5, mime_type, width, height, blob_id),
                )
                result.takeout_upgrades += 1
                return blob_id

        cur = conn.execute(
            """
            INSERT INTO blobs (kind, byte_size, sha256, md5, crc32, mime_type, width, height, status, first_seen_utc)
            VALUES ('BINARY', ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?)
            """,
            (byte_size, sha256, md5, crc32, mime_type, width, height, first_seen),
        )
        return int(cur.lastrowid)

    # Case 4: Takeout-only BINARY (sha256 IS NULL) -> attach to unique (crc32, byte_size) or insert new
    if crc32 is not None:
        candidates = conn.execute(
            """
            SELECT blob_id FROM blobs
            WHERE kind = 'BINARY' AND crc32 = ? AND byte_size = ?
            """,
            (crc32, byte_size),
        ).fetchall()
        if len(candidates) == 1:
            return int(candidates[0][0])

    cur = conn.execute(
        """
        INSERT INTO blobs (kind, byte_size, sha256, md5, crc32, mime_type, width, height, status, first_seen_utc)
        VALUES ('BINARY', ?, NULL, ?, ?, ?, ?, ?, 'ACTIVE', ?)
        """,
        (byte_size, md5, crc32, mime_type, width, height, first_seen),
    )
    return int(cur.lastrowid)


def _instance_key(
    parent_dir: str,
    filename: str,
    remote_id: str,
    blob_id: int,
    *,
    case_sensitive: bool,
) -> tuple[str, str, str, int]:
    if case_sensitive:
        return (parent_dir, filename, remote_id, blob_id)
    return (parent_dir.lower(), filename.lower(), remote_id, blob_id)


def _empty_slot_key(
    parent_dir: str,
    filename: str,
    remote_id: str,
    *,
    case_sensitive: bool,
) -> tuple[str, str, str]:
    if case_sensitive:
        return (parent_dir, filename, remote_id)
    return (parent_dir.lower(), filename.lower(), remote_id)


def ingest_snapshot(
    conn: sqlite3.Connection,
    snapshot_path: str | Path,
    *,
    node_id: str | None = None,
    allow_historical: bool = False,
    progress_cb: Callable[[str], None] | None = None,
) -> IngestResult:
    """Ingest a ``.jsonl.gz`` snapshot using the hardened Pure Set-Difference Pipeline."""
    snap_file = Path(snapshot_path)
    snapshot_sha256 = _compute_file_sha256(snap_file)
    header, entry_iter = stream_snapshot(snap_file)

    resolved_node_id = node_id or _norm_str(header.get("node_id"))
    if not resolved_node_id:
        raise ValueError("Snapshot header missing node_id and none was supplied.")

    node = get_node(conn, resolved_node_id)
    if node is None:
        raise ValueError(f"Unknown node_id: {resolved_node_id}")
    is_snapshot_only = node["node_class"] == "SNAPSHOT_ONLY"

    # --- Pre-flight Guard 1: Canonical Origin Identity ---
    hdr_origin = _norm_str(header.get("origin_id")).strip() or None
    db_origin = _norm_str(node.get("canonical_origin_id")).strip() or None
    if db_origin is not None and hdr_origin != db_origin:
        raise OriginMismatchError(
            f"Snapshot origin_id {hdr_origin!r} does not match node "
            f"{resolved_node_id!r} canonical_origin_id {db_origin!r}."
        )
    if db_origin is None and hdr_origin is not None:
        owner = get_node_by_origin(conn, node["connector_type"], hdr_origin)
        if owner is not None and owner["node_id"] != resolved_node_id:
            raise OriginMismatchError(
                f"Snapshot origin_id {hdr_origin!r} is already bound to node "
                f"{owner['node_id']!r}, not {resolved_node_id!r}."
            )

    # --- Pre-flight Guard 2: Duplicate Snapshot Replay Guard ---
    snapshot_uuid = _norm_str(header.get("snapshot_uuid")).strip() or None
    snapshot_utc = _norm_str(header.get("snapshot_utc")).strip() or None
    if get_imported_snapshot(conn, snapshot_sha256) is not None:
        raise DuplicateSnapshotError(
            f"Duplicate snapshot rejected (snapshot_sha256={snapshot_sha256})."
        )
    if snapshot_uuid is not None and (
        get_imported_snapshot_by_uuid(conn, snapshot_uuid) is not None
    ):
        raise DuplicateSnapshotError(
            f"Duplicate snapshot rejected (snapshot_uuid={snapshot_uuid})."
        )

    # Load registered scan_roots for this node
    registered_rows = conn.execute(
        """
        SELECT root_id, root_path, volume_id, scope_rel_dir, is_enabled
        FROM scan_roots
        WHERE node_id = ?
        """,
        (resolved_node_id,),
    ).fetchall()
    registered_by_id = {row["root_id"]: dict(row) for row in registered_rows}

    roots_checked = header.get("roots_checked") or []
    checked_by_id: dict[str, dict[str, Any]] = {
        _norm_str(r.get("root_id")): r
        for r in roots_checked
        if isinstance(r, dict) and r.get("root_id")
    }

    # --- Pre-flight Guard 3: Header volume_fingerprint & Rollback Guard ---
    hdr_top_fp = _norm_str(header.get("volume_fingerprint")).strip() or None
    if hdr_top_fp is not None:
        for db_root in registered_by_id.values():
            if not db_root["is_enabled"] or not db_root.get("volume_id"):
                continue
            chk = checked_by_id.get(db_root["root_id"])
            if chk is None or not bool(chk.get("reachable", False)):
                continue
            stored_vol = get_storage_volume(conn, db_root["volume_id"])
            if stored_vol is not None and stored_vol["volume_fingerprint"] != hdr_top_fp:
                raise VolumeMismatchError(
                    f"Header volume_fingerprint {hdr_top_fp!r} does not match bound "
                    f"volume {stored_vol['volume_fingerprint']!r} for root {db_root['root_id']!r}."
                )

    eligible_roots: dict[str, tuple[dict[str, Any], dict[str, Any], str]] = {}
    has_partial = False
    skipped_offline_preflight = 0
    snapshot_dt = _parse_utc(snapshot_utc)
    is_incremental = _norm_str(header.get("sync_mode")).lower() == "incremental"
    removed_remote_ids = {
        _norm_str(rid) for rid in (header.get("removed_remote_ids") or []) if _norm_str(rid)
    }

    for root_id, db_root in registered_by_id.items():
        if not db_root["is_enabled"]:
            continue
        chk = checked_by_id.get(root_id)
        if chk is None or not bool(chk.get("reachable", False)):
            has_partial = True
            skipped_offline_preflight += 1
            continue

        hdr_fp = (
            _norm_str(chk.get("volume_fingerprint")).strip()
            or _norm_str(chk.get("volume_id")).strip()
            or hdr_top_fp
            or None
        )
        bound_vol_id = db_root.get("volume_id")
        if bound_vol_id:
            stored_vol = get_storage_volume(conn, bound_vol_id)
            if stored_vol is None:
                has_partial = True
                skipped_offline_preflight += 1
                continue
            if hdr_fp is None or hdr_fp != stored_vol["volume_fingerprint"]:
                has_partial = True
                skipped_offline_preflight += 1
                continue
            last_vol_dt = _parse_utc(stored_vol.get("last_scanned_utc"))
            if (
                snapshot_dt is not None
                and last_vol_dt is not None
                and snapshot_dt < last_vol_dt
                and not allow_historical
            ):
                raise StaleSnapshotError(
                    f"Snapshot timestamp {snapshot_utc} is older than volume "
                    f"{stored_vol['volume_id']} last_scanned_utc "
                    f"{stored_vol['last_scanned_utc']}."
                )
            effective_fp = stored_vol["volume_fingerprint"]
        else:
            effective_fp = hdr_fp or f"root:{root_id}"
            existing_vol = get_storage_volume_by_fingerprint(conn, effective_fp)
            if existing_vol is not None:
                last_vol_dt = _parse_utc(existing_vol.get("last_scanned_utc"))
                if (
                    snapshot_dt is not None
                    and last_vol_dt is not None
                    and snapshot_dt < last_vol_dt
                    and not allow_historical
                ):
                    raise StaleSnapshotError(
                        f"Snapshot timestamp {snapshot_utc} is older than volume "
                        f"{existing_vol['volume_id']} last_scanned_utc "
                        f"{existing_vol['last_scanned_utc']}."
                    )

        eligible_roots[root_id] = (db_root, chk, effective_fp)

    # All pre-flight guards passed — open scan_runs row now.
    started_utc = _utc_now()
    cur = conn.execute(
        """
        INSERT INTO scan_runs (node_id, started_utc, status, files_seen, bytes_scanned)
        VALUES (?, ?, 'RUNNING', 0, 0)
        """,
        (resolved_node_id, started_utc),
    )
    conn.commit()
    run_id = int(cur.lastrowid)

    result = IngestResult(
        run_id=run_id,
        node_id=resolved_node_id,
        status="RUNNING",
        snapshot_sha256=snapshot_sha256,
        snapshot_uuid=snapshot_uuid,
        roots_skipped_offline=skipped_offline_preflight,
    )
    last_gone_path_by_blob: dict[int, str] = {}
    touched_volume_ids: list[str] = []

    try:
        # Group snapshot entries by eligible root_id while streaming
        entries_by_root: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for entry in entry_iter:
            r_id = _norm_str(entry.get("root_id"))
            if r_id in eligible_roots:
                entries_by_root[r_id].append(entry)

        # For SNAPSHOT_ONLY nodes, collapse Takeout album double-exports across ALL
        # eligible roots (e.g. split ZIP part 1 has Album copy, part 2 has Year copy).
        if is_snapshot_only and len(eligible_roots) > 1:
            combined_entries: list[dict[str, Any]] = []
            for r_id in eligible_roots:
                combined_entries.extend(entries_by_root.get(r_id, []))
            collapsed_all, collapsed_n = _collapse_takeout_duplicates(combined_entries)
            result.entries_collapsed += collapsed_n
            entries_by_root = defaultdict(list)
            for ent in collapsed_all:
                entries_by_root[_norm_str(ent.get("root_id"))].append(ent)

        # Stage 2 & Stage 3: Per-root atomic diff scoped to (volume_id, scope_rel_dir)
        now_utc = _utc_now()
        for root_idx, (root_id, (db_root, chk, effective_fp)) in enumerate(
            eligible_roots.items()
        ):
            raw_entries = entries_by_root.get(root_id, [])
            if is_snapshot_only:
                if len(eligible_roots) > 1:
                    root_entries = raw_entries
                else:
                    root_entries, collapsed = _collapse_takeout_duplicates(raw_entries)
                    result.entries_collapsed += collapsed
            else:
                root_entries = []
                for raw in raw_entries:
                    e = dict(raw)
                    e["meta_json"] = _normalize_meta(e.get("meta_json"))
                    root_entries.append(e)

            raw_chk_scope = chk.get("scope_rel_dir")
            scope_rel_dir = normalize_rel_dir(
                raw_chk_scope if raw_chk_scope is not None else db_root.get("scope_rel_dir")
            )
            mount_point = _norm_str(chk.get("mount_point")) or db_root["root_path"]
            case_sensitive_hint = int(bool(chk.get("case_sensitive", False)))

            with _atomic_root_tx(conn, f"atlas_ingest_root_{root_idx}"):
                # Resolve or create storage_volumes record (supports dual-boot merge!)
                vol_row = conn.execute(
                    "SELECT * FROM storage_volumes WHERE volume_fingerprint = ?",
                    (effective_fp,),
                ).fetchone()
                if vol_row is None:
                    preferred_vol_id = (
                        _norm_str(chk.get("volume_id")).strip() or effective_fp
                    )
                    conflict = conn.execute(
                        "SELECT 1 FROM storage_volumes WHERE volume_id = ?",
                        (preferred_vol_id,),
                    ).fetchone()
                    if conflict is not None:
                        import uuid as _uuid

                        preferred_vol_id = str(_uuid.uuid4())
                    conn.execute(
                        """
                        INSERT INTO storage_volumes (
                            volume_id, volume_fingerprint, last_host_node_id,
                            last_mount_point, case_sensitive, last_scanned_utc
                        ) VALUES (?, ?, ?, ?, ?, NULL)
                        """,
                        (
                            preferred_vol_id,
                            effective_fp,
                            resolved_node_id,
                            mount_point,
                            case_sensitive_hint,
                        ),
                    )
                    vol_row = conn.execute(
                        "SELECT * FROM storage_volumes WHERE volume_id = ?",
                        (preferred_vol_id,),
                    ).fetchone()

                assert vol_row is not None
                vol_id = str(vol_row["volume_id"])
                case_sensitive = bool(vol_row["case_sensitive"])
                touched_volume_ids.append(vol_id)

                # Bind scan_roots.volume_id & scope_rel_dir if needed
                if not db_root.get("volume_id"):
                    conn.execute(
                        "UPDATE scan_roots SET volume_id = ?, scope_rel_dir = ? WHERE root_id = ?",
                        (vol_id, scope_rel_dir, root_id),
                    )
                elif raw_chk_scope is not None and scope_rel_dir != normalize_rel_dir(
                    db_root.get("scope_rel_dir")
                ):
                    conn.execute(
                        "UPDATE scan_roots SET scope_rel_dir = ? WHERE root_id = ?",
                        (scope_rel_dir, root_id),
                    )

                # Load existing instances strictly within (volume_id, scope_rel_dir subtree)
                if scope_rel_dir == "":
                    existing_rows = conn.execute(
                        """
                        SELECT i.instance_id, i.blob_id, i.parent_dir, i.filename, i.remote_id,
                               i.state, i.project_root, b.kind AS blob_kind
                        FROM instances i
                        JOIN blobs b ON b.blob_id = i.blob_id
                        WHERE i.volume_id = ?
                        """,
                        (vol_id,),
                    ).fetchall()
                else:
                    escaped = _escape_like(scope_rel_dir)
                    collate = "" if case_sensitive else " COLLATE NOCASE"
                    existing_rows = conn.execute(
                        f"""
                        SELECT i.instance_id, i.blob_id, i.parent_dir, i.filename, i.remote_id,
                               i.state, i.project_root, b.kind AS blob_kind
                        FROM instances i
                        JOIN blobs b ON b.blob_id = i.blob_id
                        WHERE i.volume_id = ?
                          AND (i.parent_dir = ?{collate} OR i.parent_dir LIKE ? ESCAPE '\\')
                        """,
                        (vol_id, scope_rel_dir, f"{escaped}/%"),
                    ).fetchall()

                # Gather any known ancestor project_roots on this volume for sub-folder syncs
                existing_proj_roots: set[str] = set()
                if scope_rel_dir:
                    proj_rows = conn.execute(
                        """
                        SELECT DISTINCT project_root FROM instances
                        WHERE volume_id = ? AND is_project_internal = 1 AND project_root IS NOT NULL
                        """,
                        (vol_id,),
                    ).fetchall()
                    scope_cmp = scope_rel_dir if case_sensitive else scope_rel_dir.lower()
                    for prow in proj_rows:
                        pr = normalize_rel_dir(prow[0])
                        pr_cmp = pr if case_sensitive else pr.lower()
                        if pr_cmp == "" or scope_cmp == pr_cmp or scope_cmp.startswith(pr_cmp + "/"):
                            existing_proj_roots.add(pr)

                project_roots = _detect_project_roots(
                    root_entries, existing_project_roots=existing_proj_roots
                )

                all_by_key: dict[tuple[str, str, str, int], dict[str, Any]] = {}
                old_present: dict[tuple[str, str, str, int], dict[str, Any]] = {}
                old_empty_by_slot: dict[tuple[str, str, str], int] = {}

                for row in existing_rows:
                    key = _instance_key(
                        row["parent_dir"],
                        row["filename"],
                        row["remote_id"],
                        int(row["blob_id"]),
                        case_sensitive=case_sensitive,
                    )
                    row_dict = dict(row)
                    all_by_key[key] = row_dict
                    if row["state"] == "PRESENT":
                        old_present[key] = row_dict
                    if row["blob_kind"] == "EMPTY":
                        slot = _empty_slot_key(
                            row["parent_dir"],
                            row["filename"],
                            row["remote_id"],
                            case_sensitive=case_sensitive,
                        )
                        old_empty_by_slot[slot] = int(row["blob_id"])

                # Stage 2: resolve every entry in this root to a blob_id and build New_Set
                new_set: dict[tuple[str, str, str, int], dict[str, Any]] = {}
                root_total = len(root_entries)
                for idx_e, entry in enumerate(root_entries, start=1):
                    norm_parent = normalize_rel_dir(entry.get("parent_dir"))
                    entry["parent_dir"] = norm_parent
                    blob_id = _resolve_blob_id(
                        conn,
                        entry,
                        node_id=resolved_node_id,
                        old_empty_by_slot=old_empty_by_slot,
                        now_utc=now_utc,
                        result=result,
                    )
                    filename = _norm_str(entry.get("filename"))
                    remote_id = _norm_str(entry.get("remote_id"))
                    key = _instance_key(
                        norm_parent,
                        filename,
                        remote_id,
                        blob_id,
                        case_sensitive=case_sensitive,
                    )
                    matched_proj = _match_project_root(
                        norm_parent, project_roots, case_sensitive=case_sensitive
                    )
                    entry["_is_project_internal"] = 1 if matched_proj is not None else 0
                    entry["_project_root"] = matched_proj
                    entry["_blob_id"] = blob_id
                    if matched_proj is not None:
                        result.project_internal_count += 1

                    new_set[key] = entry
                    result.files_seen += 1
                    result.bytes_scanned += int(entry.get("byte_size") or 0)
                    result.touched_blob_ids.add(blob_id)
                    if progress_cb is not None and (
                        idx_e % 500 == 0 or idx_e == root_total
                    ):
                        pct = int((idx_e / root_total) * 100) if root_total else 100
                        progress_cb(f"ingesting {idx_e:,}/{root_total:,} • {pct}%")

                old_keys = set(old_present)
                new_keys = set(new_set)

                # Old ∩ New -> update metadata only (no MODIFIED events)
                for key in old_keys & new_keys:
                    entry = new_set[key]
                    inst = old_present[key]
                    meta_json = _meta_to_json(entry["meta_json"])
                    conn.execute(
                        """
                        UPDATE instances
                        SET node_id = ?,
                            root_id = ?,
                            last_seen_run_id = ?,
                            mtime_utc = ?,
                            captured_utc = ?,
                            is_trashed = ?,
                            is_project_internal = ?,
                            project_root = ?,
                            meta_json = ?
                        WHERE instance_id = ?
                        """,
                        (
                            resolved_node_id,
                            root_id,
                            run_id,
                            entry.get("mtime_utc"),
                            entry.get("captured_utc"),
                            int(bool(entry.get("is_trashed", False))),
                            entry["_is_project_internal"],
                            entry["_project_root"],
                            meta_json,
                            inst["instance_id"],
                        ),
                    )

                # New - Old -> upsert PRESENT and log SEEN
                for key in new_keys - old_keys:
                    entry = new_set[key]
                    parent_dir = entry["parent_dir"]
                    filename = _norm_str(entry.get("filename"))
                    remote_id = _norm_str(entry.get("remote_id"))
                    blob_id = int(entry["_blob_id"])
                    meta_json = _meta_to_json(entry["meta_json"])
                    ext = entry.get("ext")
                    is_trashed = int(bool(entry.get("is_trashed", False)))
                    existing_inst = all_by_key.get(key)

                    if existing_inst is not None:
                        instance_id = int(existing_inst["instance_id"])
                        conn.execute(
                            """
                            UPDATE instances
                            SET node_id = ?,
                                root_id = ?,
                                state = 'PRESENT',
                                last_seen_run_id = ?,
                                ext = ?,
                                mtime_utc = ?,
                                captured_utc = ?,
                                is_trashed = ?,
                                is_project_internal = ?,
                                project_root = ?,
                                meta_json = ?
                            WHERE instance_id = ?
                            """,
                            (
                                resolved_node_id,
                                root_id,
                                run_id,
                                ext,
                                entry.get("mtime_utc"),
                                entry.get("captured_utc"),
                                is_trashed,
                                entry["_is_project_internal"],
                                entry["_project_root"],
                                meta_json,
                                instance_id,
                            ),
                        )
                    else:
                        ins_cur = conn.execute(
                            """
                            INSERT INTO instances (
                                blob_id, node_id, root_id, volume_id, remote_id,
                                parent_dir, filename, ext, mtime_utc, captured_utc,
                                is_trashed, is_project_internal, project_root, state,
                                first_seen_run_id, last_seen_run_id, meta_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PRESENT', ?, ?, ?)
                            """,
                            (
                                blob_id,
                                resolved_node_id,
                                root_id,
                                vol_id,
                                remote_id,
                                parent_dir,
                                filename,
                                ext,
                                entry.get("mtime_utc"),
                                entry.get("captured_utc"),
                                is_trashed,
                                entry["_is_project_internal"],
                                entry["_project_root"],
                                run_id,
                                run_id,
                                meta_json,
                            ),
                        )
                        instance_id = int(ins_cur.lastrowid)

                    conn.execute(
                        """
                        INSERT INTO history_events (
                            event_utc, run_id, blob_id, instance_id,
                            node_id, event_type, path, target_path
                        ) VALUES (?, ?, ?, ?, ?, 'SEEN', ?, NULL)
                        """,
                        (
                            now_utc,
                            run_id,
                            blob_id,
                            instance_id,
                            resolved_node_id,
                            _rel_path(parent_dir, filename),
                        ),
                    )
                    result.seen_events += 1

                # Old - New -> mark GONE and log GONE
                # In incremental mode, only explicitly removed remote_ids are marked GONE.
                if is_incremental:
                    gone_keys = [
                        k for k in (old_keys - new_keys)
                        if old_present[k]["remote_id"] in removed_remote_ids
                    ]
                else:
                    gone_keys = list(old_keys - new_keys)

                for key in gone_keys:
                    inst = old_present[key]
                    blob_id = int(inst["blob_id"])
                    instance_id = int(inst["instance_id"])
                    path_str = _rel_path(inst["parent_dir"], inst["filename"])
                    conn.execute(
                        "UPDATE instances SET state = 'GONE' WHERE instance_id = ?",
                        (instance_id,),
                    )
                    conn.execute(
                        """
                        INSERT INTO history_events (
                            event_utc, run_id, blob_id, instance_id,
                            node_id, event_type, path, target_path
                        ) VALUES (?, ?, ?, ?, ?, 'GONE', ?, NULL)
                        """,
                        (
                            now_utc,
                            run_id,
                            blob_id,
                            instance_id,
                            resolved_node_id,
                            path_str,
                        ),
                    )
                    result.touched_blob_ids.add(blob_id)
                    last_gone_path_by_blob[blob_id] = path_str
                    result.gone_events += 1

                # Advance scan_roots & storage_volumes timestamps (never regress on historical)
                effective_scan_utc = snapshot_utc or now_utc
                new_vol_utc = _max_utc_str(vol_row["last_scanned_utc"], effective_scan_utc)
                conn.execute(
                    """
                    UPDATE storage_volumes
                    SET last_host_node_id = ?,
                        last_mount_point = ?,
                        last_scanned_utc = ?
                    WHERE volume_id = ?
                    """,
                    (resolved_node_id, mount_point, new_vol_utc, vol_id),
                )
                conn.execute(
                    "UPDATE scan_roots SET last_scanned_utc = ? WHERE root_id = ?",
                    (effective_scan_utc, root_id),
                )
                result.roots_diffed += 1

        # Stage 4: Active Copy Count Sweep across ALL nodes for touched blob_ids
        final_status = "PARTIAL" if has_partial else "COMPLETED"
        finished_utc = _utc_now()
        with _atomic_root_tx(conn, "atlas_ingest_stage4"):
            for blob_id in sorted(result.touched_blob_ids):
                active_count = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) FROM instances
                        WHERE blob_id = ? AND state = 'PRESENT' AND is_trashed = 0
                        """,
                        (blob_id,),
                    ).fetchone()[0]
                )
                blob_row = conn.execute(
                    "SELECT status FROM blobs WHERE blob_id = ?", (blob_id,)
                ).fetchone()
                if blob_row is None:
                    continue
                current_status = blob_row[0]
                if active_count == 0 and current_status != "ZERO_COPIES":
                    conn.execute(
                        "UPDATE blobs SET status = 'ZERO_COPIES' WHERE blob_id = ?",
                        (blob_id,),
                    )
                    conn.execute(
                        """
                        INSERT INTO history_events (
                            event_utc, run_id, blob_id, instance_id,
                            node_id, event_type, path, target_path
                        ) VALUES (?, ?, ?, NULL, ?, 'ZERO_COPIES', ?, NULL)
                        """,
                        (
                            finished_utc,
                            run_id,
                            blob_id,
                            resolved_node_id,
                            last_gone_path_by_blob.get(blob_id, ""),
                        ),
                    )
                    result.zero_copies_events += 1
                elif active_count > 0 and current_status != "ACTIVE":
                    conn.execute(
                        "UPDATE blobs SET status = 'ACTIVE' WHERE blob_id = ?",
                        (blob_id,),
                    )

            # Bind canonical_origin_id on first successful import if node had none
            if db_origin is None and hdr_origin is not None:
                conn.execute(
                    "UPDATE nodes SET canonical_origin_id = ? WHERE node_id = ?",
                    (hdr_origin, resolved_node_id),
                )

            # Record imported snapshot for replay protection
            primary_vol_id = touched_volume_ids[0] if touched_volume_ids else None
            conn.execute(
                """
                INSERT INTO imported_snapshots (
                    snapshot_sha256, snapshot_uuid, node_id,
                    volume_id, snapshot_utc, imported_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot_sha256,
                    snapshot_uuid,
                    resolved_node_id,
                    primary_vol_id,
                    snapshot_utc or finished_utc,
                    finished_utc,
                ),
            )

            conn.execute(
                """
                UPDATE scan_runs
                SET finished_utc = ?, status = ?, files_seen = ?, bytes_scanned = ?
                WHERE run_id = ?
                """,
                (finished_utc, final_status, result.files_seen, result.bytes_scanned, run_id),
            )
            conn.execute(
                "UPDATE nodes SET last_sync_utc = ? WHERE node_id = ?",
                (finished_utc, resolved_node_id),
            )

        result.status = final_status
        return result

    except Exception:
        failed_utc = _utc_now()
        conn.execute(
            """
            UPDATE scan_runs
            SET finished_utc = ?, status = 'FAILED', files_seen = ?, bytes_scanned = ?
            WHERE run_id = ?
            """,
            (failed_utc, result.files_seen, result.bytes_scanned, run_id),
        )
        conn.commit()
        raise
