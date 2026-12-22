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
    create_instance,
    create_node,
    create_policy,
    create_scan_root,
    create_scan_run,
    create_similarity_pair,
    create_tag,
    delete_blob,
    delete_history_event,
    delete_instance,
    delete_node,
    delete_policy,
    delete_scan_root,
    delete_scan_run,
    delete_similarity_pair,
    delete_tag,
    get_blob,
    get_blob_by_native_ref,
    get_blob_by_sha256_size,
    get_connection,
    get_history_event,
    get_instance,
    get_node,
    get_policy,
    get_policy_by_name,
    get_scan_root,
    get_scan_run,
    get_similarity_pair,
    get_tag,
    get_tag_by_name,
    init_db,
    init_schema,
    list_blobs,
    list_history_events,
    list_instances,
    list_nodes,
    list_policies,
    list_scan_roots,
    list_scan_runs,
    list_similarity_pairs,
    list_tags,
    update_blob,
    update_history_event,
    update_instance,
    update_node,
    update_policy,
    update_scan_root,
    update_scan_run,
    update_similarity_pair,
    update_tag,
)

EXPECTED_COLUMNS: dict[str, tuple[str, ...]] = {
    "nodes": (
        "node_id",
        "display_name",
        "node_class",
        "connector_type",
        "config_json",
        "last_sync_utc",
        "created_utc",
    ),
    "scan_roots": (
        "root_id",
        "node_id",
        "root_path",
        "volume_id",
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
        "tier",
        "mime_type",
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
        "remote_id",
        "parent_dir",
        "filename",
        "ext",
        "mtime_utc",
        "captured_utc",
        "is_trashed",
        "state",
        "first_seen_run_id",
        "last_seen_run_id",
        "meta_json",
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


def test_schema_has_exact_12_tables_columns_and_indexes(conn: sqlite3.Connection) -> None:
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    assert tables == set(EXPECTED_TABLES)
    assert len(tables) == 12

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
    assert count == 12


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
    b1 = create_blob(conn, "BINARY", 100, 1, sha256="a" * 64)
    b2 = create_blob(conn, "BINARY", 200, 1, sha256="b" * 64)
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
    r1 = create_scan_root(conn, node["node_id"], "D:\\archive", volume_id="VOL-1")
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
    root = create_scan_root(conn, node["node_id"], "C:\\files")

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
    b_bin = create_blob(conn, "BINARY", 1024, 1, sha256="1" * 64, crc32="deadbeef")
    b_nat = create_blob(conn, "CLOUD_NATIVE", 0, 2, native_ref="gdrive:doc123")
    b_empty = create_blob(conn, "EMPTY", 0, 3)
    assert get_blob_by_sha256_size(conn, "1" * 64, 1024)["blob_id"] == b_bin["blob_id"]
    assert get_blob_by_native_ref(conn, "gdrive:doc123")["blob_id"] == b_nat["blob_id"]
    assert len(list_blobs(conn, crc32="deadbeef", byte_size=1024)) == 1
    b_bin = update_blob(conn, b_bin["blob_id"], status="ZERO_COPIES", mime_type="image/jpeg")
    assert b_bin is not None and b_bin["status"] == "ZERO_COPIES"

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
    assert delete_blob(conn, b_empty["blob_id"]) is True
    assert delete_blob(conn, b_nat["blob_id"]) is True
    assert delete_blob(conn, b_bin["blob_id"]) is True
    assert delete_scan_run(conn, run["run_id"]) is True
    assert get_blob(conn, b_bin["blob_id"]) is None
