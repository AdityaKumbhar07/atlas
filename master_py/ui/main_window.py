"""Main FluentWindow assembling Readiness Strip and Phase 1 / 1.6 views."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import QVBoxLayout, QWidget
from qfluentwidgets import FluentIcon as FIF
from qfluentwidgets import FluentWindow

from master_py.connectors import build_connector
from master_py.db import (
    DEFAULT_DB_PATH,
    create_scan_root,
    get_connection,
    get_or_create_storage_volume,
    init_db,
    list_nodes,
    list_scan_roots,
)
from master_py.engine import ingest_snapshot, stream_snapshot
from master_py.ui.explorer_view import ExplorerView
from master_py.ui.history_view import HistoryView
from master_py.ui.queries import purge_node_catalog, purge_root_catalog
from master_py.ui.readiness_strip import ReadinessStrip
from master_py.ui.settings_view import SettingsView
from master_py.ui.similarity_view import SimilarityView
from master_py.ui.theme import apply_atlas_theme
from master_py.ui.workers import FunctionWorker

DEFAULT_SNAPSHOTS_DIR = Path(__file__).resolve().parents[2] / "data" / "snapshots"


class AtlasMainWindow(FluentWindow):
    """Project Atlas native Qt 6 Fluent Desktop Application (zero WebEngine)."""

    syncProgress = Signal(str, str)

    def __init__(self, db_path: Path | str | None = None) -> None:
        super().__init__()
        self._db_path = Path(DEFAULT_DB_PATH if db_path is None else db_path)
        self._conn: sqlite3.Connection = init_db(self._db_path)
        self._pool = QThreadPool.globalInstance()
        self._active_workers: set[FunctionWorker] = set()
        self._syncing_nodes: set[str] = set()
        self.syncProgress.connect(self._on_sync_progress)

        self.setWindowTitle("Project Atlas")
        self.resize(1360, 820)
        self.setMinimumSize(1024, 640)

        # Persistent Top Readiness Strip stacked cleanly ABOVE stackedWidget.
        # (FluentWindow.widgetLayout is a QHBoxLayout holding stackedWidget.)
        self._readiness = ReadinessStrip(self)
        self._readiness.setFixedHeight(44)
        self._readiness.refreshRequested.connect(self.probe_all_nodes)
        self._readiness.syncRequested.connect(self.sync_node)

        self.widgetLayout.removeWidget(self.stackedWidget)
        self._content_host = QWidget(self)
        self._content_host.setObjectName("contentHost")
        self._content_host.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        content_layout = QVBoxLayout(self._content_host)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        content_layout.addWidget(self._readiness)
        content_layout.addWidget(self.stackedWidget, 1)
        content_layout.setStretch(0, 0)
        content_layout.setStretch(1, 1)
        self.widgetLayout.addWidget(self._content_host, 1)

        # Create views
        self._explorer = ExplorerView(self.get_conn, self, db_path=self._db_path)
        self._explorer.syncNodeRequested.connect(self.sync_node)
        self._explorer.syncRootRequested.connect(self.sync_root)
        self._similarity = SimilarityView(self._db_path, self.get_conn, self)
        self._history = HistoryView(self.get_conn, self)
        self._settings = SettingsView(self._db_path, self.get_conn, self)
        self._settings.dataChanged.connect(self._on_data_changed)
        self._settings.syncNodeRequested.connect(self.sync_node)
        self._settings.syncRootRequested.connect(self.sync_root)
        self._settings.importSnapshotRequested.connect(self.import_snapshot)
        self._settings.purgeNodeRequested.connect(self.purge_node_async)
        self._settings.purgeRootRequested.connect(self.purge_root_async)

        self.addSubInterface(self._explorer, FIF.FOLDER, "Node Explorer")
        self.addSubInterface(self._similarity, FIF.PHOTO, "Similarity Review")
        self.addSubInterface(self._history, FIF.HISTORY, "Change History")
        self.addSubInterface(self._settings, FIF.SETTING, "Nodes & Settings")

        apply_atlas_theme(self, dark=True)
        self._on_data_changed()
        QTimer.singleShot(350, self.probe_all_nodes)

    def _track_worker(self, worker: FunctionWorker) -> None:
        self._active_workers.add(worker)
        cleanup = lambda *_a, w=worker: self._active_workers.discard(w)
        worker.signals.finished.connect(cleanup)
        worker.signals.error.connect(cleanup)
        self._pool.start(worker)

    def get_conn(self) -> sqlite3.Connection:
        return self._conn

    def _on_data_changed(self) -> None:
        nodes = list_nodes(self._conn)
        self._readiness.set_nodes(nodes)
        self._explorer.refresh_all()
        self._similarity.refresh()
        self._history.refresh()
        self._settings.refresh()

    def _on_sync_progress(self, node_id: str, text: str) -> None:
        if node_id in self._syncing_nodes:
            self._readiness.update_node_state(
                node_id,
                {"status": "active", "progress_text": text, "message": f"Syncing: {text}"},
            )

    def probe_all_nodes(self) -> None:
        nodes = list_nodes(self._conn)
        db_path = self._db_path
        for node in nodes:
            nid = node["node_id"]
            if nid in self._syncing_nodes:
                continue  # never overwrite an actively syncing node chip
            self._readiness.update_node_state(
                nid, {"status": "active", "progress_text": "checking", "message": "Checking readiness..."}
            )

            def _probe(target_id: str = nid) -> dict[str, Any]:
                wconn = get_connection(db_path)
                try:
                    nrow = [x for x in list_nodes(wconn) if x["node_id"] == target_id]
                    if not nrow:
                        return {"node_id": target_id, "status": "offline", "message": "Node removed"}
                    conn_obj = build_connector(wconn, nrow[0])
                    return conn_obj.check_readiness()
                finally:
                    wconn.close()

            worker = FunctionWorker(_probe)
            worker.signals.finished.connect(
                lambda state, target_id=nid: (
                    None
                    if target_id in self._syncing_nodes
                    else self._readiness.update_node_state(target_id, state)
                )
            )
            worker.signals.error.connect(
                lambda err, target_id=nid: (
                    None
                    if target_id in self._syncing_nodes
                    else self._readiness.update_node_state(
                        target_id, {"status": "error", "message": err.splitlines()[0]}
                    )
                )
            )
            self._track_worker(worker)

    def sync_node(self, node_id: str) -> None:
        self._run_sync(node_id, target_root_id=None)

    def sync_root(self, node_id: str, root_id: str) -> None:
        self._run_sync(node_id, target_root_id=root_id)

    def _run_sync(self, node_id: str, *, target_root_id: str | None = None) -> None:
        if node_id in self._syncing_nodes:
            self._settings._status.setText("This node is already syncing in the background...")
            return
        self._syncing_nodes.add(node_id)
        label = "syncing root" if target_root_id else "scanning"
        self._readiness.update_node_state(
            node_id, {"status": "active", "progress_text": label, "message": "Syncing in background..."}
        )
        db_path = self._db_path

        def _sync() -> dict[str, Any]:
            wconn = get_connection(db_path)
            try:
                matches = [x for x in list_nodes(wconn) if x["node_id"] == node_id]
                if not matches:
                    raise ValueError(f"Node not found: {node_id}")
                node = matches[0]
                connector = build_connector(wconn, node)
                suffix = f".{target_root_id}" if target_root_id else ""
                snap_path = DEFAULT_SNAPSHOTS_DIR / f"{node_id}{suffix}.latest.jsonl.gz"
                if hasattr(connector, "scan_to_snapshot"):
                    try:
                        connector.scan_to_snapshot(
                            snap_path,
                            target_root_id=target_root_id,
                            progress_cb=lambda msg, nid=node_id: self.syncProgress.emit(nid, msg),
                        )
                    except TypeError:
                        connector.scan_to_snapshot(snap_path, target_root_id=target_root_id)
                self.syncProgress.emit(node_id, "ingesting")
                res = ingest_snapshot(
                    wconn,
                    snap_path,
                    node_id=node_id,
                    progress_cb=lambda msg, nid=node_id: self.syncProgress.emit(nid, msg),
                )
                return {"status": "ready", "message": f"Synced {res.files_seen:,} files ({res.status})"}
            finally:
                wconn.close()

        worker = FunctionWorker(_sync)
        worker.signals.finished.connect(
            lambda st, nid=node_id: (
                self._syncing_nodes.discard(nid),
                self._readiness.update_node_state(nid, st),
                self._settings._status.setText(st.get("message", "Sync done.")),
                self._on_data_changed(),
            )
        )
        worker.signals.error.connect(
            lambda err, nid=node_id: (
                self._syncing_nodes.discard(nid),
                self._readiness.update_node_state(
                    nid, {"status": "error", "message": err.splitlines()[0]}
                ),
                self._settings._status.setText(f"Sync error: {err.splitlines()[0]}"),
            )
        )
        self._track_worker(worker)

    def import_snapshot(self, node_id: str, snapshot_path: str) -> None:
        self._readiness.update_node_state(
            node_id, {"status": "active", "message": "Importing snapshot..."}
        )
        db_path = self._db_path

        def _import() -> dict[str, Any]:
            import gzip, json
            src = Path(snapshot_path)
            header, entries = stream_snapshot(src)
            hdr_roots = header.get("roots_checked") or []
            entry_list = list(entries)

            wconn = get_connection(db_path)
            try:
                existing_roots = list_scan_roots(wconn, node_id=node_id)
                by_path = {r["root_path"].lower(): r for r in existing_roots}
                root_id_map: dict[str, str] = {}

                # Auto-register or match roots from an offline snapshot generated on another PC
                for hr in hdr_roots:
                    hr_id = str(hr.get("root_id") or "")
                    hr_path = str(hr.get("path") or "")
                    matched = next((r for r in existing_roots if r["root_id"] == hr_id), None)
                    if matched is None and hr_path:
                        matched = by_path.get(hr_path.lower())
                    if matched is None and hr_path:
                        hr_fp = str(hr.get("volume_fingerprint") or hr.get("volume_id") or "").strip()
                        vol_id: str | None = None
                        if hr_fp:
                            vol = get_or_create_storage_volume(
                                wconn,
                                hr_fp,
                                volume_id=str(hr.get("volume_id") or hr_fp).strip() or None,
                                last_host_node_id=node_id,
                                last_mount_point=hr.get("mount_point") or hr_path,
                            )
                            vol_id = vol["volume_id"]
                        matched = create_scan_root(
                            wconn,
                            node_id,
                            hr_path,
                            volume_id=vol_id,
                            scope_rel_dir=str(hr.get("scope_rel_dir") or ""),
                        )
                        existing_roots.append(matched)
                        by_path[hr_path.lower()] = matched
                    if matched is not None and hr_id:
                        root_id_map[hr_id] = matched["root_id"]
                        hr["root_id"] = matched["root_id"]

                header["node_id"] = node_id
                retargeted = DEFAULT_SNAPSHOTS_DIR / f"{node_id}.imported.jsonl.gz"
                retargeted.parent.mkdir(parents=True, exist_ok=True)
                lines = [json.dumps(header)]
                for ent in entry_list:
                    old_rid = str(ent.get("root_id") or "")
                    if old_rid in root_id_map:
                        ent["root_id"] = root_id_map[old_rid]
                    lines.append(json.dumps(ent))
                retargeted.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode("utf-8")))

                res = ingest_snapshot(wconn, retargeted, node_id=node_id)
                return {
                    "status": "ready",
                    "message": f"Imported {res.files_seen} files ({res.status})",
                }
            finally:
                wconn.close()

        worker = FunctionWorker(_import)
        worker.signals.finished.connect(
            lambda st, nid=node_id: (
                self._readiness.update_node_state(nid, st),
                self._settings._status.setText(st.get("message", "Import done.")),
                self._on_data_changed(),
            )
        )
        worker.signals.error.connect(
            lambda err, nid=node_id: (
                self._readiness.update_node_state(
                    nid, {"status": "error", "message": err.splitlines()[0]}
                ),
                self._settings._status.setText(f"Import error: {err.splitlines()[0]}"),
            )
        )
        self._track_worker(worker)

    def purge_node_async(self, node_id: str) -> None:
        if node_id in self._syncing_nodes:
            self._settings._status.setText(
                "Wait for this node's active sync to finish before deleting it."
            )
            return
        self._syncing_nodes.add(node_id)
        self._readiness.update_node_state(
            node_id, {"status": "active", "progress_text": "removing", "message": "Removing node from atlas.db..."}
        )
        db_path = self._db_path

        def _purge() -> dict[str, int]:
            wconn = get_connection(db_path)
            try:
                return purge_node_catalog(wconn, node_id)
            finally:
                wconn.close()

        worker = FunctionWorker(_purge)
        worker.signals.finished.connect(
            lambda counts, nid=node_id: (
                self._syncing_nodes.discard(nid),
                self._settings._status.setText(
                    f"Removed node and {counts['instances']:,} catalog record(s)."
                ),
                self._on_data_changed(),
            )
        )
        worker.signals.error.connect(
            lambda err, nid=node_id: (
                self._syncing_nodes.discard(nid),
                self._readiness.update_node_state(
                    nid, {"status": "error", "message": err.splitlines()[0]}
                ),
                self._settings._status.setText(f"Remove failed: {err.splitlines()[0]}"),
            )
        )
        self._track_worker(worker)

    def purge_root_async(self, root_id: str, root_path: str) -> None:
        db_path = self._db_path

        def _purge() -> int:
            wconn = get_connection(db_path)
            try:
                return purge_root_catalog(wconn, root_id)
            finally:
                wconn.close()

        worker = FunctionWorker(_purge)
        worker.signals.finished.connect(
            lambda inst_count: (
                self._settings._status.setText(
                    f"Removed root '{root_path}' and {inst_count:,} catalog record(s)."
                ),
                self._on_data_changed(),
            )
        )
        worker.signals.error.connect(
            lambda err: self._settings._status.setText(
                f"Remove root failed: {err.splitlines()[0]}"
            )
        )
        self._track_worker(worker)

    def closeEvent(self, event) -> None:
        self._conn.close()
        super().closeEvent(event)
