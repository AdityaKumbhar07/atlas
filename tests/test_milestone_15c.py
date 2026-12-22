"""Tests for Milestone 1.5C (Qt Designer .ui, Dynamic Taxonomy, Facets, Debounced Inspector & Per-Root Sync UI)."""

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
from master_py.ui.ext_taxonomy import (
    FAMILY_ORDER,
    classify_extension,
    fetch_extension_taxonomy,
)
from master_py.ui.queries import (
    FacetFilterState,
    compute_facet_counts,
    fetch_blob_history_events,
    fetch_explorer_rows,
    fetch_node_folder_tree,
)


def _seed_faceted_db(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    db_file = tmp_path / "facets.db"
    conn = init_db(db_file)
    try:
        n1 = create_node(conn, "Workstation", "CONTROLLABLE", "LOCAL_FS")
        n2 = create_node(conn, "Photos Archive", "SNAPSHOT_ONLY", "GPHOTOS_TAKEOUT")
        v1 = create_storage_volume(conn, "FP-WS", volume_id="VOL-WS", last_host_node_id=n1["node_id"])
        v2 = create_storage_volume(conn, "FP-PH", volume_id="VOL-PH", last_host_node_id=n2["node_id"])

        r_parent = create_scan_root(conn, n1["node_id"], "D:\\", volume_id=v1["volume_id"], scope_rel_dir="")
        r_child = create_scan_root(conn, n1["node_id"], "D:\\Photos", volume_id=v1["volume_id"], scope_rel_dir="Photos")
        r_ph = create_scan_root(conn, n2["node_id"], "takeout.zip", volume_id=v2["volume_id"], scope_rel_dir="")

        run1 = create_scan_run(conn, n1["node_id"], status="COMPLETED")
        run2 = create_scan_run(conn, n2["node_id"], status="COMPLETED")

        # Blobs across families, sizes, and kinds
        b_jpg = create_blob(conn, "BINARY", 500_000, sha256="1" * 64, width=1920, height=1080)
        b_png = create_blob(conn, "BINARY", 2_000_000, sha256="2" * 64, width=800, height=600)
        b_uasset = create_blob(conn, "BINARY", 50_000, sha256="3" * 64)
        b_py = create_blob(conn, "BINARY", 2_000, sha256="4" * 64)
        b_stub = create_blob(conn, "CLOUD_STUB", 4_096, native_ref="od:stub-1")
        b_empty = create_blob(conn, "EMPTY", 0)
        b_weird = create_blob(conn, "BINARY", 100, sha256="5" * 64)
        b_photo_only = create_blob(conn, "BINARY", 700_000, crc32="abcd1234")

        # b_jpg is a cross-node DUPLICATE
        create_instance(conn, b_jpg["blob_id"], n1["node_id"], r_child["root_id"], "Photos", "hero.jpg", "PRESENT", run1["run_id"], run1["run_id"], ext=".jpg", mtime_utc="2026-12-20T10:00:00Z")
        create_instance(conn, b_jpg["blob_id"], n2["node_id"], r_ph["root_id"], "Photos from 2026", "hero.jpg", "PRESENT", run2["run_id"], run2["run_id"], ext=".jpg", mtime_utc="2026-12-20T10:00:00Z")
        create_instance(conn, b_png["blob_id"], n1["node_id"], r_parent["root_id"], "Design", "banner.png", "PRESENT", run1["run_id"], run1["run_id"], ext=".png", mtime_utc="2025-01-10T10:00:00Z")
        create_instance(conn, b_uasset["blob_id"], n1["node_id"], r_parent["root_id"], "Games/MyGame/Content", "mat.uasset", "PRESENT", run1["run_id"], run1["run_id"], ext=".uasset", is_project_internal=1, project_root="Games/MyGame", mtime_utc="2026-12-18T10:00:00Z")
        create_instance(conn, b_py["blob_id"], n1["node_id"], r_parent["root_id"], "Code", "app.py", "PRESENT", run1["run_id"], run1["run_id"], ext=".py", is_trashed=1, mtime_utc="2026-12-21T10:00:00Z")
        create_instance(conn, b_stub["blob_id"], n1["node_id"], r_parent["root_id"], "OneDrive", "doc.docx", "PRESENT", run1["run_id"], run1["run_id"], ext=".docx", mtime_utc="2026-12-21T10:00:00Z")
        create_instance(conn, b_empty["blob_id"], n1["node_id"], r_parent["root_id"], "Misc", "blank.xyz", "PRESENT", run1["run_id"], run1["run_id"], ext=".xyz", mtime_utc="2026-12-21T10:00:00Z")
        create_instance(conn, b_weird["blob_id"], n1["node_id"], r_parent["root_id"], "Misc", "data.qzx", "PRESENT", run1["run_id"], run1["run_id"], ext=".qzx", mtime_utc="2026-12-21T10:00:00Z")
        create_instance(conn, b_photo_only["blob_id"], n2["node_id"], r_ph["root_id"], "Photos from 2024", "only.jpg", "PRESENT", run2["run_id"], run2["run_id"], ext=".jpg", mtime_utc="2024-06-01T10:00:00Z")

        # Seed 6 history events for b_jpg to verify last-5 limit
        for i in range(6):
            create_history_event(
                conn,
                b_jpg["blob_id"],
                n1["node_id"],
                "SEEN",
                f"Photos/hero_{i}.jpg",
                run_id=run1["run_id"],
                event_utc=f"2026-12-20T10:0{i}:00Z",
            )

        return db_file, {
            "n1": n1["node_id"],
            "n2": n2["node_id"],
            "r_parent": r_parent["root_id"],
            "r_child": r_child["root_id"],
            "b_jpg": str(b_jpg["blob_id"]),
        }
    finally:
        conn.close()


def test_qt_designer_forms_and_compile_script_exist() -> None:
    assert (REPO_ROOT / "master_py" / "ui" / "forms" / "explorer_view.ui").is_file()
    assert (REPO_ROOT / "master_py" / "ui" / "forms" / "settings_view.ui").is_file()
    assert (REPO_ROOT / "master_py" / "ui" / "generated" / "ui_explorer_view.py").is_file()
    assert (REPO_ROOT / "master_py" / "ui" / "generated" / "ui_settings_view.py").is_file()
    assert (REPO_ROOT / "scripts" / "compile_ui.ps1").is_file()

    # Compiled modules import cleanly
    from master_py.ui.generated.ui_explorer_view import Ui_ExplorerViewForm
    from master_py.ui.generated.ui_settings_view import Ui_SettingsViewForm

    assert Ui_ExplorerViewForm is not None
    assert Ui_SettingsViewForm is not None


def test_dynamic_extension_taxonomy(tmp_path: Path) -> None:
    assert len(FAMILY_ORDER) == 10
    assert classify_extension(".jpg") == "Images"
    assert classify_extension("MP4") == "Videos"
    assert classify_extension(".pdf") == "Documents"
    assert classify_extension(".docx") == "Office"
    assert classify_extension(".uasset") == "3D & Game Dev"
    assert classify_extension(".py") == "Code & Config"
    assert classify_extension(".7z") == "Archives"
    assert classify_extension(".flac") == "Audio"
    assert classify_extension(".exe") == "Executables"
    assert classify_extension(".qzx") == "Other/Unknown"

    db_file, _ = _seed_faceted_db(tmp_path)
    conn = init_db(db_file)
    try:
        tax = fetch_extension_taxonomy(conn)
        by_fam = {g["family"]: g for g in tax}
        assert by_fam["Images"]["count"] == 4
        assert by_fam["3D & Game Dev"]["count"] == 1
        assert by_fam["Code & Config"]["count"] == 1
        assert by_fam["Office"]["count"] == 1
        assert by_fam["Other/Unknown"]["count"] == 2
        assert {e["ext"] for e in by_fam["Other/Unknown"]["extensions"]} == {".xyz", ".qzx"}
    finally:
        conn.close()


def test_composable_facets_boolean_logic_and_cross_filtering(tmp_path: Path) -> None:
    db_file, ids = _seed_faceted_db(tmp_path)
    conn = init_db(db_file)
    try:
        # OR within group: .uasset OR .py
        st_or = FacetFilterState(extensions={".uasset", ".py"})
        rows_or = fetch_explorer_rows(conn, facet_state=st_or)
        assert {r["filename"] for r in rows_or} == {"mat.uasset", "app.py"}

        # AND across groups: (Images OR Code) AND hide_trashed AND hide_project_internals
        st_and = FacetFilterState(
            families={"Images", "Code & Config"},
            hide_trashed=True,
            hide_project_internals=True,
        )
        rows_and = fetch_explorer_rows(conn, facet_state=st_and)
        assert {r["filename"] for r in rows_and} == {"hero.jpg", "banner.png", "only.jpg"}

        # Cross-filtering: selecting CLOUD_STUB makes Images count == 0 in File Family facet
        st_stub = FacetFilterState(copy_statuses={"CLOUD_STUB"})
        counts_stub = compute_facet_counts(conn, st_stub)
        fam_map = {f["family"]: f["count"] for f in counts_stub["families"]}
        assert fam_map["Office"] == 1
        assert fam_map["Images"] == 0
        # Own group (copy_status) still reports live counts under other active filters
        assert counts_stub["copy_statuses"]["DUPLICATES"] == 2
        assert counts_stub["copy_statuses"]["CLOUD_STUB"] == 1

        # Active pill strip & 1-click removal
        pills = st_and.active_pills()
        assert len(pills) == 4
        st_and.remove_pill("scope", "hide_trashed")
        assert st_and.hide_trashed is False
        st_and.clear()
        assert not st_and.has_any_facet()

        # History events helper strictly caps to last 5
        hist = fetch_blob_history_events(conn, int(ids["b_jpg"]), limit=5)
        assert len(hist) == 5
        assert hist[0]["path"] == "Photos/hero_5.jpg"
    finally:
        conn.close()


def test_explorer_debounced_inspector_overlap_badges_and_settings_signals(
    tmp_path: Path,
) -> None:
    from PySide6.QtWidgets import QApplication
    from master_py.ui.explorer_view import ExplorerView
    from master_py.ui.settings_view import SettingsView

    db_file, ids = _seed_faceted_db(tmp_path)
    app = QApplication.instance() or QApplication([])
    conn = init_db(db_file)
    try:
        tree_data = fetch_node_folder_tree(conn)
        r_child_info = [r for r in tree_data[ids["n1"]] if r["root_id"] == ids["r_child"]][0]
        assert r_child_info["is_subscope"] is True
        assert r_child_info["parent_root_path"] == "D:\\"

        explorer = ExplorerView(lambda: conn)
        explorer.refresh_all()
        assert explorer._table_model.rowCount() == 9

        # Rapid selection increments selection_gen and only flushes latest row after debounce
        explorer._on_row_selected(explorer._table_model.index(0, 0), explorer._table_model.index(0, 0))
        gen1 = explorer._selection_gen
        explorer._on_row_selected(explorer._table_model.index(1, 0), explorer._table_model.index(0, 0))
        gen2 = explorer._selection_gen
        assert gen2 == gen1 + 1
        assert explorer._inspector_timer.interval() == 40
        assert explorer._inspector_timer.isActive()

        # Calling _populate_inspector with stale gen1 is a strict no-op
        explorer._current_row = None
        explorer._populate_inspector(gen1, explorer._table_model.row_at(0))
        assert explorer._current_row is None

        # Flushing with current gen2 populates Inspector + history + copies
        explorer._flush_inspector()
        assert explorer._current_row is explorer._table_model.row_at(1)
        assert "SHA-256:" in explorer.ui.identityLabel.text()

        # Settings view displays overlap badges & emits targeted syncRootRequested
        settings = SettingsView(db_file, lambda: conn)
        settings.refresh()
        root_texts = [settings.ui.rootsList.item(i).text() for i in range(settings.ui.rootsList.count())]
        assert any("SUB-SCOPE of D:\\" in t for t in root_texts)

        emitted_root: list[tuple[str, str]] = []
        emitted_node: list[str] = []
        settings.syncRootRequested.connect(lambda nid, rid: emitted_root.append((nid, rid)))
        settings.syncNodeRequested.connect(lambda nid: emitted_node.append(nid))

        settings.ui.rootsList.setCurrentRow(0)
        settings._sync_selected_root()
        settings._sync_selected()
        app.processEvents()
        assert len(emitted_root) == 1
        assert emitted_root[0][0] == ids["n1"]
        assert emitted_node == [ids["n1"]]

        explorer.close()
        settings.close()
    finally:
        conn.close()


def test_connector_root_exclusivity_validation() -> None:
    from master_py.connectors.base import validate_root_for_connector

    # GDRIVE rejects local Windows and Android paths
    assert validate_root_for_connector("GDRIVE", "D:/tanvi_pan") is not None
    assert validate_root_for_connector("GDRIVE", "C:\\Photos") is not None
    assert validate_root_for_connector("GDRIVE", "/sdcard/DCIM") is not None
    assert validate_root_for_connector("GDRIVE", "My Drive") is None

    # LOCAL_FS rejects Android paths and 'My Drive'
    assert validate_root_for_connector("LOCAL_FS", "/sdcard/Download") is not None
    assert validate_root_for_connector("LOCAL_FS", "My Drive") is not None
    assert validate_root_for_connector("LOCAL_FS", "D:\\Photos") is None

    # ANDROID_ADB rejects Windows drive paths and 'My Drive'
    assert validate_root_for_connector("ANDROID_ADB", "D:\\Photos") is not None
    assert validate_root_for_connector("ANDROID_ADB", "My Drive") is not None
    assert validate_root_for_connector("ANDROID_ADB", "/sdcard/DCIM") is None

    # GPHOTOS_TAKEOUT accepts only Drive fileIds
    assert validate_root_for_connector("GPHOTOS_TAKEOUT", "D:\\takeout.zip") is not None
    assert validate_root_for_connector("GPHOTOS_TAKEOUT", "My Drive") is not None
    assert validate_root_for_connector("GPHOTOS_TAKEOUT", "1AbCdEfGhIjKlMnOp") is None


def test_inspector_soft_wrap_breaks_long_hashes_and_paths() -> None:
    from master_py.ui.explorer_view import _soft_wrap

    sha = "a" * 64
    wrapped = _soft_wrap(sha)
    assert "\u200b" in wrapped
    assert wrapped.replace("\u200b", "") == sha

    path = "Laptop_space/3dwordbackup/3D/Game/BokehDofRasterShaderRD/file.cache"
    wpath = _soft_wrap(path)
    assert "\u200b" in wpath
    assert wpath.replace("\u200b", "") == path
