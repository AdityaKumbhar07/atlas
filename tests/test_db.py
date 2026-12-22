"""Tests for Project Atlas SQLite 3 database layer (Milestone 1.1)."""

from __future__ import annotations

import sqlite3
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from master_py.db import (
    EXPECTED_INDEXES,
    EXPECTED_TABLES,
    create_blob,
    create_history_event,
    create_imported_snapshot,
    create_instance,
    create_node,
    create_policy,
    create_scan_root,
    create_scan_run,
    create_similarity_pair,
    create_storage_volume,
    create_tag,
    delete_blob,
    delete_history_event,
    delete_imported_snapshot,
    delete_instance,
    delete_node,
    delete_policy,
    delete_scan_root,
    delete_scan_run,
    delete_similarity_pair,
    delete_storage_volume,
    delete_tag,
    get_blob,
    get_blob_by_native_ref,
    get_blob_by_sha256_size,
    get_connection,
    get_history_event,
    get_imported_snapshot,
    get_instance,
    get_node,
    get_policy,
    get_policy_by_name,
    get_scan_root,
    get_scan_run,
    get_similarity_pair,
    get_storage_volume,
    get_tag,
    get_tag_by_name,
    init_db,
    init_schema,
    list_blobs,
    list_history_events,
    list_imported_snapshots,
    list_instances,
    list_nodes,
    list_policies,
    list_scan_roots,
    list_scan_runs,
    list_similarity_pairs,
    list_storage_volumes,
    list_tags,
    update_blob,
    update_history_event,
    update_instance,
    update_node,
    update_policy,
    update_scan_root,
    update_scan_run,
    update_similarity_pair,
    update_storage_volume,
    update_tag,
)

EXPECTED_COLUMNS: dict[str, tuple[str, ...]] = {
    "nodes": (
        "node_id",
        "display_name",
        "node_class",
        "connector_type",
        "canonical_origin_id",
        "is_archived",
        "config_json",
        "last_sync_utc",
        "created_utc",
    ),
    "storage_volumes": (
        "volume_id",
        "volume_fingerprint",
        "last_host_node_id",
        "last_mount_point",
        "case_sensitive",
        "last_scanned_utc",
    ),
    "scan_roots": (
        "root_id",
        "node_id",
        "root_path",
        "volume_id",
        "scope_rel_dir",
        "sync_cursor",
        "is_enabled",
        "last_scanned_utc",
    ),
    "scan_runs": (
        "run_id",
        "node_id",
        "started_utc",
        "finished_utc",
        "status",
        "files_seen",
        "bytes_scanned",
    ),
    "blobs": (
        "blob_id",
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
    ),
    "instances": (
        "instance_id",
        "blob_id",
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
        "first_seen_run_id",
        "last_seen_run_id",
        "meta_json",
    ),
    "imported_snapshots": (
        "snapshot_sha256",
        "snapshot_uuid",
        "node_id",
        "volume_id",
        "snapshot_utc",
        "imported_utc",
    ),
    "history_events": (
        "event_id",
        "event_utc",
        "run_id",
        "blob_id",
        "instance_id",
        "node_id",
        "event_type",
        "path",
        "target_path",
    ),
    "similarity_pairs": (
        "pair_id",
        "blob_id_a",
        "blob_id_b",
        "match_level",
        "match_method",
        "score",
        "verdict",
    ),
    "policies": (
        "policy_id",
        "name",
        "min_copies",
        "max_copies",
        "required_nodes_json",
        "forbidden_nodes_json",
    ),
    "tags": (
        "tag_id",
        "name",
        "target_rel_dir",
        "policy_id",
    ),
    "blob_tags": (
        "blob_id",
        "tag_id",
        "source",
        "confidence",
    ),
    "action_plans": (
        "plan_id",
        "name",
        "created_utc",
        "status",
    ),
    "action_items": (
        "item_id",
        "plan_id",
        "exec_order",
        "op_type",
        "blob_id",
        "src_instance_id",
        "dst_node_id",
        "dst_root_id",
        "dst_parent_dir",
        "dst_filename",
        "expected_sha256",
        "status",
        "error_msg",
        "executed_utc",
    ),
}


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "nested" / "atlas_test.db"


@pytest.fixture()
def conn(db_path: Path) -> sqlite3.Connection:
    connection = init_db(db_path)
    try:
        yield connection
    finally:
        connection.close()


def _assert_uuid4(value: str) -> None:
    parsed = uuid.UUID(value)
    assert parsed.version == 4
    assert str(parsed) == value


def test_schema_has_exact_14_tables_columns_and_indexes(conn: sqlite3.Connection) -> None:
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    assert tables == set(EXPECTED_TABLES)
    assert len(tables) == 14

    for table, expected_cols in EXPECTED_COLUMNS.items():
        actual_cols = tuple(
            row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        )
        assert actual_cols == expected_cols, f"Column mismatch on table {table}"

    indexes = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    assert set(EXPECTED_INDEXES).issubset(indexes)


def test_init_schema_is_idempotent(conn: sqlite3.Connection) -> None:
    init_schema(conn)
    count = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchone()[0]
    assert count == 14


def test_pragmas_enforced_on_every_connection(db_path: Path) -> None:
    for _ in range(2):
        c = get_connection(db_path)
        try:
            assert c.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
            assert c.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
            assert c.execute("PRAGMA synchronous;").fetchone()[0] == 1  # NORMAL
            assert c.execute("PRAGMA temp_store;").fetchone()[0] == 2  # MEMORY
        finally:
            c.close()


def test_foreign_key_enforcement_and_cascade(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        create_scan_root(conn, "nonexistent-node-id", "/data/archive")

    node = create_node(conn, "Node Alpha", "CONTROLLABLE", "LOCAL_FS")
    root = create_scan_root(conn, node["node_id"], "/data/archive")
    assert get_scan_root(conn, root["root_id"]) is not None

    assert delete_node(conn, node["node_id"]) is True
    assert get_scan_root(conn, root["root_id"]) is None


def test_similarity_pairs_check_constraint(conn: sqlite3.Connection) -> None:
    b1 = create_blob(conn, "BINARY", 100, sha256="a" * 64)
    b2 = create_blob(conn, "BINARY", 200, sha256="b" * 64)
    low, high = sorted((b1["blob_id"], b2["blob_id"]))

    with pytest.raises(sqlite3.IntegrityError):
        create_similarity_pair(conn, high, low, 2, "VISUAL_PHASH", 0.95)

    with pytest.raises(sqlite3.IntegrityError):
        create_similarity_pair(conn, low, low, 2, "VISUAL_PHASH", 1.0)

    pair = create_similarity_pair(conn, low, high, 2, "VISUAL_PHASH", 0.92)
    assert pair["blob_id_a"] == low
    assert pair["blob_id_b"] == high
    assert pair["verdict"] == "PENDING"

    with pytest.raises(sqlite3.IntegrityError):
        create_similarity_pair(conn, low, high, 2, "VISUAL_PHASH", 0.99)

    updated = update_similarity_pair(conn, pair["pair_id"], verdict="SAME_CONTENT", score=0.98)
    assert updated is not None
    assert updated["verdict"] == "SAME_CONTENT"
    assert updated["score"] == pytest.approx(0.98)
    assert len(list_similarity_pairs(conn, blob_id=high, verdict="SAME_CONTENT")) == 1
    assert delete_similarity_pair(conn, pair["pair_id"]) is True
    assert get_similarity_pair(conn, pair["pair_id"]) is None


def test_nodes_crud(conn: sqlite3.Connection) -> None:
    n1 = create_node(
        conn,
        "Workstation Node",
        "CONTROLLABLE",
        "LOCAL_FS",
        config_json='{"timeout": 30}',
    )
    n2 = create_node(conn, "Cloud Snapshot", "SNAPSHOT_ONLY", "GPHOTOS_TAKEOUT")
    _assert_uuid4(n1["node_id"])
    _assert_uuid4(n2["node_id"])
    assert n1["node_id"] != n2["node_id"]

    assert get_node(conn, n1["node_id"]) == n1
    assert len(list_nodes(conn)) == 2
    assert [n["node_id"] for n in list_nodes(conn, node_class="SNAPSHOT_ONLY")] == [
        n2["node_id"]
    ]
    assert [n["node_id"] for n in list_nodes(conn, connector_type="LOCAL_FS")] == [
        n1["node_id"]
    ]

    updated = update_node(
        conn, n1["node_id"], display_name="Renamed Node", last_sync_utc="2026-12-21T00:00:00+00:00"
    )
    assert updated is not None
    assert updated["display_name"] == "Renamed Node"
    assert updated["last_sync_utc"] == "2026-12-21T00:00:00+00:00"

    with pytest.raises(ValueError):
        update_node(conn, n1["node_id"], unknown_col="bad")

    with pytest.raises(sqlite3.IntegrityError):
        create_node(conn, "Bad Node", "INVALID_CLASS", "LOCAL_FS")

    assert delete_node(conn, n2["node_id"]) is True
    assert delete_node(conn, n2["node_id"]) is False
    assert get_node(conn, n2["node_id"]) is None


def test_scan_roots_crud(conn: sqlite3.Connection) -> None:
    node = create_node(conn, "Storage Node", "CONTROLLABLE", "LAN_AGENT")
    vol = create_storage_volume(conn, "FP-VOL-1", volume_id="VOL-1", last_host_node_id=node["node_id"])
    r1 = create_scan_root(conn, node["node_id"], "D:\\archive", volume_id=vol["volume_id"], scope_rel_dir="archive")
    r2 = create_scan_root(conn, node["node_id"], "E:\\media", is_enabled=0)
    _assert_uuid4(r1["root_id"])
    _assert_uuid4(r2["root_id"])

    assert get_scan_root(conn, r1["root_id"]) == r1
    assert len(list_scan_roots(conn, node_id=node["node_id"])) == 2
    assert [r["root_id"] for r in list_scan_roots(conn, enabled_only=True)] == [
        r1["root_id"]
    ]

    with pytest.raises(sqlite3.IntegrityError):
        create_scan_root(conn, node["node_id"], "D:\\archive")

    updated = update_scan_root(conn, r2["root_id"], is_enabled=1, sync_cursor="cur-42")
    assert updated is not None
    assert updated["is_enabled"] == 1
    assert updated["sync_cursor"] == "cur-42"
    assert len(list_scan_roots(conn, enabled_only=True)) == 2

    assert delete_scan_root(conn, r1["root_id"]) is True
    assert get_scan_root(conn, r1["root_id"]) is None


def test_remaining_repository_crud(conn: sqlite3.Connection) -> None:
    node = create_node(conn, "Primary Node", "CONTROLLABLE", "LOCAL_FS")
    vol = create_storage_volume(conn, "FP-PRIMARY", volume_id="VOL-P", last_host_node_id=node["node_id"])
    root = create_scan_root(conn, node["node_id"], "C:\\files", volume_id=vol["volume_id"])

    # scan_runs
    run = create_scan_run(conn, node["node_id"])
    assert get_scan_run(conn, run["run_id"]) == run
    run = update_scan_run(
        conn,
        run["run_id"],
        status="COMPLETED",
        finished_utc="2026-12-21T12:00:00+00:00",
        files_seen=10,
        bytes_scanned=2048,
    )
    assert run is not None and run["status"] == "COMPLETED"
    assert len(list_scan_runs(conn, node_id=node["node_id"], status="COMPLETED")) == 1

    # blobs
    b_bin = create_blob(conn, "BINARY", 1024, sha256="1" * 64, crc32="deadbeef", width=1920, height=1080)
    b_nat = create_blob(conn, "CLOUD_NATIVE", 0, native_ref="gdrive:doc123")
    b_empty = create_blob(conn, "EMPTY", 0)
    b_stub = create_blob(conn, "CLOUD_STUB", 4096, native_ref="onedrive:stub1")
    b_short = create_blob(conn, "SHORTCUT", 128, native_ref="lnk:short1")
    assert get_blob_by_sha256_size(conn, "1" * 64, 1024)["blob_id"] == b_bin["blob_id"]
    assert get_blob_by_native_ref(conn, "gdrive:doc123")["blob_id"] == b_nat["blob_id"]
    assert b_bin["width"] == 1920 and b_bin["height"] == 1080
    assert len(list_blobs(conn, crc32="deadbeef", byte_size=1024)) == 1
    b_bin = update_blob(conn, b_bin["blob_id"], status="ZERO_COPIES", mime_type="image/jpeg")
    assert b_bin is not None and b_bin["status"] == "ZERO_COPIES"

    # imported_snapshots
    imp = create_imported_snapshot(
        conn,
        "f" * 64,
        node["node_id"],
        snapshot_uuid="snap-uuid-1",
        volume_id=vol["volume_id"],
        snapshot_utc="2026-12-21T12:00:00Z",
    )
    assert get_imported_snapshot(conn, "f" * 64) == imp
    assert len(list_imported_snapshots(conn, node_id=node["node_id"])) == 1
    assert delete_imported_snapshot(conn, "f" * 64) is True

    # storage_volumes CRUD
    assert get_storage_volume(conn, vol["volume_id"]) == vol
    assert len(list_storage_volumes(conn, last_host_node_id=node["node_id"])) == 1
    vol = update_storage_volume(conn, vol["volume_id"], last_mount_point="D:\\")
    assert vol is not None and vol["last_mount_point"] == "D:\\"

    # instances
    inst = create_instance(
        conn,
        b_bin["blob_id"],
        node["node_id"],
        root["root_id"],
        "photos/2026",
        "img.jpg",
        "PRESENT",
        run["run_id"],
        run["run_id"],
        volume_id=vol["volume_id"],
        ext=".jpg",
    )
    assert get_instance(conn, inst["instance_id"]) == inst
    assert len(list_instances(conn, blob_id=b_bin["blob_id"], state="PRESENT")) == 1
    inst = update_instance(conn, inst["instance_id"], state="GONE", is_trashed=1)
    assert inst is not None and inst["state"] == "GONE" and inst["is_trashed"] == 1

    # history_events
    ev = create_history_event(
        conn,
        b_bin["blob_id"],
        node["node_id"],
        "SEEN",
        "photos/2026/img.jpg",
        run_id=run["run_id"],
        instance_id=inst["instance_id"],
    )
    assert get_history_event(conn, ev["event_id"]) == ev
    assert len(list_history_events(conn, blob_id=b_bin["blob_id"], event_type="SEEN")) == 1
    ev = update_history_event(conn, ev["event_id"], event_type="GONE")
    assert ev is not None and ev["event_type"] == "GONE"

    # policies & tags (including ON DELETE SET NULL)
    pol = create_policy(conn, "archive-2x", min_copies=2, max_copies=3)
    _assert_uuid4(pol["policy_id"])
    assert get_policy_by_name(conn, "archive-2x")["policy_id"] == pol["policy_id"]
    pol = update_policy(conn, pol["policy_id"], max_copies=4)
    assert pol is not None and pol["max_copies"] == 4
    assert len(list_policies(conn)) == 1

    tag = create_tag(conn, "documents", target_rel_dir="Docs", policy_id=pol["policy_id"])
    assert get_tag_by_name(conn, "documents")["tag_id"] == tag["tag_id"]
    assert len(list_tags(conn, policy_id=pol["policy_id"])) == 1
    tag = update_tag(conn, tag["tag_id"], target_rel_dir="Documents")
    assert tag is not None and tag["target_rel_dir"] == "Documents"

    assert delete_policy(conn, pol["policy_id"]) is True
    assert get_policy(conn, pol["policy_id"]) is None
    assert get_tag(conn, tag["tag_id"])["policy_id"] is None

    # Clean up remaining rows in FK-safe order
    assert delete_tag(conn, tag["tag_id"]) is True
    assert delete_history_event(conn, ev["event_id"]) is True
    assert delete_instance(conn, inst["instance_id"]) is True
    assert delete_blob(conn, b_short["blob_id"]) is True
    assert delete_blob(conn, b_stub["blob_id"]) is True
    assert delete_blob(conn, b_empty["blob_id"]) is True
    assert delete_blob(conn, b_nat["blob_id"]) is True
    assert delete_blob(conn, b_bin["blob_id"]) is True
    assert delete_scan_run(conn, run["run_id"]) is True
    assert delete_storage_volume(conn, vol["volume_id"]) is True
    assert get_blob(conn, b_bin["blob_id"]) is None


def test_v30_to_v35_migration_is_lossless(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_v30.db"
    raw = sqlite3.connect(str(db_file))
    raw.execute("PRAGMA foreign_keys = ON;")
    raw.executescript(
        """
        CREATE TABLE nodes (
            node_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
            node_class TEXT NOT NULL, connector_type TEXT NOT NULL,
            config_json TEXT, last_sync_utc TEXT, created_utc TEXT NOT NULL
        );
        CREATE TABLE scan_roots (
            root_id TEXT PRIMARY KEY, node_id TEXT NOT NULL REFERENCES nodes(node_id) ON DELETE CASCADE,
            root_path TEXT NOT NULL, volume_id TEXT, sync_cursor TEXT,
            is_enabled INTEGER NOT NULL DEFAULT 1, last_scanned_utc TEXT,
            UNIQUE (node_id, root_path)
        );
        CREATE TABLE scan_runs (
            run_id INTEGER PRIMARY KEY AUTOINCREMENT, node_id TEXT NOT NULL REFERENCES nodes(node_id),
            started_utc TEXT NOT NULL, finished_utc TEXT, status TEXT NOT NULL,
            files_seen INTEGER NOT NULL DEFAULT 0, bytes_scanned INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE blobs (
            blob_id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
            byte_size INTEGER NOT NULL, sha256 TEXT, md5 TEXT, crc32 TEXT,
            native_ref TEXT UNIQUE, tier INTEGER NOT NULL, mime_type TEXT,
            text_hash TEXT, visual_hash TEXT, thumb_path TEXT,
            status TEXT NOT NULL DEFAULT 'ACTIVE', first_seen_utc TEXT NOT NULL
        );
        CREATE TABLE instances (
            instance_id INTEGER PRIMARY KEY AUTOINCREMENT,
            blob_id INTEGER NOT NULL REFERENCES blobs(blob_id),
            node_id TEXT NOT NULL REFERENCES nodes(node_id),
            root_id TEXT NOT NULL REFERENCES scan_roots(root_id),
            remote_id TEXT NOT NULL DEFAULT '', parent_dir TEXT NOT NULL,
            filename TEXT NOT NULL, ext TEXT, mtime_utc TEXT, captured_utc TEXT,
            is_trashed INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL,
            first_seen_run_id INTEGER NOT NULL REFERENCES scan_runs(run_id),
            last_seen_run_id INTEGER NOT NULL REFERENCES scan_runs(run_id),
            meta_json TEXT,
            UNIQUE (node_id, root_id, parent_dir, filename, remote_id, blob_id)
        );
        CREATE TABLE history_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT, event_utc TEXT NOT NULL,
            run_id INTEGER REFERENCES scan_runs(run_id),
            blob_id INTEGER NOT NULL REFERENCES blobs(blob_id),
            instance_id INTEGER REFERENCES instances(instance_id),
            node_id TEXT NOT NULL REFERENCES nodes(node_id),
            event_type TEXT NOT NULL, path TEXT NOT NULL, target_path TEXT
        );
        CREATE TABLE similarity_pairs (
            pair_id INTEGER PRIMARY KEY AUTOINCREMENT,
            blob_id_a INTEGER NOT NULL REFERENCES blobs(blob_id),
            blob_id_b INTEGER NOT NULL REFERENCES blobs(blob_id),
            match_level INTEGER NOT NULL, match_method TEXT NOT NULL,
            score REAL NOT NULL, verdict TEXT NOT NULL DEFAULT 'PENDING',
            CHECK (blob_id_a < blob_id_b), UNIQUE (blob_id_a, blob_id_b, match_method)
        );
        CREATE TABLE policies (policy_id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, min_copies INTEGER NOT NULL DEFAULT 1, max_copies INTEGER NOT NULL DEFAULT 1, required_nodes_json TEXT, forbidden_nodes_json TEXT);
        CREATE TABLE tags (tag_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, target_rel_dir TEXT, policy_id TEXT REFERENCES policies(policy_id) ON DELETE SET NULL);
        CREATE TABLE blob_tags (blob_id INTEGER NOT NULL REFERENCES blobs(blob_id) ON DELETE CASCADE, tag_id INTEGER NOT NULL REFERENCES tags(tag_id) ON DELETE CASCADE, source TEXT NOT NULL, confidence REAL, PRIMARY KEY (blob_id, tag_id));
        CREATE TABLE action_plans (plan_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, created_utc TEXT NOT NULL, status TEXT NOT NULL);
        CREATE TABLE action_items (item_id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER NOT NULL REFERENCES action_plans(plan_id) ON DELETE CASCADE, exec_order INTEGER NOT NULL, op_type TEXT NOT NULL, blob_id INTEGER NOT NULL REFERENCES blobs(blob_id), src_instance_id INTEGER NOT NULL REFERENCES instances(instance_id), dst_node_id TEXT REFERENCES nodes(node_id), dst_root_id TEXT REFERENCES scan_roots(root_id), dst_parent_dir TEXT, dst_filename TEXT, expected_sha256 TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING', error_msg TEXT, executed_utc TEXT);

        INSERT INTO nodes VALUES ('n1', 'Legacy PC', 'CONTROLLABLE', 'LOCAL_FS', NULL, NULL, '2026-01-01T00:00:00Z');
        INSERT INTO scan_roots VALUES ('r1', 'n1', 'D:\\Photos', 'VOL-LEGACY', NULL, 1, '2026-01-02T00:00:00Z');
        INSERT INTO scan_runs (run_id, node_id, started_utc, status) VALUES (1, 'n1', '2026-01-02T00:00:00Z', 'COMPLETED');
        INSERT INTO blobs (blob_id, kind, byte_size, sha256, tier, first_seen_utc) VALUES (1, 'BINARY', 20000, 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 1, '2026-01-02T00:00:00Z');
        INSERT INTO blobs (blob_id, kind, byte_size, sha256, tier, first_seen_utc) VALUES (2, 'BINARY', 20000, 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', 1, '2026-01-02T00:00:00Z');
        INSERT INTO instances (instance_id, blob_id, node_id, root_id, parent_dir, filename, ext, state, first_seen_run_id, last_seen_run_id) VALUES (10, 1, 'n1', 'r1', 'Trip', 'a.jpg', '.jpg', 'PRESENT', 1, 1);
        INSERT INTO history_events (event_utc, run_id, blob_id, instance_id, node_id, event_type, path) VALUES ('2026-01-02T00:00:00Z', 1, 1, 10, 'n1', 'SEEN', 'Trip/a.jpg');
        INSERT INTO similarity_pairs (blob_id_a, blob_id_b, match_level, match_method, score, verdict) VALUES (1, 2, 2, 'VISUAL_PHASH', 0.95, 'SAME_CONTENT');
        """
    )
    raw.close()

    migrated = init_db(db_file)
    try:
        tables = {
            row[0]
            for row in migrated.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert tables == set(EXPECTED_TABLES)
        assert migrated.execute("PRAGMA foreign_key_check;").fetchall() == []
        assert migrated.execute("SELECT COUNT(*) FROM storage_volumes").fetchone()[0] == 1
        inst = migrated.execute("SELECT volume_id, is_project_internal FROM instances WHERE instance_id = 10").fetchone()
        assert inst["volume_id"] == "VOL-LEGACY" and inst["is_project_internal"] == 0
        assert migrated.execute("SELECT verdict FROM similarity_pairs").fetchone()[0] == "SAME_CONTENT"
        assert migrated.execute("SELECT canonical_origin_id, is_archived FROM nodes WHERE node_id = 'n1'").fetchone()["is_archived"] == 0
        # Idempotent re-init
        init_schema(migrated)
    finally:
        migrated.close()
