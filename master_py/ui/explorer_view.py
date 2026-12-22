"""View 1 — Node Explorer with folder tree, virtualized table, pills, and Inspector."""

from __future__ import annotations

import csv
import json
import subprocess
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import quote

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QModelIndex,
    QRect,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPixmap, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QTreeView,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import BodyLabel, StrongBodyLabel

from master_py.ui.queries import (
    fetch_copies_for_blob,
    fetch_explorer_rows,
    fetch_node_folder_tree,
    human_bytes,
)

_FILTER_CHIPS: tuple[tuple[str, str], ...] = (
    ("All", "ALL"),
    ("Duplicates (2+)", "DUPLICATES"),
    ("Unique (1)", "UNIQUE"),
    ("Photos-Only", "PHOTOS_ONLY"),
    ("Zero Copies", "ZERO_COPIES"),
    ("Empty", "EMPTY"),
    ("Tier 1", "TIER_1"),
    ("Tier 2", "TIER_2"),
    ("Tier 3", "TIER_3"),
)

_COLUMNS = ("Filename", "Tier", "Size", "Modified", "Also On")


class ExplorerTableModel(QAbstractTableModel):
    """Virtualized table model supporting 100k+ catalog rows smoothly."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: list[dict[str, Any]] = []

    def set_rows(self, rows: list[dict[str, Any]]) -> None:
        self.beginResetModel()
        self._rows = rows
        self.endResetModel()

    def row_at(self, row_index: int) -> dict[str, Any] | None:
        if 0 <= row_index < len(self._rows):
            return self._rows[row_index]
        return None

    def find_row_index(
        self, node_id: str, root_id: str, parent_dir: str, filename: str, blob_id: int
    ) -> int:
        for idx, r in enumerate(self._rows):
            if (
                r["node_id"] == node_id
                and r["root_id"] == root_id
                and r["parent_dir"] == parent_dir
                and r["filename"] == filename
                and r["blob_id"] == blob_id
            ):
                return idx
        return -1

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(_COLUMNS)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return _COLUMNS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        col = index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return row["filename"]
            if col == 1:
                return f"T{row['tier']}"
            if col == 2:
                return human_bytes(row["byte_size"])
            if col == 3:
                return (row.get("mtime_utc") or "")[:19].replace("T", " ")
            if col == 4:
                return ", ".join(p["node_name"] for p in row.get("also_on", []))
        if role == Qt.ItemDataRole.UserRole:
            return row
        if role == Qt.ItemDataRole.ToolTipRole and col == 0:
            rel = f"{row['parent_dir']}/{row['filename']}" if row["parent_dir"] else row["filename"]
            return f"{row['node_name']}: {rel}"
        return None


class AlsoOnPillDelegate(QStyledItemDelegate):
    """Paints clickable rounded presence pills in the ``Also On`` column."""

    pillClicked = Signal(dict)

    def _pill_rects(self, option: QStyleOptionViewItem, peers: list[dict[str, Any]]) -> list[tuple[QRect, dict[str, Any]]]:
        rects: list[tuple[QRect, dict[str, Any]]] = []
        fm = option.fontMetrics
        x = option.rect.left() + 4
        y = option.rect.top() + (option.rect.height() - 20) // 2
        max_x = option.rect.right() - 4
        for peer in peers:
            text = peer["node_name"]
            w = fm.horizontalAdvance(text) + 14
            if x + w > max_x and rects:
                break
            rects.append((QRect(x, y, min(w, max(20, max_x - x)), 20), peer))
            x += w + 4
        return rects

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        self.initStyleOption(option, index)
        row = index.data(Qt.ItemDataRole.UserRole) or {}
        peers = row.get("also_on") or []
        painter.save()
        if option.state & option.state.State_Selected:
            painter.fillRect(option.rect, option.palette.highlight())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        for rect, peer in self._pill_rects(option, peers):
            painter.setBrush(QColor("#2D6CDF"))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 9, 9)
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, peer["node_name"])
        painter.restore()

    def editorEvent(
        self,
        event: QEvent,
        model: QAbstractTableModel,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> bool:
        if event.type() == QEvent.Type.MouseButtonRelease:
            row = index.data(Qt.ItemDataRole.UserRole) or {}
            peers = row.get("also_on") or []
            pos = event.position().toPoint()
            for rect, peer in self._pill_rects(option, peers):
                if rect.contains(pos):
                    self.pillClicked.emit(peer)
                    return True
        return super().editorEvent(event, model, option, index)


class ExplorerView(QWidget):
    """View 1 — Node Explorer."""

    def __init__(self, get_conn, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("explorerView")
        self._get_conn = get_conn
        self._filter_mode = "ALL"
        self._selected_node_id: str | None = None
        self._selected_root_id: str | None = None
        self._selected_parent_dir: str | None = None
        self._current_row: dict[str, Any] | None = None
        self._filter_buttons: dict[str, QPushButton] = {}
        self._tree_items_by_key: dict[tuple[str, str, str], QStandardItem] = {}

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(8, 8, 8, 8)
        root_layout.setSpacing(6)

        # Filter chips + search bar
        bar = QHBoxLayout()
        bar.setSpacing(4)
        for label, mode in _FILTER_CHIPS:
            btn = QPushButton(label, self)
            btn.setCheckable(True)
            btn.setChecked(mode == "ALL")
            btn.setFixedHeight(26)
            btn.clicked.connect(lambda _c=False, m=mode: self._set_filter(m))
            self._filter_buttons[mode] = btn
            bar.addWidget(btn)
        bar.addStretch(1)
        self._search = QLineEdit(self)
        self._search.setPlaceholderText("Search filename or folder...")
        self._search.setMaximumWidth(260)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.reload_table)
        self._search.textChanged.connect(lambda _t: self._search_timer.start())
        bar.addWidget(self._search)
        root_layout.addLayout(bar)

        # 3-pane splitter: Tree | Table | Inspector
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        root_layout.addWidget(splitter, 1)

        # Left: folder tree
        self._tree_model = QStandardItemModel(self)
        self._tree_model.setHorizontalHeaderLabels(["Nodes & Folders"])
        self._tree = QTreeView(splitter)
        self._tree.setModel(self._tree_model)
        self._tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._tree.setUniformRowHeights(True)
        self._tree.setMinimumWidth(220)
        self._tree.clicked.connect(self._on_tree_clicked)

        # Center: virtualized table
        self._table_model = ExplorerTableModel(self)
        self._table = QTableView(splitter)
        self._table.setModel(self._table_model)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setAlternatingRowColors(True)
        self._table.setWordWrap(False)
        self._table.verticalHeader().setVisible(False)
        self._table.verticalHeader().setDefaultSectionSize(30)
        self._table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        hdr = self._table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        hdr.resizeSection(4, 220)

        self._pill_delegate = AlsoOnPillDelegate(self._table)
        self._pill_delegate.pillClicked.connect(self.jump_to_copy)
        self._table.setItemDelegateForColumn(4, self._pill_delegate)
        self._table.selectionModel().currentRowChanged.connect(self._on_row_selected)

        # Right: Inspector Pane
        insp_scroll = QScrollArea(splitter)
        insp_scroll.setWidgetResizable(True)
        insp_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        insp_scroll.setMinimumWidth(280)
        insp_host = QWidget()
        insp_layout = QVBoxLayout(insp_host)
        insp_layout.setContentsMargins(10, 10, 10, 10)
        insp_layout.setSpacing(8)
        insp_layout.addWidget(StrongBodyLabel("Inspector", insp_host))

        self._thumb_label = QLabel("No thumbnail", insp_host)
        self._thumb_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._thumb_label.setFixedHeight(190)
        self._thumb_label.setStyleSheet(
            "border: 1px solid rgba(128,128,128,0.35); border-radius: 6px; "
            "background: rgba(128,128,128,0.08);"
        )
        insp_layout.addWidget(self._thumb_label)

        self._meta_label = BodyLabel("Select a file to inspect.", insp_host)
        self._meta_label.setWordWrap(True)
        self._meta_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        insp_layout.addWidget(self._meta_label)

        self._copies_label = BodyLabel("", insp_host)
        self._copies_label.setWordWrap(True)
        self._copies_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        insp_layout.addWidget(self._copies_label)

        # Phase 1 read-only actions
        for label, slot in (
            ("Reveal in Explorer", self._reveal_in_explorer),
            ("Copy Full Path", self._copy_full_path),
            ("Open in Drive", self._open_in_drive),
            ("Search in Google Photos", self._search_in_photos),
            ("Export Selected CSV", self._export_selected_csv),
        ):
            b = QPushButton(label, insp_host)
            b.clicked.connect(slot)
            insp_layout.addWidget(b)

        insp_layout.addStretch(1)
        insp_scroll.setWidget(insp_host)

        splitter.setSizes([240, 640, 320])
        self._status_label = BodyLabel("", self)
        root_layout.addWidget(self._status_label)

    def refresh_all(self) -> None:
        self._rebuild_tree()
        self.reload_table()

    def _rebuild_tree(self) -> None:
        self._tree.setUpdatesEnabled(False)
        try:
            self._rebuild_tree_inner()
        finally:
            self._tree.setUpdatesEnabled(True)

    def _rebuild_tree_inner(self) -> None:
        self._tree_model.removeRows(0, self._tree_model.rowCount())
        self._tree_items_by_key.clear()
        root_item = self._tree_model.invisibleRootItem()

        all_item = QStandardItem("All Nodes")
        all_item.setData({"type": "all"}, Qt.ItemDataRole.UserRole)
        root_item.appendRow(all_item)

        conn = self._get_conn()
        nodes = conn.execute(
            "SELECT node_id, display_name FROM nodes ORDER BY display_name, node_id"
        ).fetchall()
        tree_data = fetch_node_folder_tree(conn)

        for n in nodes:
            nid = n["node_id"]
            n_item = QStandardItem(n["display_name"])
            n_item.setData({"type": "node", "node_id": nid}, Qt.ItemDataRole.UserRole)
            root_item.appendRow(n_item)

            for rinfo in tree_data.get(nid, []):
                rid = rinfo["root_id"]
                r_item = QStandardItem(rinfo["root_path"])
                r_item.setData(
                    {"type": "root", "node_id": nid, "root_id": rid},
                    Qt.ItemDataRole.UserRole,
                )
                n_item.appendRow(r_item)
                self._tree_items_by_key[(nid, rid, "")] = r_item

                dir_items: dict[str, QStandardItem] = {"": r_item}
                for pdir in rinfo["parent_dirs"]:
                    if not pdir:
                        continue
                    parts = pdir.split("/")
                    cur_path = ""
                    parent_widget = r_item
                    for part in parts:
                        cur_path = f"{cur_path}/{part}" if cur_path else part
                        if cur_path not in dir_items:
                            d_item = QStandardItem(part)
                            d_item.setData(
                                {
                                    "type": "dir",
                                    "node_id": nid,
                                    "root_id": rid,
                                    "parent_dir": cur_path,
                                },
                                Qt.ItemDataRole.UserRole,
                            )
                            parent_widget.appendRow(d_item)
                            dir_items[cur_path] = d_item
                            self._tree_items_by_key[(nid, rid, cur_path)] = d_item
                        parent_widget = dir_items[cur_path]

        self._tree.expandToDepth(1)

    def _set_filter(self, mode: str) -> None:
        self._filter_mode = mode
        for m, btn in self._filter_buttons.items():
            btn.setChecked(m == mode)
        self.reload_table()

    def _on_tree_clicked(self, index: QModelIndex) -> None:
        data = index.data(Qt.ItemDataRole.UserRole) or {}
        t = data.get("type")
        if t == "all":
            self._selected_node_id = None
            self._selected_root_id = None
            self._selected_parent_dir = None
        elif t == "node":
            self._selected_node_id = data["node_id"]
            self._selected_root_id = None
            self._selected_parent_dir = None
        elif t == "root":
            self._selected_node_id = data["node_id"]
            self._selected_root_id = data["root_id"]
            self._selected_parent_dir = None
        elif t == "dir":
            self._selected_node_id = data["node_id"]
            self._selected_root_id = data["root_id"]
            self._selected_parent_dir = data["parent_dir"]
        self.reload_table()

    def reload_table(self) -> None:
        rows = fetch_explorer_rows(
            self._get_conn(),
            node_id=self._selected_node_id,
            root_id=self._selected_root_id,
            parent_dir=self._selected_parent_dir,
            filter_mode=self._filter_mode,
            search_text=self._search.text(),
            limit=5_000,
        )
        self._table_model.set_rows(rows)
        if len(rows) >= 5_000:
            self._status_label.setText(
                f"Showing first {len(rows):,} items — select a folder, filter chip, or search to narrow"
            )
        else:
            self._status_label.setText(f"{len(rows):,} items displayed")

    def jump_to_copy(self, peer: dict[str, Any]) -> None:
        nid = peer["node_id"]
        rid = peer["root_id"]
        pdir = peer["parent_dir"]
        fname = peer["filename"]
        bid = int(peer["blob_id"])

        # Switch filter to ALL so target copy is visible
        self._filter_mode = "ALL"
        for m, btn in self._filter_buttons.items():
            btn.setChecked(m == "ALL")
        self._search.blockSignals(True)
        self._search.clear()
        self._search.blockSignals(False)

        self._selected_node_id = nid
        self._selected_root_id = rid
        self._selected_parent_dir = pdir

        item = self._tree_items_by_key.get((nid, rid, pdir)) or self._tree_items_by_key.get((nid, rid, ""))
        if item is not None:
            idx = self._tree_model.indexFromItem(item)
            self._tree.setCurrentIndex(idx)
            self._tree.scrollTo(idx)

        self.reload_table()
        row_idx = self._table_model.find_row_index(nid, rid, pdir, fname, bid)
        if row_idx >= 0:
            tbl_idx = self._table_model.index(row_idx, 0)
            self._table.selectRow(row_idx)
            self._table.scrollTo(tbl_idx)

    def _on_row_selected(self, current: QModelIndex, _prev: QModelIndex) -> None:
        if not current.isValid():
            self._current_row = None
            return
        row = self._table_model.row_at(current.row())
        self._current_row = row
        if row is None:
            return

        # Thumbnail display (wired for Milestone 1.6)
        thumb = row.get("thumb_path")
        if thumb and Path(thumb).is_file():
            pix = QPixmap(thumb)
            if not pix.isNull():
                self._thumb_label.setPixmap(
                    pix.scaled(
                        self._thumb_label.width() - 8,
                        self._thumb_label.height() - 8,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
            else:
                self._thumb_label.setText("Invalid thumbnail")
        else:
            self._thumb_label.setPixmap(QPixmap())
            self._thumb_label.setText("No thumbnail")

        rel = f"{row['parent_dir']}/{row['filename']}" if row["parent_dir"] else row["filename"]
        meta_extra = ""
        try:
            meta = json.loads(row.get("meta_json") or "{}")
            if meta.get("albums"):
                meta_extra = f"\nAlbums: {', '.join(meta['albums'])}"
        except (TypeError, ValueError):
            pass

        self._meta_label.setText(
            f"Name: {row['filename']}\n"
            f"Node: {row['node_name']} ({row['connector_type']})\n"
            f"Path: {rel}\n"
            f"Kind: {row['kind']}  •  Tier {row['tier']}  •  {row['blob_status']}\n"
            f"Size: {human_bytes(row['byte_size'])} ({row['byte_size']} B)\n"
            f"SHA-256: {row.get('sha256') or '-'}\n"
            f"MD5: {row.get('md5') or '-'}\n"
            f"CRC32: {row.get('crc32') or '-'}{meta_extra}"
        )

        copies = fetch_copies_for_blob(self._get_conn(), int(row["blob_id"]))
        lines = [f"Known Copies ({len(copies)}):"]
        for c in copies:
            c_rel = f"{c['parent_dir']}/{c['filename']}" if c["parent_dir"] else c["filename"]
            lines.append(f"• {c['node_name']} [{c['root_path']}]: {c_rel}")
        self._copies_label.setText("\n".join(lines))

    def _full_path(self, row: dict[str, Any]) -> str:
        if row["parent_dir"]:
            return str(Path(row["root_path"]) / Path(*row["parent_dir"].split("/")) / row["filename"])
        return str(Path(row["root_path"]) / row["filename"])

    def _reveal_in_explorer(self) -> None:
        if not self._current_row or self._current_row["connector_type"] != "LOCAL_FS":
            return
        full = self._full_path(self._current_row)
        subprocess.Popen(["explorer.exe", f"/select,{full}"])

    def _copy_full_path(self) -> None:
        if not self._current_row:
            return
        QGuiApplication.clipboard().setText(self._full_path(self._current_row))

    def _open_in_drive(self) -> None:
        if not self._current_row:
            return
        try:
            meta = json.loads(self._current_row.get("meta_json") or "{}")
            link = meta.get("web_view_link")
            if link:
                webbrowser.open(link)
                return
        except (TypeError, ValueError):
            pass
        rid = self._current_row.get("remote_id")
        if self._current_row["connector_type"] == "GDRIVE" and rid:
            webbrowser.open(f"https://drive.google.com/file/d/{quote(rid)}/view")

    def _search_in_photos(self) -> None:
        if not self._current_row:
            return
        q = quote(self._current_row["filename"])
        webbrowser.open(f"https://photos.google.com/search/{q}")

    def _export_selected_csv(self) -> None:
        if not self._current_row:
            return
        dest, _ = QFileDialog.getSaveFileName(
            self, "Export Selected CSV", "atlas_export.csv", "CSV Files (*.csv)"
        )
        if not dest:
            return
        r = self._current_row
        with open(dest, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["node_name", "root_path", "parent_dir", "filename", "kind", "tier", "byte_size", "sha256", "crc32", "status"])
            writer.writerow([r["node_name"], r["root_path"], r["parent_dir"], r["filename"], r["kind"], r["tier"], r["byte_size"], r.get("sha256"), r.get("crc32"), r["blob_status"]])
