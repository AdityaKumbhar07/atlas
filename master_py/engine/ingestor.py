"""Pure Set-Difference Ingestion Pipeline (Milestone 1.2).

Strictly implements docs/03_LLD.md Section 3:
- Zero move-guessing, zero MODIFIED events.
- Stage 1: Root reachability & volume_id gate + SNAPSHOT_ONLY album collapse.
- Stage 2: Blob resolution & unique Takeout CRC32 upgrade bridge.
- Stage 3: Pure set difference per reachable root in one atomic transaction.
- Stage 4: Active copy count sweep toggling ACTIVE <-> ZERO_COPIES.

Phase 1 lock: purely read-only with respect to filesystems; only reads the
snapshot .jsonl.gz and writes to atlas.db.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from master_py.db.repository import get_node


@dataclass
class IngestResult:
    """Summary metrics returned by ``ingest_snapshot``."""

    run_id: int
    node_id: str
    status: str
    files_seen: int = 0
    bytes_scanned: int = 0
    roots_diffed: int = 0
    roots_skipped_offline: int = 0
    entries_collapsed: int = 0
    seen_events: int = 0
    gone_events: int = 0
    zero_copies_events: int = 0
    takeout_upgrades: int = 0
    touched_blob_ids: set[int] = field(default_factory=set)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm_hex(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip().lower()
    return s if s else None


def _norm_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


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
    p = parent_dir.strip("/")
    return f"{p}/{filename}" if p else filename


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
    parent = _norm_str(entry.get("parent_dir")).strip("/")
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


def _resolve_blob_id(
    conn: sqlite3.Connection,
    entry: dict[str, Any],
    *,
    node_id: str,
    old_empty_by_slot: dict[tuple[str, str, str], int],
    now_utc: str,
    result: IngestResult,
) -> int:
    """Resolve an entry to a ``blobs.blob_id`` per Stage 2 rules."""
    raw_kind = _norm_str(entry.get("kind") or "BINARY").upper()
    byte_size = int(entry.get("byte_size") or 0)
    tier = int(entry.get("tier") or 3)
    sha256 = _norm_hex(entry.get("sha256"))
    md5 = _norm_hex(entry.get("md5"))
    crc32 = _norm_hex(entry.get("crc32"))
    remote_id = _norm_str(entry.get("remote_id"))
    parent_dir = _norm_str(entry.get("parent_dir")).strip("/")
    filename = _norm_str(entry.get("filename"))
    mime_type = entry.get("mime_type")
    first_seen = _norm_str(entry.get("captured_utc")) or now_utc

    # Case 1: byte_size == 0 (BINARY) -> EMPTY (never grouped as duplicates)
    if raw_kind == "EMPTY" or (raw_kind == "BINARY" and byte_size == 0):
        slot = (parent_dir, filename, remote_id)
        existing_empty_id = old_empty_by_slot.get(slot)
        if existing_empty_id is not None:
            return existing_empty_id
        cur = conn.execute(
            """
            INSERT INTO blobs (kind, byte_size, sha256, md5, crc32, tier, mime_type, status, first_seen_utc)
            VALUES ('EMPTY', 0, NULL, NULL, NULL, ?, ?, 'ACTIVE', ?)
            """,
            (tier, mime_type, first_seen),
        )
        return int(cur.lastrowid)

    # Case 2: CLOUD_NATIVE -> match by native_ref
    if raw_kind == "CLOUD_NATIVE":
        native_ref = _norm_str(entry.get("native_ref")) or (
            f"{node_id}:{remote_id}" if remote_id else f"{node_id}:{parent_dir}/{filename}"
        )
        row = conn.execute(
            "SELECT blob_id FROM blobs WHERE native_ref = ?", (native_ref,)
        ).fetchone()
        if row is not None:
            return int(row[0])
        cur = conn.execute(
            """
            INSERT INTO blobs (kind, byte_size, sha256, md5, crc32, native_ref, tier, mime_type, status, first_seen_utc)
            VALUES ('CLOUD_NATIVE', ?, NULL, NULL, NULL, ?, ?, ?, 'ACTIVE', ?)
            """,
            (byte_size, native_ref, tier, mime_type, first_seen),
        )
        return int(cur.lastrowid)

    # Case 3: BINARY with sha256 -> match (sha256, byte_size), else upgrade unique Takeout-only blob
    if sha256 is not None:
        row = conn.execute(
            "SELECT blob_id, md5, crc32 FROM blobs WHERE sha256 = ? AND byte_size = ?",
            (sha256, byte_size),
        ).fetchone()
        if row is not None:
            blob_id = int(row[0])
            if (row[1] is None and md5 is not None) or (row[2] is None and crc32 is not None):
                conn.execute(
                    """
                    UPDATE blobs
                    SET md5 = COALESCE(md5, ?), crc32 = COALESCE(crc32, ?)
                    WHERE blob_id = ?
                    """,
                    (md5, crc32, blob_id),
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
                        tier = CASE WHEN ? < tier THEN ? ELSE tier END,
                        mime_type = COALESCE(mime_type, ?)
                    WHERE blob_id = ?
                    """,
                    (sha256, md5, tier, tier, mime_type, blob_id),
                )
                result.takeout_upgrades += 1
                return blob_id

        cur = conn.execute(
            """
            INSERT INTO blobs (kind, byte_size, sha256, md5, crc32, tier, mime_type, status, first_seen_utc)
            VALUES ('BINARY', ?, ?, ?, ?, ?, ?, 'ACTIVE', ?)
            """,
            (byte_size, sha256, md5, crc32, tier, mime_type, first_seen),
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
        INSERT INTO blobs (kind, byte_size, sha256, md5, crc32, tier, mime_type, status, first_seen_utc)
        VALUES ('BINARY', ?, NULL, ?, ?, ?, ?, 'ACTIVE', ?)
        """,
        (byte_size, md5, crc32, tier, mime_type, first_seen),
    )
    return int(cur.lastrowid)


def ingest_snapshot(
    conn: sqlite3.Connection,
    snapshot_path: str | Path,
    *,
    node_id: str | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> IngestResult:
    """Ingest a ``.jsonl.gz`` snapshot using the Pure Set-Difference Pipeline."""
    header, entry_iter = stream_snapshot(snapshot_path)
    resolved_node_id = node_id or _norm_str(header.get("node_id"))
    if not resolved_node_id:
        raise ValueError("Snapshot header missing node_id and none was supplied.")

    node = get_node(conn, resolved_node_id)
    if node is None:
        raise ValueError(f"Unknown node_id: {resolved_node_id}")
    is_snapshot_only = node["node_class"] == "SNAPSHOT_ONLY"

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

    result = IngestResult(run_id=run_id, node_id=resolved_node_id, status="RUNNING")
    has_partial = False
    last_gone_path_by_blob: dict[int, str] = {}

    try:
        # Registered scan_roots for this node
        registered_rows = conn.execute(
            "SELECT root_id, root_path, volume_id, is_enabled FROM scan_roots WHERE node_id = ?",
            (resolved_node_id,),
        ).fetchall()
        registered_by_id = {row["root_id"]: dict(row) for row in registered_rows}

        roots_checked = header.get("roots_checked") or []
        checked_by_id: dict[str, dict[str, Any]] = {
            _norm_str(r.get("root_id")): r
            for r in roots_checked
            if isinstance(r, dict) and r.get("root_id")
        }

        # Stage 1: Reachability & volume_id gate
        eligible_roots: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        for root_id, db_root in registered_by_id.items():
            if not db_root["is_enabled"]:
                continue
            chk = checked_by_id.get(root_id)
            if chk is None or not bool(chk.get("reachable", False)):
                has_partial = True
                result.roots_skipped_offline += 1
                continue
            stored_vol = db_root.get("volume_id")
            hdr_vol = _norm_str(chk.get("volume_id")) or None
            if stored_vol and hdr_vol and stored_vol != hdr_vol:
                has_partial = True
                result.roots_skipped_offline += 1
                continue
            if stored_vol and hdr_vol is None:
                has_partial = True
                result.roots_skipped_offline += 1
                continue
            eligible_roots[root_id] = (db_root, chk)

        # Group snapshot entries by eligible root_id while streaming
        entries_by_root: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for entry in entry_iter:
            r_id = _norm_str(entry.get("root_id"))
            if r_id in eligible_roots:
                entries_by_root[r_id].append(entry)

        # Stage 2 & Stage 3: Per-root atomic diff
        now_utc = _utc_now()
        for root_idx, (root_id, (db_root, chk)) in enumerate(eligible_roots.items()):
            raw_entries = entries_by_root.get(root_id, [])
            if is_snapshot_only:
                root_entries, collapsed = _collapse_takeout_duplicates(raw_entries)
                result.entries_collapsed += collapsed
            else:
                root_entries = []
                for raw in raw_entries:
                    e = dict(raw)
                    e["meta_json"] = _normalize_meta(e.get("meta_json"))
                    root_entries.append(e)

            with _atomic_root_tx(conn, f"atlas_ingest_root_{root_idx}"):
                # First-time volume_id bind
                hdr_vol = _norm_str(chk.get("volume_id")) or None
                if not db_root.get("volume_id") and hdr_vol is not None:
                    conn.execute(
                        "UPDATE scan_roots SET volume_id = ? WHERE root_id = ?",
                        (hdr_vol, root_id),
                    )

                # Load all existing instances for this (node_id, root_id)
                existing_rows = conn.execute(
                    """
                    SELECT i.instance_id, i.blob_id, i.parent_dir, i.filename, i.remote_id,
                           i.state, b.kind AS blob_kind
                    FROM instances i
                    JOIN blobs b ON b.blob_id = i.blob_id
                    WHERE i.node_id = ? AND i.root_id = ?
                    """,
                    (resolved_node_id, root_id),
                ).fetchall()

                all_by_key: dict[tuple[str, str, str, int], dict[str, Any]] = {}
                old_present: dict[tuple[str, str, str, int], dict[str, Any]] = {}
                old_empty_by_slot: dict[tuple[str, str, str], int] = {}

                for row in existing_rows:
                    key = (
                        row["parent_dir"],
                        row["filename"],
                        row["remote_id"],
                        int(row["blob_id"]),
                    )
                    row_dict = dict(row)
                    all_by_key[key] = row_dict
                    if row["state"] == "PRESENT":
                        old_present[key] = row_dict
                    if row["blob_kind"] == "EMPTY":
                        slot = (row["parent_dir"], row["filename"], row["remote_id"])
                        old_empty_by_slot[slot] = int(row["blob_id"])

                # Stage 2: resolve every entry in this root to a blob_id and build New_Set
                new_set: dict[tuple[str, str, str, int], dict[str, Any]] = {}
                root_total = len(root_entries)
                for idx_e, entry in enumerate(root_entries, start=1):
                    blob_id = _resolve_blob_id(
                        conn,
                        entry,
                        node_id=resolved_node_id,
                        old_empty_by_slot=old_empty_by_slot,
                        now_utc=now_utc,
                        result=result,
                    )
                    parent_dir = _norm_str(entry.get("parent_dir")).strip("/")
                    filename = _norm_str(entry.get("filename"))
                    remote_id = _norm_str(entry.get("remote_id"))
                    key = (parent_dir, filename, remote_id, blob_id)
                    new_set[key] = entry
                    result.files_seen += 1
                    result.bytes_scanned += int(entry.get("byte_size") or 0)
                    result.touched_blob_ids.add(blob_id)
                    if progress_cb is not None and (idx_e % 500 == 0 or idx_e == root_total):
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
                        SET last_seen_run_id = ?,
                            mtime_utc = ?,
                            captured_utc = ?,
                            is_trashed = ?,
                            meta_json = ?
                        WHERE instance_id = ?
                        """,
                        (
                            run_id,
                            entry.get("mtime_utc"),
                            entry.get("captured_utc"),
                            int(bool(entry.get("is_trashed", False))),
                            meta_json,
                            inst["instance_id"],
                        ),
                    )

                # New - Old -> upsert PRESENT and log SEEN
                for key in new_keys - old_keys:
                    parent_dir, filename, remote_id, blob_id = key
                    entry = new_set[key]
                    meta_json = _meta_to_json(entry["meta_json"])
                    ext = entry.get("ext")
                    is_trashed = int(bool(entry.get("is_trashed", False)))
                    existing_inst = all_by_key.get(key)

                    if existing_inst is not None:
                        instance_id = int(existing_inst["instance_id"])
                        conn.execute(
                            """
                            UPDATE instances
                            SET state = 'PRESENT',
                                last_seen_run_id = ?,
                                ext = ?,
                                mtime_utc = ?,
                                captured_utc = ?,
                                is_trashed = ?,
                                meta_json = ?
                            WHERE instance_id = ?
                            """,
                            (
                                run_id,
                                ext,
                                entry.get("mtime_utc"),
                                entry.get("captured_utc"),
                                is_trashed,
                                meta_json,
                                instance_id,
                            ),
                        )
                    else:
                        ins_cur = conn.execute(
                            """
                            INSERT INTO instances (
                                blob_id, node_id, root_id, remote_id, parent_dir, filename,
                                ext, mtime_utc, captured_utc, is_trashed, state,
                                first_seen_run_id, last_seen_run_id, meta_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PRESENT', ?, ?, ?)
                            """,
                            (
                                blob_id,
                                resolved_node_id,
                                root_id,
                                remote_id,
                                parent_dir,
                                filename,
                                ext,
                                entry.get("mtime_utc"),
                                entry.get("captured_utc"),
                                is_trashed,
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
                for key in old_keys - new_keys:
                    parent_dir, filename, _remote_id, blob_id = key
                    inst = old_present[key]
                    instance_id = int(inst["instance_id"])
                    path_str = _rel_path(parent_dir, filename)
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

                conn.execute(
                    "UPDATE scan_roots SET last_scanned_utc = ? WHERE root_id = ?",
                    (now_utc, root_id),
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
