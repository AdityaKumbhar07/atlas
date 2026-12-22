"""View 6 — Nodes & Settings (guided Add Node, roots, import, theme, DB backup)."""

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
    QSplitter,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import BodyLabel, PrimaryPushButton, StrongBodyLabel, isDarkTheme

from master_py.connectors.android_adb import AndroidAdbConnector
from master_py.db.repository import (
    create_node,
    create_scan_root,
    delete_node,
    delete_scan_root,
    list_nodes,
    list_scan_roots,
    update_node,
    update_scan_root,
)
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
    """Browse folders on a connected Android phone directly over USB ADB."""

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
        self._path_edit.returnPressed.connect(lambda: self._load(self._path_edit.text().strip() or "/sdcard"))
        up_btn = QPushButton("Up", self)
        up_btn.clicked.connect(self._go_up)
        go_btn = QPushButton("Go", self)
        go_btn.clicked.connect(lambda: self._load(self._path_edit.text().strip() or "/sdcard"))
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

        # Guided connector-specific fields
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
            self.extra_note.setText("Plug in phone via USB with USB Debugging enabled, then add e.g. /sdcard/Download.")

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
    """View 6 — Nodes, scan_roots, snapshot import, exclusions, theme, and DB backup."""

    dataChanged = Signal()
    importSnapshotRequested = Signal(str, str)
    syncNodeRequested = Signal(str)
    purgeNodeRequested = Signal(str)
    purgeRootRequested = Signal(str, str)

    def __init__(self, db_path: Path | str | None, get_conn, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("settingsView")
        self._db_path = db_path
        self._get_conn = get_conn
        self._nodes = []
        self._selected_node_id: str | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # Top controls: Theme + Backup
        top = QHBoxLayout()
        top.addWidget(StrongBodyLabel("Nodes & Settings", self))
        top.addStretch(1)
        theme_btn = QPushButton("Toggle Dark / Light", self)
        theme_btn.clicked.connect(self._toggle_theme)
        top.addWidget(theme_btn)
        backup_btn = PrimaryPushButton("Backup atlas.db", self)
        backup_btn.clicked.connect(self._backup_db)
        top.addWidget(backup_btn)
        layout.addLayout(top)

        splitter = QSplitter(parent=self)
        layout.addWidget(splitter, 1)

        # Left: Nodes list + buttons
        left = QWidget(splitter)
        ll = QVBoxLayout(left)
        ll.addWidget(StrongBodyLabel("Registered Nodes", left))
        self._nodes_list = QListWidget(left)
        self._nodes_list.currentRowChanged.connect(self._on_node_selected)
        ll.addWidget(self._nodes_list, 1)
        nb = QHBoxLayout()
        add_n = PrimaryPushButton("Add Node", left)
        add_n.clicked.connect(self._add_node)
        del_n = QPushButton("Delete Node", left)
        del_n.clicked.connect(self._delete_node)
        nb.addWidget(add_n)
        nb.addWidget(del_n)
        ll.addLayout(nb)

        # Right: Scan roots, quick Sync/Import, exclusions
        right = QWidget(splitter)
        rl = QVBoxLayout(right)
        action_row = QHBoxLayout()
        action_row.addWidget(StrongBodyLabel("Whitelisted Scan Roots", right))
        action_row.addStretch(1)
        sync_btn = PrimaryPushButton("Sync Selected Node", right)
        sync_btn.clicked.connect(self._sync_selected)
        imp_btn = QPushButton("Import Snapshot (.jsonl.gz)", right)
        imp_btn.clicked.connect(self._import_snapshot)
        action_row.addWidget(sync_btn)
        action_row.addWidget(imp_btn)
        rl.addLayout(action_row)

        self._roots_list = QListWidget(right)
        rl.addWidget(self._roots_list, 1)

        root_add_row = QHBoxLayout()
        self._root_path_edit = QLineEdit(right)
        self._root_path_edit.setPlaceholderText("Folder path, Drive root, /sdcard/Download, or Takeout ZIP fileId")
        browse_btn = QPushButton("Browse...", right)
        browse_btn.clicked.connect(self._browse_root)
        add_r = QPushButton("Add Root", right)
        add_r.clicked.connect(self._add_root)
        toggle_r = QPushButton("Toggle", right)
        toggle_r.clicked.connect(self._toggle_root)
        del_r = QPushButton("Remove", right)
        del_r.clicked.connect(self._remove_root)
        root_add_row.addWidget(self._root_path_edit, 1)
        root_add_row.addWidget(browse_btn)
        root_add_row.addWidget(add_r)
        root_add_row.addWidget(toggle_r)
        root_add_row.addWidget(del_r)
        rl.addLayout(root_add_row)

        rl.addWidget(StrongBodyLabel("Extra Exclusions (comma-separated extensions)", right))
        ex_row = QHBoxLayout()
        self._excl_edit = QLineEdit(right)
        self._excl_edit.setPlaceholderText(".tmp, .bak, .log (built-in: .git, node_modules, $RECYCLE.BIN, thumbs.db)")
        save_ex = QPushButton("Save Exclusions", right)
        save_ex.clicked.connect(self._save_exclusions)
        ex_row.addWidget(self._excl_edit, 1)
        ex_row.addWidget(save_ex)
        rl.addLayout(ex_row)

        self._status = BodyLabel("", self)
        layout.addWidget(self._status)
        splitter.setSizes([320, 760])

    def refresh(self) -> None:
        prev_id = self._selected_node_id
        self._nodes = list_nodes(self._get_conn())
        self._nodes_list.clear()
        restore_idx = 0
        for idx, n in enumerate(self._nodes):
            self._nodes_list.addItem(f"{n['display_name']}  [{n['connector_type']} / {n['node_class']}]")
            if n["node_id"] == prev_id:
                restore_idx = idx
        if self._nodes:
            self._nodes_list.setCurrentRow(restore_idx)
        else:
            self._selected_node_id = None
            self._roots_list.clear()

    def _on_node_selected(self, row: int) -> None:
        if not (0 <= row < len(self._nodes)):
            self._selected_node_id = None
            self._roots_list.clear()
            return
        n = self._nodes[row]
        self._selected_node_id = n["node_id"]
        self._roots_list.clear()
        for r in list_scan_roots(self._get_conn(), node_id=n["node_id"]):
            flag = "ENABLED" if r["is_enabled"] else "DISABLED"
            item = QListWidgetItem(f"[{flag}] {r['root_path']}  (vol: {r['volume_id'] or 'unbound'})")
            item.setData(256, r)
            self._roots_list.addItem(item)
        cfg = json.loads(n["config_json"]) if n.get("config_json") else {}
        self._excl_edit.setText(", ".join(cfg.get("exclude_exts") or []))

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
        # Auto-add "My Drive" root for Google Drive nodes so Sync works right away
        if connector == "GDRIVE":
            create_scan_root(self._get_conn(), node["node_id"], "My Drive")
        self._selected_node_id = node["node_id"]
        self.refresh()
        self._status.setText(f"Added node '{name}'.")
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
            self._status.setText("Node removed.")
            self.dataChanged.emit()
            return
        if _confirm_dialog(
            self,
            "Remove Node & Catalog Entries?",
            f"This node has {runs} scan run(s) and {insts:,} indexed file record(s) in atlas.db.\n\n"
            "Remove those database records in the background and delete the node?\n"
            "(Your actual files on disk are NEVER touched.)",
        ):
            self._status.setText(f"Removing node ({insts:,} records) in background...")
            self._selected_node_id = None
            self.purgeNodeRequested.emit(nid)

    def _browse_root(self) -> None:
        row = self._nodes_list.currentRow()
        if 0 <= row < len(self._nodes) and self._nodes[row]["connector_type"] == "ANDROID_ADB":
            node = self._nodes[row]
            cfg = json.loads(node["config_json"]) if node.get("config_json") else {}
            connector = AndroidAdbConnector(node, [], config=cfg)
            dlg = AdbFolderDialog(connector, start_path="/sdcard", parent=self)
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._root_path_edit.setText(dlg.selected_path)
            return
        folder = QFileDialog.getExistingDirectory(self, "Choose Folder to Scan")
        if folder:
            self._root_path_edit.setText(folder)

    def _add_root(self) -> None:
        if not self._selected_node_id:
            return
        path = self._root_path_edit.text().strip()
        if not path:
            return
        conn = self._get_conn()
        # Warn if new local/ADB root overlaps an existing root on the same node
        norm_new = path.replace("\\", "/").rstrip("/").lower()
        for existing in list_scan_roots(conn, node_id=self._selected_node_id):
            norm_ex = existing["root_path"].replace("\\", "/").rstrip("/").lower()
            if norm_new == norm_ex:
                _show_warning(self, "Duplicate Root", f"Root '{path}' is already registered on this node.")
                return
            if norm_new.startswith(norm_ex + "/") or norm_ex.startswith(norm_new + "/"):
                if not _confirm_dialog(
                    self,
                    "Overlapping Scan Root",
                    f"'{path}' overlaps with existing root '{existing['root_path']}'.\n\n"
                    "Scanning both roots will index the same files twice as fake duplicates.\n\n"
                    "Add it anyway?",
                ):
                    return
        try:
            create_scan_root(conn, self._selected_node_id, path)
            self._root_path_edit.clear()
            self._on_node_selected(self._nodes_list.currentRow())
            self._status.setText(f"Added scan root: {path}")
            self.dataChanged.emit()
        except Exception as exc:
            _show_warning(self, "Cannot Add Root", str(exc))

    def _toggle_root(self) -> None:
        item = self._roots_list.currentItem()
        if item is None:
            return
        r = item.data(256)
        update_scan_root(self._get_conn(), r["root_id"], is_enabled=0 if r["is_enabled"] else 1)
        self._on_node_selected(self._nodes_list.currentRow())
        self.dataChanged.emit()

    def _remove_root(self) -> None:
        item = self._roots_list.currentItem()
        if item is None:
            return
        r = item.data(256)
        conn = self._get_conn()
        insts = int(conn.execute("SELECT COUNT(*) FROM instances WHERE root_id = ?", (r["root_id"],)).fetchone()[0])
        if insts == 0:
            delete_scan_root(conn, r["root_id"])
            self._on_node_selected(self._nodes_list.currentRow())
            self._status.setText(f"Removed scan root: {r['root_path']}")
            self.dataChanged.emit()
            return
        if _confirm_dialog(
            self,
            "Remove Root & Catalog Entries?",
            f"This root has {insts:,} indexed file record(s) in atlas.db.\n\n"
            "Remove those database records in the background and delete the root?\n"
            "(Your actual files on disk are NEVER touched.)",
        ):
            self._status.setText(f"Removing root ({insts:,} records) in background...")
            self.purgeRootRequested.emit(r["root_id"], r["root_path"])

    def _sync_selected(self) -> None:
        if not self._selected_node_id:
            self._status.setText("Select a node first.")
            return
        self._status.setText("Sync started in background — check top status chip...")
        self.syncNodeRequested.emit(self._selected_node_id)

    def _import_snapshot(self) -> None:
        if not self._selected_node_id:
            self._status.setText("Select a node first before importing a snapshot.")
            return
        snap_file, _ = QFileDialog.getOpenFileName(
            self, "Import Snapshot", "", "Atlas Snapshots (*.jsonl.gz);;All Files (*)"
        )
        if not snap_file:
            return
        self._status.setText(f"Importing {Path(snap_file).name}...")
        self.importSnapshotRequested.emit(self._selected_node_id, snap_file)

    def _save_exclusions(self) -> None:
        row = self._nodes_list.currentRow()
        if not (0 <= row < len(self._nodes)):
            return
        n = self._nodes[row]
        cfg = json.loads(n["config_json"]) if n.get("config_json") else {}
        exts = [x.strip().lower() for x in self._excl_edit.text().split(",") if x.strip()]
        cfg["exclude_exts"] = exts
        update_node(self._get_conn(), n["node_id"], config_json=json.dumps(cfg))
        self._nodes[row]["config_json"] = json.dumps(cfg)
        self._status.setText("Saved exclusion patterns.")

    def _toggle_theme(self) -> None:
        win = self.window()
        apply_atlas_theme(win, dark=not isDarkTheme())

    def _backup_db(self) -> None:
        dest, _ = QFileDialog.getSaveFileName(
            self, "Backup atlas.db", "atlas_backup.db", "SQLite DB (*.db)"
        )
        if not dest:
            return
        out = backup_database(self._db_path, dest)
        self._status.setText(f"Backup saved to {out}")
