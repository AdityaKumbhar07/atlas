"""View 6 — Nodes & Settings controller bound to Qt Designer ``ui_settings_view.py`` (Milestone 1.5C)."""

from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import BodyLabel, PrimaryPushButton, isDarkTheme

from master_py.connectors.android_adb import AndroidAdbConnector
from master_py.connectors.base import validate_root_for_connector
from master_py.db.repository import (
    create_node,
    create_scan_root,
    delete_node,
    delete_scan_root,
    find_overlapping_roots_for_node,
    list_nodes,
    list_scan_roots,
    update_node,
    update_scan_root,
)
from master_py.ui.generated.ui_settings_view import Ui_SettingsViewForm
from master_py.ui.queries import backup_database
from master_py.ui.theme import apply_atlas_theme, apply_dialog_theme


def _show_warning(parent: QWidget, title: str, text: str) -> None:
    dlg = QMessageBox(parent)
    dlg.setIcon(QMessageBox.Icon.Warning)
    dlg.setWindowTitle(title)
    dlg.setText(text)
    apply_dialog_theme(dlg)
    dlg.exec()


def _confirm_dialog(parent: QWidget, title: str, text: str) -> bool:
    dlg = QMessageBox(parent)
    dlg.setIcon(QMessageBox.Icon.Question)
    dlg.setWindowTitle(title)
    dlg.setText(text)
    dlg.setStandardButtons(
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    )
    dlg.setDefaultButton(QMessageBox.StandardButton.No)
    apply_dialog_theme(dlg)
    return dlg.exec() == QMessageBox.StandardButton.Yes


TOKENS_DIR = Path(__file__).resolve().parents[2] / "data" / "tokens"


def _discover_tokens() -> list[Path]:
    if not TOKENS_DIR.is_dir():
        return []
    return sorted(
        p for p in TOKENS_DIR.glob("*.json") if p.name != "client_secret.json"
    )


class AdbFolderDialog(QDialog):
    """Browse folders on a connected Android phone directly over USB/Wireless ADB."""

    def __init__(
        self,
        connector: AndroidAdbConnector,
        start_path: str = "/sdcard",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._connector = connector
        self._current_path = start_path
        self.selected_path = start_path
        self.setWindowTitle("Browse Android Phone (ADB)")
        self.resize(480, 440)
        apply_dialog_theme(self)

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        nav = QHBoxLayout()
        self._path_edit = QLineEdit(self)
        self._path_edit.setText(self._current_path)
        self._path_edit.returnPressed.connect(
            lambda: self._load(self._path_edit.text().strip() or "/sdcard")
        )
        up_btn = QPushButton("Up", self)
        up_btn.clicked.connect(self._go_up)
        go_btn = QPushButton("Go", self)
        go_btn.clicked.connect(
            lambda: self._load(self._path_edit.text().strip() or "/sdcard")
        )
        nav.addWidget(self._path_edit, 1)
        nav.addWidget(go_btn)
        nav.addWidget(up_btn)
        layout.addLayout(nav)

        self._list = QListWidget(self)
        self._list.itemDoubleClicked.connect(self._open_item)
        layout.addWidget(self._list, 1)

        self._info = BodyLabel("Double-click a folder to open it.", self)
        layout.addWidget(self._info)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        select_btn = PrimaryPushButton("Select This Folder", self)
        select_btn.clicked.connect(self._accept_current)
        cancel_btn = QPushButton("Cancel", self)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(select_btn)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

        self._load(self._current_path)

    def _load(self, path: str) -> None:
        clean = "/" + path.strip("/") if path.strip("/") else "/sdcard"
        try:
            dirs = self._connector.list_remote_dirs(clean)
        except Exception as exc:
            self._info.setText(f"Error: {exc}")
            return
        self._current_path = clean
        self._path_edit.setText(clean)
        self._list.clear()
        for d in dirs:
            self._list.addItem(f"{d}/")
        self._info.setText(f"{len(dirs)} folder(s) in {clean} — double-click to open.")

    def _open_item(self, item: QListWidgetItem) -> None:
        name = item.text().rstrip("/")
        nxt = f"{self._current_path.rstrip('/')}/{name}"
        self._load(nxt)

    def _go_up(self) -> None:
        stripped = self._current_path.rstrip("/")
        if stripped in ("", "/"):
            return
        parent = stripped.rsplit("/", 1)[0] or "/"
        self._load(parent)

    def _accept_current(self) -> None:
        item = self._list.currentItem()
        if item is not None:
            name = item.text().rstrip("/")
            self.selected_path = f"{self._current_path.rstrip('/')}/{name}"
        else:
            self.selected_path = self._current_path
        self.accept()


class AddNodeDialog(QDialog):
    """Guided Add Node dialog — no raw JSON typing required."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add Node")
        self.setMinimumWidth(440)
        apply_dialog_theme(self)

        self._form = QFormLayout(self)
        self._form.setSpacing(10)

        self.name_edit = QLineEdit(self)
        self.name_edit.setPlaceholderText("e.g. My Laptop, Cloud Drive, Old PC")

        self.connector_combo = QComboBox(self)
        self.connector_combo.addItems(
            ["LOCAL_FS", "GDRIVE", "GPHOTOS_TAKEOUT", "LAN_AGENT", "ANDROID_ADB"]
        )
        self.connector_combo.currentTextChanged.connect(self._on_connector_changed)

        self.class_combo = QComboBox(self)
        self.class_combo.addItems(["CONTROLLABLE", "SNAPSHOT_ONLY"])

        self.token_combo = QComboBox(self)
        self.token_combo.setEditable(True)
        for tok in _discover_tokens():
            self.token_combo.addItem(tok.name, str(tok))
        if self.token_combo.count() == 0:
            self.token_combo.addItem("(none found — sign in first)", "")

        self.lan_url_edit = QLineEdit(self)
        self.lan_url_edit.setPlaceholderText("Optional: http://192.168.50.2:7420")
        self.lan_token_edit = QLineEdit(self)
        self.lan_token_edit.setPlaceholderText("Optional: test123")

        self.extra_note = BodyLabel("", self)
        self.extra_note.setWordWrap(True)

        self._form.addRow("Display Name:", self.name_edit)
        self._form.addRow("Connector:", self.connector_combo)
        self._form.addRow("Node Class:", self.class_combo)
        self._token_row_label = self._add_toggleable_row("OAuth Token:", self.token_combo)
        self._url_row_label = self._add_toggleable_row("LAN URL:", self.lan_url_edit)
        self._tok_row_label = self._add_toggleable_row("LAN Token:", self.lan_token_edit)
        self._form.addRow("", self.extra_note)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self._form.addRow(buttons)

        self._on_connector_changed(self.connector_combo.currentText())

    def _add_toggleable_row(self, label_text: str, widget: QWidget):
        self._form.addRow(label_text, widget)
        return self._form.labelForField(widget)

    def _set_row_visible(self, label, widget: QWidget, visible: bool) -> None:
        if label is not None:
            label.setVisible(visible)
        widget.setVisible(visible)

    def _on_connector_changed(self, connector: str) -> None:
        is_drive = connector in ("GDRIVE", "GPHOTOS_TAKEOUT")
        is_lan = connector == "LAN_AGENT"

        self._set_row_visible(self._token_row_label, self.token_combo, is_drive)
        self._set_row_visible(self._url_row_label, self.lan_url_edit, is_lan)
        self._set_row_visible(self._tok_row_label, self.lan_token_edit, is_lan)

        if connector == "GPHOTOS_TAKEOUT":
            self.class_combo.setCurrentText("SNAPSHOT_ONLY")
            self.extra_note.setText("After adding, paste your Takeout ZIP's Drive fileId into Scan Roots.")
        elif connector == "GDRIVE":
            self.class_combo.setCurrentText("CONTROLLABLE")
            self.extra_note.setText("A 'My Drive' root will be added automatically. Read-only scope.")
        elif connector == "LOCAL_FS":
            self.class_combo.setCurrentText("CONTROLLABLE")
            self.extra_note.setText("After adding, click 'Browse Folder' to pick a folder to scan.")
        elif connector == "LAN_AGENT":
            self.class_combo.setCurrentText("CONTROLLABLE")
            self.extra_note.setText("Leave URL blank if importing offline snap.jsonl.gz via 'Import Snapshot'.")
        else:
            self.class_combo.setCurrentText("CONTROLLABLE")
            self.extra_note.setText("Plug in phone via USB or Wireless ADB, then add e.g. /sdcard/Download.")

    def build_config_json(self) -> str | None:
        connector = self.connector_combo.currentText()
        if connector in ("GDRIVE", "GPHOTOS_TAKEOUT"):
            data = self.token_combo.currentData()
            text = self.token_combo.currentText().strip()
            tok_path = data if (data and Path(data).name == text) else text
            if tok_path and not tok_path.startswith("("):
                return json.dumps({"token_path": tok_path})
            return None
        if connector == "LAN_AGENT":
            cfg: dict[str, str] = {}
            url = self.lan_url_edit.text().strip()
            tok = self.lan_token_edit.text().strip()
            if url:
                cfg["base_url"] = url
            if tok:
                cfg["token"] = tok
            return json.dumps(cfg) if cfg else None
        return None


class SettingsView(QWidget):
    """View 6 — Nodes, scan_roots with overlap badges, per-root sync, theme, and DB backup."""

    dataChanged = Signal()
    importSnapshotRequested = Signal(str, str)
    syncNodeRequested = Signal(str)
    syncRootRequested = Signal(str, str)
    purgeNodeRequested = Signal(str)
    purgeRootRequested = Signal(str, str)

    def __init__(self, db_path: Path | str | None, get_conn, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("settingsView")
        self.ui = Ui_SettingsViewForm()
        self.ui.setupUi(self)

        self._db_path = db_path
        self._get_conn = get_conn
        self._nodes = []
        self._selected_node_id: str | None = None
        self._status = self.ui.statusLabel

        # Wire UI signals
        self.ui.themeBtn.clicked.connect(self._toggle_theme)
        self.ui.backupBtn.clicked.connect(self._backup_db)
        self.ui.nodesList.currentRowChanged.connect(self._on_node_selected)
        self.ui.addNodeBtn.clicked.connect(self._add_node)
        self.ui.deleteNodeBtn.clicked.connect(self._delete_node)
        self.ui.syncNodeBtn.clicked.connect(self._sync_selected)
        self.ui.syncRootBtn.clicked.connect(self._sync_selected_root)
        self.ui.importSnapBtn.clicked.connect(self._import_snapshot)
        self.ui.browseBtn.clicked.connect(self._browse_root)
        self.ui.addRootBtn.clicked.connect(self._add_root)
        self.ui.toggleRootBtn.clicked.connect(self._toggle_root)
        self.ui.removeRootBtn.clicked.connect(self._remove_root)
        self.ui.saveExclBtn.clicked.connect(self._save_exclusions)

        self.ui.settingsSplitter.setOpaqueResize(False)
        self.ui.settingsSplitter.setSizes([320, 760])
        self.ui.mainLayout.setStretch(0, 0)
        self.ui.mainLayout.setStretch(1, 1)
        self.ui.mainLayout.setStretch(2, 0)

    def refresh(self) -> None:
        prev_id = self._selected_node_id
        self._nodes = list_nodes(self._get_conn())
        self.ui.nodesList.clear()
        restore_idx = 0
        for idx, n in enumerate(self._nodes):
            self.ui.nodesList.addItem(
                f"{n['display_name']}  [{n['connector_type']} / {n['node_class']}]"
            )
            if n["node_id"] == prev_id:
                restore_idx = idx
        if self._nodes:
            self.ui.nodesList.setCurrentRow(restore_idx)
        else:
            self._selected_node_id = None
            self.ui.rootsList.clear()

    def _on_node_selected(self, row: int) -> None:
        if not (0 <= row < len(self._nodes)):
            self._selected_node_id = None
            self.ui.rootsList.clear()
            return
        n = self._nodes[row]
        self._selected_node_id = n["node_id"]
        ctype = n["connector_type"]
        if ctype == "LOCAL_FS":
            self.ui.browseBtn.setEnabled(True)
            self.ui.browseBtn.setText("Browse Folder...")
            self.ui.rootPathEdit.setPlaceholderText("Local folder path (e.g. D:\\Photos)")
        elif ctype == "ANDROID_ADB":
            self.ui.browseBtn.setEnabled(True)
            self.ui.browseBtn.setText("Browse Phone...")
            self.ui.rootPathEdit.setPlaceholderText("Android path (e.g. /sdcard/DCIM or /storage/emulated/0/Download)")
        elif ctype == "GDRIVE":
            self.ui.browseBtn.setEnabled(False)
            self.ui.browseBtn.setText("Cloud Only")
            self.ui.rootPathEdit.setPlaceholderText("Google Drive root ('My Drive' — local folders belong on LOCAL_FS)")
        elif ctype == "GPHOTOS_TAKEOUT":
            self.ui.browseBtn.setEnabled(False)
            self.ui.browseBtn.setText("File ID Only")
            self.ui.rootPathEdit.setPlaceholderText("Paste Takeout ZIP Google Drive fileId")
        else:  # LAN_AGENT
            self.ui.browseBtn.setEnabled(False)
            self.ui.browseBtn.setText("Remote Path")
            self.ui.rootPathEdit.setPlaceholderText("Remote PC folder path (e.g. D:\\Archive)")

        self.ui.rootsList.clear()
        conn = self._get_conn()
        for r in list_scan_roots(conn, node_id=n["node_id"]):
            flag = "ENABLED" if r["is_enabled"] else "DISABLED"
            overlaps = find_overlapping_roots_for_node(
                conn,
                n["node_id"],
                r["root_path"],
                volume_id=r.get("volume_id"),
                scope_rel_dir=r.get("scope_rel_dir") or "",
                exclude_root_id=r["root_id"],
            )
            badges: list[str] = []
            for ov in overlaps:
                if ov["overlap_type"] == "PARENT_OF":
                    badges.append(f"SUB-SCOPE of {ov['root_path']}")
                elif ov["overlap_type"] == "CHILD_OF":
                    badges.append(f"CONTAINS {ov['root_path']}")
                else:
                    badges.append(f"OVERLAPS {ov['root_path']}")
            badge_str = f"  [{' | '.join(badges)}]" if badges else ""
            item = QListWidgetItem(
                f"[{flag}] {r['root_path']}  (vol: {r['volume_id'] or 'unbound'}){badge_str}"
            )
            item.setData(256, r)
            self.ui.rootsList.addItem(item)
        cfg = json.loads(n["config_json"]) if n.get("config_json") else {}
        self.ui.exclEdit.setText(", ".join(cfg.get("exclude_exts") or []))

    def _add_node(self) -> None:
        dlg = AddNodeDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        name = dlg.name_edit.text().strip()
        if not name:
            return
        connector = dlg.connector_combo.currentText()
        cfg_json = dlg.build_config_json()
        node = create_node(
            self._get_conn(),
            name,
            dlg.class_combo.currentText(),
            connector,
            config_json=cfg_json,
        )
        if connector == "GDRIVE":
            create_scan_root(self._get_conn(), node["node_id"], "My Drive")
        self._selected_node_id = node["node_id"]
        self.refresh()
        self.ui.statusLabel.setText(f"Added node '{name}'.")
        self.dataChanged.emit()

    def _delete_node(self) -> None:
        if not self._selected_node_id:
            return
        nid = self._selected_node_id
        conn = self._get_conn()
        runs = int(conn.execute("SELECT COUNT(*) FROM scan_runs WHERE node_id = ?", (nid,)).fetchone()[0])
        insts = int(conn.execute("SELECT COUNT(*) FROM instances WHERE node_id = ?", (nid,)).fetchone()[0])
        if runs == 0 and insts == 0:
            delete_node(conn, nid)
            self._selected_node_id = None
            self.refresh()
            self.ui.statusLabel.setText("Node removed.")
            self.dataChanged.emit()
            return
        if _confirm_dialog(
            self,
            "Remove Node & Catalog Entries?",
            f"This node has {runs} scan run(s) and {insts:,} indexed file record(s) in atlas.db.\n\n"
            "Remove those database records in the background and delete the node?\n"
            "(Your actual files on disk are NEVER touched.)",
        ):
            self.ui.statusLabel.setText(f"Removing node ({insts:,} records) in background...")
            self._selected_node_id = None
            self.purgeNodeRequested.emit(nid)

    def _browse_root(self) -> None:
        row = self.ui.nodesList.currentRow()
        if not (0 <= row < len(self._nodes)):
            return
        node = self._nodes[row]
        ctype = node["connector_type"]
        if ctype == "ANDROID_ADB":
            cfg = json.loads(node["config_json"]) if node.get("config_json") else {}
            connector = AndroidAdbConnector(node, [], config=cfg)
            dlg = AdbFolderDialog(connector, start_path="/sdcard", parent=self)
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self.ui.rootPathEdit.setText(dlg.selected_path)
            return
        if ctype == "LOCAL_FS":
            folder = QFileDialog.getExistingDirectory(self, "Choose Local Folder to Scan")
            if folder:
                self.ui.rootPathEdit.setText(folder)
            return
        _show_warning(
            self,
            "Browse Not Available",
            f"Local folder browsing is disabled for {ctype} nodes.\n"
            "Add local PC folders to a LOCAL_FS node instead.",
        )

    def _add_root(self) -> None:
        if not self._selected_node_id:
            return
        row = self.ui.nodesList.currentRow()
        if not (0 <= row < len(self._nodes)):
            return
        ctype = self._nodes[row]["connector_type"]
        path = self.ui.rootPathEdit.text().strip()
        if not path:
            return
        err = validate_root_for_connector(ctype, path)
        if err is not None:
            _show_warning(self, f"Invalid Root for {ctype}", err)
            return
        conn = self._get_conn()
        overlaps = find_overlapping_roots_for_node(conn, self._selected_node_id, path)
        for ov in overlaps:
            if ov["overlap_type"] == "EXACT":
                _show_warning(
                    self, "Duplicate Root", f"Root '{path}' is already registered on this node."
                )
                return
        if overlaps:
            ov_list = ", ".join(f"'{o['root_path']}'" for o in overlaps)
            if not _confirm_dialog(
                self,
                "Overlapping Scan Root",
                f"'{path}' overlaps with existing root(s): {ov_list}.\n\n"
                "Atlas v3.5 merges overlapping volume-relative paths without fake duplicates, "
                "and badges sub-scopes automatically.\n\n"
                "Add it anyway?",
            ):
                return
        try:
            create_scan_root(conn, self._selected_node_id, path)
            self.ui.rootPathEdit.clear()
            self._on_node_selected(self.ui.nodesList.currentRow())
            self.ui.statusLabel.setText(f"Added scan root: {path}")
            self.dataChanged.emit()
        except Exception as exc:
            _show_warning(self, "Cannot Add Root", str(exc))

    def _toggle_root(self) -> None:
        item = self.ui.rootsList.currentItem()
        if item is None:
            return
        r = item.data(256)
        update_scan_root(self._get_conn(), r["root_id"], is_enabled=0 if r["is_enabled"] else 1)
        self._on_node_selected(self.ui.nodesList.currentRow())
        self.dataChanged.emit()

    def _remove_root(self) -> None:
        item = self.ui.rootsList.currentItem()
        if item is None:
            return
        r = item.data(256)
        conn = self._get_conn()
        insts = int(conn.execute("SELECT COUNT(*) FROM instances WHERE root_id = ?", (r["root_id"],)).fetchone()[0])
        if insts == 0:
            delete_scan_root(conn, r["root_id"])
            self._on_node_selected(self.ui.nodesList.currentRow())
            self.ui.statusLabel.setText(f"Removed scan root: {r['root_path']}")
            self.dataChanged.emit()
            return
        if _confirm_dialog(
            self,
            "Remove Root & Catalog Entries?",
            f"This root has {insts:,} indexed file record(s) in atlas.db.\n\n"
            "Remove those database records in the background and delete the root?\n"
            "(Your actual files on disk are NEVER touched.)",
        ):
            self.ui.statusLabel.setText(f"Removing root ({insts:,} records) in background...")
            self.purgeRootRequested.emit(r["root_id"], r["root_path"])

    def _sync_selected(self) -> None:
        if not self._selected_node_id:
            self.ui.statusLabel.setText("Select a node first.")
            return
        self.ui.statusLabel.setText("Full node sync started in background...")
        self.syncNodeRequested.emit(self._selected_node_id)

    def _sync_selected_root(self) -> None:
        if not self._selected_node_id:
            self.ui.statusLabel.setText("Select a node first.")
            return
        item = self.ui.rootsList.currentItem()
        if item is None:
            self.ui.statusLabel.setText("Select a scan root first.")
            return
        r = item.data(256)
        self.ui.statusLabel.setText(f"Targeted sync started for root '{r['root_path']}'...")
        self.syncRootRequested.emit(self._selected_node_id, r["root_id"])

    def _import_snapshot(self) -> None:
        if not self._selected_node_id:
            self.ui.statusLabel.setText("Select a node first before importing a snapshot.")
            return
        snap_file, _ = QFileDialog.getOpenFileName(
            self, "Import Snapshot", "", "Atlas Snapshots (*.jsonl.gz);;All Files (*)"
        )
        if not snap_file:
            return
        self.ui.statusLabel.setText(f"Importing {Path(snap_file).name}...")
        self.importSnapshotRequested.emit(self._selected_node_id, snap_file)

    def _save_exclusions(self) -> None:
        row = self.ui.nodesList.currentRow()
        if not (0 <= row < len(self._nodes)):
            return
        n = self._nodes[row]
        cfg = json.loads(n["config_json"]) if n.get("config_json") else {}
        exts = [x.strip().lower() for x in self.ui.exclEdit.text().split(",") if x.strip()]
        cfg["exclude_exts"] = exts
        update_node(self._get_conn(), n["node_id"], config_json=json.dumps(cfg))
        self._nodes[row]["config_json"] = json.dumps(cfg)
        self.ui.statusLabel.setText("Saved exclusion patterns.")

    def _toggle_theme(self) -> None:
        apply_atlas_theme(self.window(), dark=not isDarkTheme())

    def _backup_db(self) -> None:
        dest, _ = QFileDialog.getSaveFileName(
            self, "Backup atlas.db", "atlas_backup.db", "SQLite DB (*.db)"
        )
        if not dest:
            return
        out = backup_database(self._db_path, dest)
        self.ui.statusLabel.setText(f"Backup saved to {out}")
