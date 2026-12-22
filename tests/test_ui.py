"""Offscreen smoke & query tests for Milestone 1.5 — Qt 6 Fluent Desktop App."""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from master_py.db import (
    create_blob,
    create_history_event,
    create_instance,
    create_node,
    create_scan_root,
    create_scan_run,
    create_storage_volume,
    init_db,
)
from master_py.ui.queries import (
    backup_database,
    fetch_explorer_rows,
    fetch_history_events,
    fetch_node_folder_tree,
)


def _seed_db(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    db_file = tmp_path / "ui_test.db"
    conn = init_db(db_file)
    try:
        local = create_node(conn, "Node Local", "CONTROLLABLE", "LOCAL_FS")
        cloud = create_node(conn, "Node Snapshot", "SNAPSHOT_ONLY", "GPHOTOS_TAKEOUT")
        v_local = create_storage_volume(conn, "FP-UI-L", volume_id="VOL-UI-L", last_host_node_id=local["node_id"])
        v_cloud = create_storage_volume(conn, "FP-UI-C", volume_id="VOL-UI-C", last_host_node_id=cloud["node_id"])
        r_local = create_scan_root(conn, local["node_id"], "C:\\data", volume_id=v_local["volume_id"])
        r_cloud = create_scan_root(conn, cloud["node_id"], "takeout.zip", volume_id=v_cloud["volume_id"])
        run_l = create_scan_run(conn, local["node_id"], status="COMPLETED")
        run_c = create_scan_run(conn, cloud["node_id"], status="COMPLETED")

        b_dup = create_blob(conn, "BINARY", 500, sha256="a" * 64)
        b_po = create_blob(conn, "BINARY", 800, crc32="12345678")
        b_zero = create_blob(conn, "BINARY", 100, sha256="b" * 64, status="ZERO_COPIES")
        b_empty = create_blob(conn, "EMPTY", 0)

        create_instance(conn, b_dup["blob_id"], local["node_id"], r_local["root_id"], "2026", "dup.jpg", "PRESENT", run_l["run_id"], run_l["run_id"])
        create_instance(conn, b_dup["blob_id"], cloud["node_id"], r_cloud["root_id"], "Takeout/2026", "dup.jpg", "PRESENT", run_c["run_id"], run_c["run_id"])
        create_instance(conn, b_po["blob_id"], cloud["node_id"], r_cloud["root_id"], "Takeout/Only", "cloud.jpg", "PRESENT", run_c["run_id"], run_c["run_id"])
        create_instance(conn, b_zero["blob_id"], local["node_id"], r_local["root_id"], "", "gone.jpg", "GONE", run_l["run_id"], run_l["run_id"])
        create_instance(conn, b_empty["blob_id"], local["node_id"], r_local["root_id"], "", "zero.txt", "PRESENT", run_l["run_id"], run_l["run_id"])
        create_history_event(conn, b_dup["blob_id"], local["node_id"], "SEEN", "2026/dup.jpg", run_id=run_l["run_id"])
        create_history_event(conn, b_zero["blob_id"], local["node_id"], "ZERO_COPIES", "gone.jpg", run_id=run_l["run_id"])

        return db_file, {"local": local["node_id"], "cloud": cloud["node_id"]}
    finally:
        conn.close()


def test_explorer_queries_filters_and_backup(tmp_path: Path) -> None:
    db_file, _ids = _seed_db(tmp_path)
    conn = init_db(db_file)
    try:
        tree = fetch_node_folder_tree(conn)
        assert len(tree) == 2

        dupes = fetch_explorer_rows(conn, filter_mode="DUPLICATES")
        assert len(dupes) == 2
        assert all(len(r["also_on"]) == 1 for r in dupes)

        photos_only = fetch_explorer_rows(conn, filter_mode="PHOTOS_ONLY")
        assert [r["filename"] for r in photos_only] == ["cloud.jpg"]

        zero_copies = fetch_explorer_rows(conn, filter_mode="ZERO_COPIES")
        assert [r["filename"] for r in zero_copies] == ["gone.jpg"]

        empties = fetch_explorer_rows(conn, filter_mode="EMPTY")
        assert [r["filename"] for r in empties] == ["zero.txt"]

        # Even if an EMPTY blob somehow had 2 instances, DUPLICATES & UNIQUE must exclude it
        empty_blob_id = empties[0]["blob_id"]
        cloud_node_id = _ids["cloud"]
        cloud_root_id = conn.execute(
            "SELECT root_id FROM scan_roots WHERE node_id = ?", (cloud_node_id,)
        ).fetchone()[0]
        cloud_run_id = conn.execute(
            "SELECT run_id FROM scan_runs WHERE node_id = ?", (cloud_node_id,)
        ).fetchone()[0]
        create_instance(
            conn, empty_blob_id, cloud_node_id, cloud_root_id, "", "zero2.txt", "PRESENT", cloud_run_id, cloud_run_id
        )
        dupes_after = fetch_explorer_rows(conn, filter_mode="DUPLICATES")
        assert all(r["kind"] == "BINARY" for r in dupes_after)
        assert len(dupes_after) == 2
        uniques_after = fetch_explorer_rows(conn, filter_mode="UNIQUE")
        assert all(r["kind"] != "EMPTY" for r in uniques_after)

        hist = fetch_history_events(conn, event_type="ZERO_COPIES")
        assert len(hist) == 1
    finally:
        conn.close()

    backup = backup_database(db_file, tmp_path / "backup" / "atlas_bak.db")
    assert backup.is_file()
    bconn = sqlite3.connect(str(backup))
    try:
        assert bconn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0] == 4
    finally:
        bconn.close()


def test_purge_node_and_root_catalog_fk_safe(tmp_path: Path) -> None:
    from master_py.ui.queries import purge_node_catalog, purge_root_catalog

    db_file, ids = _seed_db(tmp_path)
    conn = init_db(db_file)
    try:
        cloud_root_id = conn.execute(
            "SELECT root_id FROM scan_roots WHERE node_id = ?", (ids["cloud"],)
        ).fetchone()[0]
        removed_insts = purge_root_catalog(conn, cloud_root_id)
        assert removed_insts == 2
        assert conn.execute("SELECT COUNT(*) FROM scan_roots WHERE root_id = ?", (cloud_root_id,)).fetchone()[0] == 0

        counts = purge_node_catalog(conn, ids["local"])
        assert counts["scan_runs"] == 1
        assert counts["instances"] == 3
        assert conn.execute("SELECT COUNT(*) FROM nodes WHERE node_id = ?", (ids["local"],)).fetchone()[0] == 0
        # Orphaned storage_volumes and similarity_pairs must be pruned too
        assert conn.execute("SELECT COUNT(*) FROM storage_volumes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM similarity_pairs").fetchone()[0] == 0
    finally:
        conn.close()


def test_main_window_offscreen_instantiation_and_jump(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QApplication
    from master_py.ui.main_window import AtlasMainWindow

    db_file, _ids = _seed_db(tmp_path)
    app = QApplication.instance() or QApplication([])
    win = AtlasMainWindow(db_path=db_file)
    try:
        # Readiness strip must sit vertically above stackedWidget, not beside it
        assert win._readiness.parentWidget() is win.stackedWidget.parentWidget()
        win._explorer._pool.waitForDone(5000)
        app.processEvents()
        assert win._explorer._table_model.rowCount() == 4
        # Jump from first duplicate row's "Also On" pill to the peer node
        dup_rows = fetch_explorer_rows(win.get_conn(), filter_mode="DUPLICATES")
        peer = dup_rows[0]["also_on"][0]
        win._explorer.jump_to_copy(peer)
        assert win._explorer._selected_node_id == peer["node_id"]
        assert win._explorer._table_model.rowCount() == 1
        app.processEvents()
    finally:
        win.close()
