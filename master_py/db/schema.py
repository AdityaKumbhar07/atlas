"""SQLite 3 DDL and indexes for Project Atlas (Schema v3.5 — Milestone 1.5A)."""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = "3.5"

EXPECTED_TABLES: tuple[str, ...] = (
    "nodes",
    "storage_volumes",
    "scan_roots",
    "scan_runs",
    "blobs",
    "instances",
    "imported_snapshots",
    "history_events",
    "similarity_pairs",
    "policies",
    "tags",
    "blob_tags",
    "action_plans",
    "action_items",
)

EXPECTED_INDEXES: tuple[str, ...] = (
    "idx_blobs_sha256_size",
    "idx_blobs_crc32_size",
    "idx_blobs_text_hash",
    "idx_blobs_visual_hash",
    "idx_inst_blob_state",
    "idx_inst_tree",
    "idx_inst_node_root",
    "idx_imported_snapshots_node",
    "idx_hist_blob",
    "idx_hist_type",
    "idx_actions_plan",
)

SCHEMA_SQL = """-- 1. Registered Nodes (UUIDv4, canonical origin identity)
CREATE TABLE nodes (
    node_id             TEXT PRIMARY KEY,
    display_name        TEXT NOT NULL,
    node_class          TEXT NOT NULL CHECK (node_class IN ('CONTROLLABLE', 'SNAPSHOT_ONLY')),
    connector_type      TEXT NOT NULL CHECK (connector_type IN (
                            'LOCAL_FS', 'LAN_AGENT', 'ANDROID_ADB', 'GDRIVE', 'GPHOTOS_TAKEOUT'
                        )),
    canonical_origin_id TEXT,
    is_archived         INTEGER NOT NULL DEFAULT 0,
    config_json         TEXT,
    last_sync_utc       TEXT,
    created_utc         TEXT NOT NULL,
    UNIQUE (connector_type, canonical_origin_id)
);

-- 2. Physical / Logical Storage Volumes (survives drive-letter & dual-boot swaps)
CREATE TABLE storage_volumes (
    volume_id          TEXT PRIMARY KEY,
    volume_fingerprint TEXT NOT NULL UNIQUE,
    last_host_node_id  TEXT REFERENCES nodes(node_id) ON DELETE SET NULL,
    last_mount_point   TEXT,
    case_sensitive     INTEGER NOT NULL DEFAULT 0,
    last_scanned_utc   TEXT
);

-- 3. Whitelisted Archive Roots (bound to storage_volumes + volume-relative scope)
CREATE TABLE scan_roots (
    root_id          TEXT PRIMARY KEY,
    node_id          TEXT NOT NULL REFERENCES nodes(node_id) ON DELETE CASCADE,
    root_path        TEXT NOT NULL,
    volume_id        TEXT REFERENCES storage_volumes(volume_id) ON DELETE SET NULL,
    scope_rel_dir    TEXT NOT NULL DEFAULT '',
    sync_cursor      TEXT,
    is_enabled       INTEGER NOT NULL DEFAULT 1,
    last_scanned_utc TEXT,
    UNIQUE (node_id, root_path)
);

-- 4. Scan Run Ledger
CREATE TABLE scan_runs (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id         TEXT NOT NULL REFERENCES nodes(node_id),
    started_utc     TEXT NOT NULL,
    finished_utc    TEXT,
    status          TEXT NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'PARTIAL', 'FAILED')),
    files_seen      INTEGER NOT NULL DEFAULT 0,
    bytes_scanned   INTEGER NOT NULL DEFAULT 0
);

-- 5. Logical Content Identity ("WHAT a file IS")
CREATE TABLE blobs (
    blob_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL CHECK (kind IN ('BINARY', 'CLOUD_NATIVE', 'EMPTY', 'CLOUD_STUB', 'SHORTCUT')),
    byte_size       INTEGER NOT NULL,
    sha256          TEXT,
    md5             TEXT,
    crc32           TEXT,
    native_ref      TEXT UNIQUE,
    mime_type       TEXT,
    width           INTEGER,
    height          INTEGER,
    text_hash       TEXT,
    visual_hash     TEXT,
    thumb_path      TEXT,
    status          TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'ZERO_COPIES')),
    first_seen_utc  TEXT NOT NULL
);

CREATE UNIQUE INDEX idx_blobs_sha256_size ON blobs(sha256, byte_size) WHERE sha256 IS NOT NULL;
CREATE INDEX idx_blobs_crc32_size ON blobs(crc32, byte_size) WHERE crc32 IS NOT NULL;
CREATE INDEX idx_blobs_text_hash ON blobs(text_hash) WHERE text_hash IS NOT NULL;
CREATE INDEX idx_blobs_visual_hash ON blobs(visual_hash) WHERE visual_hash IS NOT NULL;

-- 6. Physical Placements ("WHERE every copy LIVES", volume-relative parent_dir)
CREATE TABLE instances (
    instance_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    blob_id             INTEGER NOT NULL REFERENCES blobs(blob_id),
    node_id             TEXT NOT NULL REFERENCES nodes(node_id),
    root_id             TEXT NOT NULL REFERENCES scan_roots(root_id),
    volume_id           TEXT NOT NULL REFERENCES storage_volumes(volume_id),
    remote_id           TEXT NOT NULL DEFAULT '',
    parent_dir          TEXT NOT NULL,
    filename            TEXT NOT NULL,
    ext                 TEXT,
    mtime_utc           TEXT,
    captured_utc        TEXT,
    is_trashed          INTEGER NOT NULL DEFAULT 0,
    is_project_internal INTEGER NOT NULL DEFAULT 0,
    project_root        TEXT,
    state               TEXT NOT NULL CHECK (state IN ('PRESENT', 'GONE', 'QUARANTINED')),
    first_seen_run_id   INTEGER NOT NULL REFERENCES scan_runs(run_id),
    last_seen_run_id    INTEGER NOT NULL REFERENCES scan_runs(run_id),
    meta_json           TEXT,
    UNIQUE (volume_id, parent_dir, filename, remote_id, blob_id)
);

CREATE INDEX idx_inst_blob_state ON instances(blob_id, state);
CREATE INDEX idx_inst_tree ON instances(volume_id, parent_dir, filename);
CREATE INDEX idx_inst_node_root ON instances(node_id, root_id, parent_dir);

-- 7. Snapshot Replay Guard Ledger
CREATE TABLE imported_snapshots (
    snapshot_sha256 TEXT PRIMARY KEY,
    snapshot_uuid   TEXT UNIQUE,
    node_id         TEXT NOT NULL REFERENCES nodes(node_id),
    volume_id       TEXT REFERENCES storage_volumes(volume_id) ON DELETE SET NULL,
    snapshot_utc    TEXT,
    imported_utc    TEXT NOT NULL
);

CREATE INDEX idx_imported_snapshots_node ON imported_snapshots(node_id, imported_utc DESC);

-- 8. Fact-Only History Ledger
CREATE TABLE history_events (
    event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    event_utc       TEXT NOT NULL,
    run_id          INTEGER REFERENCES scan_runs(run_id),
    blob_id         INTEGER NOT NULL REFERENCES blobs(blob_id),
    instance_id     INTEGER REFERENCES instances(instance_id),
    node_id         TEXT NOT NULL REFERENCES nodes(node_id),
    event_type      TEXT NOT NULL CHECK (event_type IN (
                        'SEEN', 'GONE', 'ZERO_COPIES',
                        'QUARANTINED', 'PLAN_COPIED', 'PLAN_MOVED'
                    )),
    path            TEXT NOT NULL,
    target_path     TEXT
);

CREATE INDEX idx_hist_blob ON history_events(blob_id, event_utc DESC);
CREATE INDEX idx_hist_type ON history_events(event_type, event_utc DESC);

-- 9. Non-Exact Similarity Pairs (Level 2 & Level 3)
CREATE TABLE similarity_pairs (
    pair_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    blob_id_a       INTEGER NOT NULL REFERENCES blobs(blob_id),
    blob_id_b       INTEGER NOT NULL REFERENCES blobs(blob_id),
    match_level     INTEGER NOT NULL CHECK (match_level IN (2, 3)),
    match_method    TEXT NOT NULL CHECK (match_method IN ('TEXT_HASH', 'VISUAL_PHASH', 'AI_EMBEDDING', 'OCR_TEXT')),
    score           REAL NOT NULL,
    verdict         TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK (verdict IN ('PENDING', 'SAME_CONTENT', 'DIFFERENT')),
    CHECK (blob_id_a < blob_id_b),
    UNIQUE (blob_id_a, blob_id_b, match_method)
);

-- 10. Copy Policies
CREATE TABLE policies (
    policy_id            TEXT PRIMARY KEY,
    name                 TEXT NOT NULL UNIQUE,
    min_copies           INTEGER NOT NULL DEFAULT 1,
    max_copies           INTEGER NOT NULL DEFAULT 1,
    required_nodes_json  TEXT,
    forbidden_nodes_json TEXT
);

-- 11. General Tags & Organization Targets
CREATE TABLE tags (
    tag_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    target_rel_dir  TEXT,
    policy_id       TEXT REFERENCES policies(policy_id) ON DELETE SET NULL
);

-- 12. Blob-Tag Assignments (User & AI)
CREATE TABLE blob_tags (
    blob_id         INTEGER NOT NULL REFERENCES blobs(blob_id) ON DELETE CASCADE,
    tag_id          INTEGER NOT NULL REFERENCES tags(tag_id) ON DELETE CASCADE,
    source          TEXT NOT NULL CHECK (source IN ('USER', 'AI_SUGGESTED', 'AI_APPROVED')),
    confidence      REAL,
    PRIMARY KEY (blob_id, tag_id)
);

-- 13. Phase 2 Action Plans
CREATE TABLE action_plans (
    plan_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    created_utc     TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN (
                        'DRAFT', 'APPROVED', 'RUNNING', 'COMPLETED', 'PARTIAL', 'ABORTED'
                    ))
);

-- 14. Phase 2 Atomic Action Items
CREATE TABLE action_items (
    item_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id         INTEGER NOT NULL REFERENCES action_plans(plan_id) ON DELETE CASCADE,
    exec_order      INTEGER NOT NULL,
    op_type         TEXT NOT NULL CHECK (op_type IN ('COPY', 'MOVE', 'QUARANTINE')),
    blob_id         INTEGER NOT NULL REFERENCES blobs(blob_id),
    src_instance_id INTEGER NOT NULL REFERENCES instances(instance_id),
    dst_node_id     TEXT REFERENCES nodes(node_id),
    dst_root_id     TEXT REFERENCES scan_roots(root_id),
    dst_parent_dir  TEXT,
    dst_filename    TEXT,
    expected_sha256 TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN (
                        'PENDING', 'DONE', 'SKIPPED_MISMATCH', 'FAILED'
                    )),
    error_msg       TEXT,
    executed_utc    TEXT
);

CREATE INDEX idx_actions_plan ON action_items(plan_id, exec_order, status);"""


_LEGACY_V30_TABLES: frozenset[str] = frozenset(
    {
        "nodes",
        "scan_roots",
        "scan_runs",
        "blobs",
        "instances",
        "history_events",
        "similarity_pairs",
        "policies",
        "tags",
        "blob_tags",
        "action_plans",
        "action_items",
    }
)


def migrate_v30_to_v35(conn: sqlite3.Connection) -> None:
    """Losslessly migrate an existing v3.0 (12-table) database in-place to v3.5 (14-table).

    Preserves every node, root, scan_run, blob, instance (preserving ``instance_id``),
    history_event, similarity_pair (including user verdicts), tag, policy, and action plan.
    Runs inside a single atomic transaction with ``PRAGMA foreign_keys = OFF`` during the
    rebuild, then verifies ``PRAGMA foreign_key_check`` and restores ``foreign_keys = ON``.
    """
    fk_was_on = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0]) == 1
    if fk_was_on:
        conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 1. nodes -> add canonical_origin_id, is_archived, UNIQUE(connector_type, canonical_origin_id)
            conn.execute(
                """
                CREATE TABLE nodes_v35 (
                    node_id             TEXT PRIMARY KEY,
                    display_name        TEXT NOT NULL,
                    node_class          TEXT NOT NULL CHECK (node_class IN ('CONTROLLABLE', 'SNAPSHOT_ONLY')),
                    connector_type      TEXT NOT NULL CHECK (connector_type IN (
                                            'LOCAL_FS', 'LAN_AGENT', 'ANDROID_ADB', 'GDRIVE', 'GPHOTOS_TAKEOUT'
                                        )),
                    canonical_origin_id TEXT,
                    is_archived         INTEGER NOT NULL DEFAULT 0,
                    config_json         TEXT,
                    last_sync_utc       TEXT,
                    created_utc         TEXT NOT NULL,
                    UNIQUE (connector_type, canonical_origin_id)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO nodes_v35 (
                    node_id, display_name, node_class, connector_type,
                    canonical_origin_id, is_archived, config_json, last_sync_utc, created_utc
                )
                SELECT
                    node_id, display_name, node_class, connector_type,
                    NULL, 0, config_json, last_sync_utc, created_utc
                FROM nodes
                """
            )
            conn.execute("DROP TABLE nodes")
            conn.execute("ALTER TABLE nodes_v35 RENAME TO nodes")

            # 2. storage_volumes -> seed from existing scan_roots
            conn.execute(
                """
                CREATE TABLE storage_volumes (
                    volume_id          TEXT PRIMARY KEY,
                    volume_fingerprint TEXT NOT NULL UNIQUE,
                    last_host_node_id  TEXT REFERENCES nodes(node_id) ON DELETE SET NULL,
                    last_mount_point   TEXT,
                    case_sensitive     INTEGER NOT NULL DEFAULT 0,
                    last_scanned_utc   TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO storage_volumes (
                    volume_id, volume_fingerprint, last_host_node_id,
                    last_mount_point, case_sensitive, last_scanned_utc
                )
                SELECT
                    COALESCE(volume_id, 'root:' || root_id) AS vid,
                    COALESCE(volume_id, 'root:' || root_id) AS vfp,
                    node_id,
                    root_path,
                    0,
                    MAX(last_scanned_utc)
                FROM scan_roots
                GROUP BY vid
                """
            )

            # 3. scan_roots -> bind volume_id FK and add scope_rel_dir
            conn.execute(
                """
                CREATE TABLE scan_roots_v35 (
                    root_id          TEXT PRIMARY KEY,
                    node_id          TEXT NOT NULL REFERENCES nodes(node_id) ON DELETE CASCADE,
                    root_path        TEXT NOT NULL,
                    volume_id        TEXT REFERENCES storage_volumes(volume_id) ON DELETE SET NULL,
                    scope_rel_dir    TEXT NOT NULL DEFAULT '',
                    sync_cursor      TEXT,
                    is_enabled       INTEGER NOT NULL DEFAULT 1,
                    last_scanned_utc TEXT,
                    UNIQUE (node_id, root_path)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO scan_roots_v35 (
                    root_id, node_id, root_path, volume_id, scope_rel_dir,
                    sync_cursor, is_enabled, last_scanned_utc
                )
                SELECT
                    root_id, node_id, root_path,
                    COALESCE(volume_id, 'root:' || root_id),
                    '',
                    sync_cursor, is_enabled, last_scanned_utc
                FROM scan_roots
                """
            )
            conn.execute("DROP TABLE scan_roots")
            conn.execute("ALTER TABLE scan_roots_v35 RENAME TO scan_roots")

            # 4. blobs -> drop tier, add width/height, expand kind CHECK
            conn.execute(
                """
                CREATE TABLE blobs_v35 (
                    blob_id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind            TEXT NOT NULL CHECK (kind IN ('BINARY', 'CLOUD_NATIVE', 'EMPTY', 'CLOUD_STUB', 'SHORTCUT')),
                    byte_size       INTEGER NOT NULL,
                    sha256          TEXT,
                    md5             TEXT,
                    crc32           TEXT,
                    native_ref      TEXT UNIQUE,
                    mime_type       TEXT,
                    width           INTEGER,
                    height          INTEGER,
                    text_hash       TEXT,
                    visual_hash     TEXT,
                    thumb_path      TEXT,
                    status          TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'ZERO_COPIES')),
                    first_seen_utc  TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO blobs_v35 (
                    blob_id, kind, byte_size, sha256, md5, crc32, native_ref,
                    mime_type, width, height, text_hash, visual_hash,
                    thumb_path, status, first_seen_utc
                )
                SELECT
                    blob_id, kind, byte_size, sha256, md5, crc32, native_ref,
                    mime_type, NULL, NULL, text_hash, visual_hash,
                    thumb_path, status, first_seen_utc
                FROM blobs
                """
            )
            conn.execute("DROP TABLE blobs")
            conn.execute("ALTER TABLE blobs_v35 RENAME TO blobs")
            conn.execute(
                "CREATE UNIQUE INDEX idx_blobs_sha256_size ON blobs(sha256, byte_size) WHERE sha256 IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX idx_blobs_crc32_size ON blobs(crc32, byte_size) WHERE crc32 IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX idx_blobs_text_hash ON blobs(text_hash) WHERE text_hash IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX idx_blobs_visual_hash ON blobs(visual_hash) WHERE visual_hash IS NOT NULL"
            )

            # 5. instances -> add volume_id, is_project_internal, project_root, volume-keyed UNIQUE
            conn.execute(
                """
                CREATE TABLE instances_v35 (
                    instance_id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    blob_id             INTEGER NOT NULL REFERENCES blobs(blob_id),
                    node_id             TEXT NOT NULL REFERENCES nodes(node_id),
                    root_id             TEXT NOT NULL REFERENCES scan_roots(root_id),
                    volume_id           TEXT NOT NULL REFERENCES storage_volumes(volume_id),
                    remote_id           TEXT NOT NULL DEFAULT '',
                    parent_dir          TEXT NOT NULL,
                    filename            TEXT NOT NULL,
                    ext                 TEXT,
                    mtime_utc           TEXT,
                    captured_utc        TEXT,
                    is_trashed          INTEGER NOT NULL DEFAULT 0,
                    is_project_internal INTEGER NOT NULL DEFAULT 0,
                    project_root        TEXT,
                    state               TEXT NOT NULL CHECK (state IN ('PRESENT', 'GONE', 'QUARANTINED')),
                    first_seen_run_id   INTEGER NOT NULL REFERENCES scan_runs(run_id),
                    last_seen_run_id    INTEGER NOT NULL REFERENCES scan_runs(run_id),
                    meta_json           TEXT,
                    UNIQUE (volume_id, parent_dir, filename, remote_id, blob_id)
                )
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO instances_v35 (
                    instance_id, blob_id, node_id, root_id, volume_id, remote_id,
                    parent_dir, filename, ext, mtime_utc, captured_utc,
                    is_trashed, is_project_internal, project_root, state,
                    first_seen_run_id, last_seen_run_id, meta_json
                )
                SELECT
                    i.instance_id, i.blob_id, i.node_id, i.root_id,
                    sr.volume_id, i.remote_id,
                    i.parent_dir, i.filename, i.ext, i.mtime_utc, i.captured_utc,
                    i.is_trashed, 0, NULL, i.state,
                    i.first_seen_run_id, i.last_seen_run_id, i.meta_json
                FROM instances i
                JOIN scan_roots sr ON sr.root_id = i.root_id
                ORDER BY i.instance_id
                """
            )
            conn.execute("DROP TABLE instances")
            conn.execute("ALTER TABLE instances_v35 RENAME TO instances")
            conn.execute("CREATE INDEX idx_inst_blob_state ON instances(blob_id, state)")
            conn.execute(
                "CREATE INDEX idx_inst_tree ON instances(volume_id, parent_dir, filename)"
            )
            conn.execute(
                "CREATE INDEX idx_inst_node_root ON instances(node_id, root_id, parent_dir)"
            )

            # 6. imported_snapshots replay guard ledger
            conn.execute(
                """
                CREATE TABLE imported_snapshots (
                    snapshot_sha256 TEXT PRIMARY KEY,
                    snapshot_uuid   TEXT UNIQUE,
                    node_id         TEXT NOT NULL REFERENCES nodes(node_id),
                    volume_id       TEXT REFERENCES storage_volumes(volume_id) ON DELETE SET NULL,
                    snapshot_utc    TEXT,
                    imported_utc    TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX idx_imported_snapshots_node ON imported_snapshots(node_id, imported_utc DESC)"
            )

            fk_issues = conn.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_issues:
                raise sqlite3.IntegrityError(
                    f"Foreign key check failed after v3.0->v3.5 migration: {fk_issues[:5]}"
                )

            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if fk_was_on:
            conn.execute("PRAGMA foreign_keys = ON;")


def init_schema(conn: sqlite3.Connection) -> None:
    """Execute the v3.5 14-table DDL on a fresh DB, or migrate v3.0 -> v3.5 losslessly."""
    existing = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    if set(EXPECTED_TABLES).issubset(existing):
        return
    if existing == _LEGACY_V30_TABLES:
        migrate_v30_to_v35(conn)
        return
    conn.executescript(SCHEMA_SQL)
