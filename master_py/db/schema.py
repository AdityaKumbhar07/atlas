"""Exact 12-table SQLite 3 DDL and indexes from docs/03_LLD.md (verbatim)."""

from __future__ import annotations

import sqlite3

EXPECTED_TABLES: tuple[str, ...] = (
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
)

EXPECTED_INDEXES: tuple[str, ...] = (
    "idx_blobs_sha256_size",
    "idx_blobs_crc32_size",
    "idx_blobs_text_hash",
    "idx_blobs_visual_hash",
    "idx_inst_blob_state",
    "idx_inst_tree",
    "idx_hist_blob",
    "idx_hist_type",
    "idx_actions_plan",
)

SCHEMA_SQL = """-- 1. Registered Nodes (UUIDv4, zero hardcoded node names)
CREATE TABLE nodes (
    node_id         TEXT PRIMARY KEY,
    display_name    TEXT NOT NULL,
    node_class      TEXT NOT NULL CHECK (node_class IN ('CONTROLLABLE', 'SNAPSHOT_ONLY')),
    connector_type  TEXT NOT NULL CHECK (connector_type IN (
                        'LOCAL_FS', 'LAN_AGENT', 'ANDROID_ADB', 'GDRIVE', 'GPHOTOS_TAKEOUT'
                    )),
    config_json     TEXT,
    last_sync_utc   TEXT,
    created_utc     TEXT NOT NULL
);

-- 2. Whitelisted Archive Roots
CREATE TABLE scan_roots (
    root_id          TEXT PRIMARY KEY,
    node_id          TEXT NOT NULL REFERENCES nodes(node_id) ON DELETE CASCADE,
    root_path        TEXT NOT NULL,
    volume_id        TEXT,
    sync_cursor      TEXT,
    is_enabled       INTEGER NOT NULL DEFAULT 1,
    last_scanned_utc TEXT,
    UNIQUE (node_id, root_path)
);

-- 3. Scan Run Ledger
CREATE TABLE scan_runs (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id         TEXT NOT NULL REFERENCES nodes(node_id),
    started_utc     TEXT NOT NULL,
    finished_utc    TEXT,
    status          TEXT NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'PARTIAL', 'FAILED')),
    files_seen      INTEGER NOT NULL DEFAULT 0,
    bytes_scanned   INTEGER NOT NULL DEFAULT 0
);

-- 4. Logical Content Identity ("WHAT a file IS")
CREATE TABLE blobs (
    blob_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL CHECK (kind IN ('BINARY', 'CLOUD_NATIVE', 'EMPTY')),
    byte_size       INTEGER NOT NULL,
    sha256          TEXT,
    md5             TEXT,
    crc32           TEXT,
    native_ref      TEXT UNIQUE,
    tier            INTEGER NOT NULL CHECK (tier IN (1, 2, 3)),
    mime_type       TEXT,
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

-- 5. Physical Placements ("WHERE every copy LIVES")
CREATE TABLE instances (
    instance_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    blob_id           INTEGER NOT NULL REFERENCES blobs(blob_id),
    node_id           TEXT NOT NULL REFERENCES nodes(node_id),
    root_id           TEXT NOT NULL REFERENCES scan_roots(root_id),
    remote_id         TEXT NOT NULL DEFAULT '',
    parent_dir        TEXT NOT NULL,
    filename          TEXT NOT NULL,
    ext               TEXT,
    mtime_utc         TEXT,
    captured_utc      TEXT,
    is_trashed        INTEGER NOT NULL DEFAULT 0,
    state             TEXT NOT NULL CHECK (state IN ('PRESENT', 'GONE', 'QUARANTINED')),
    first_seen_run_id INTEGER NOT NULL REFERENCES scan_runs(run_id),
    last_seen_run_id  INTEGER NOT NULL REFERENCES scan_runs(run_id),
    meta_json         TEXT,
    UNIQUE (node_id, root_id, parent_dir, filename, remote_id, blob_id)
);

CREATE INDEX idx_inst_blob_state ON instances(blob_id, state);
CREATE INDEX idx_inst_tree ON instances(node_id, root_id, parent_dir, filename);

-- 6. Fact-Only History Ledger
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

-- 7. Non-Exact Similarity Pairs (Level 2 & Level 3)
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

-- 8. Copy Policies
CREATE TABLE policies (
    policy_id            TEXT PRIMARY KEY,
    name                 TEXT NOT NULL UNIQUE,
    min_copies           INTEGER NOT NULL DEFAULT 1,
    max_copies           INTEGER NOT NULL DEFAULT 1,
    required_nodes_json  TEXT,
    forbidden_nodes_json TEXT
);

-- 9. General Tags & Organization Targets
CREATE TABLE tags (
    tag_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    target_rel_dir  TEXT,
    policy_id       TEXT REFERENCES policies(policy_id) ON DELETE SET NULL
);

-- 10. Blob-Tag Assignments (User & AI)
CREATE TABLE blob_tags (
    blob_id         INTEGER NOT NULL REFERENCES blobs(blob_id) ON DELETE CASCADE,
    tag_id          INTEGER NOT NULL REFERENCES tags(tag_id) ON DELETE CASCADE,
    source          TEXT NOT NULL CHECK (source IN ('USER', 'AI_SUGGESTED', 'AI_APPROVED')),
    confidence      REAL,
    PRIMARY KEY (blob_id, tag_id)
);

-- 11. Phase 2 Action Plans
CREATE TABLE action_plans (
    plan_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    created_utc     TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN (
                        'DRAFT', 'APPROVED', 'RUNNING', 'COMPLETED', 'PARTIAL', 'ABORTED'
                    ))
);

-- 12. Phase 2 Atomic Action Items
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


def init_schema(conn: sqlite3.Connection) -> None:
    """Execute the verbatim 12-table DDL and indexes on a fresh database.

    If all 12 expected tables are already present, this function is a no-op.
    If only a subset exists, ``SCHEMA_SQL`` runs directly so the caller sees
    the exact SQLite error rather than silently masking partial state.
    """
    existing = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    if set(EXPECTED_TABLES).issubset(existing):
        return
    conn.executescript(SCHEMA_SQL)
