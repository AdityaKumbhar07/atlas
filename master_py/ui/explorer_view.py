"""View 1 — Node Explorer controller bound to Qt Designer ``ui_explorer_view.py`` (Milestone 1.5C)."""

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
    QPoint,
    QRect,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QImage,
    QPainter,
    QPixmap,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from master_py.db.connection import get_connection
from master_py.db.repository import find_overlapping_roots_for_node
from master_py.ui.ext_taxonomy import TEXT_PREVIEW_EXTENSIONS, classify_extension, normalize_ext
from master_py.ui.generated.ui_explorer_view import Ui_ExplorerViewForm
from master_py.ui.queries import (
    COPY_STATUS_OPTIONS,
    DATE_RANGE_OPTIONS,
    SIZE_RANGE_OPTIONS,
    FacetFilterState,
    compute_facet_counts,
    fetch_blob_history_events,
    fetch_copies_for_blob,
    fetch_explorer_rows,
    fetch_node_folder_tree,
    fetch_pdf_page_count,
    fetch_text_snippet,
    human_bytes,
)
from master_py.ui.workers import FunctionWorker

_COLUMNS = ("Filename", "Family", "Size", "Modified", "Also On")
_INSPECTOR_DEBOUNCE_MS = 40
_IMAGE_PREVIEW_EXTS = frozenset(
    {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".avif"}
)


def _soft_wrap(text: str, chunk: int = 18) -> str:
    """Insert zero-width break chars inside long unbroken strings so QLabel wraps cleanly."""
    if not text:
        return text
    out_lines: list[str] = []
    for line in text.splitlines():
        tokens: list[str] = []
        for tok in line.split(" "):
            if len(tok) <= chunk:
                tokens.append(tok)
                continue
            parts: list[str] = []
            run = 0
            for ch in tok:
                parts.append(ch)
                run += 1
                if ch in ("/", "\\", "_", "-", ".") or run >= chunk:
                    parts.append("\u200b")
                    run = 0
            tokens.append("".join(parts))
        out_lines.append(" ".join(tokens))
    return "\n".join(out_lines)


class _CollapsibleSection(QWidget):
    """Lightweight collapsible sidebar section holding facet checkboxes."""

    def __init__(self, title: str, *, expanded: bool = True, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 2)
        outer.setSpacing(2)

        self.toggle_btn = QToolButton(self)
        self.toggle_btn.setText(title)
        self.toggle_btn.setCheckable(True)
        self.toggle_btn.setChecked(expanded)
        self.toggle_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggle_btn.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        self.toggle_btn.setStyleSheet(
            "QToolButton { border: none; font-weight: 600; text-align: left; padding: 3px 2px; }"
        )
        self.toggle_btn.toggled.connect(self._on_toggled)
        outer.addWidget(self.toggle_btn)

        self.body = QWidget(self)
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(10, 0, 2, 4)
        self.body_layout.setSpacing(2)
        self.body.setVisible(expanded)
        outer.addWidget(self.body)

    def _on_toggled(self, checked: bool) -> None:
        self.toggle_btn.setArrowType(
            Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow
        )
        self.body.setVisible(checked)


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
                fam = row.get("family") or classify_extension(row.get("ext"))
                ext = row.get("ext") or ""
                return f"{fam} ({ext})" if ext else fam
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

    def _pill_rects(
        self, option: QStyleOptionViewItem, peers: list[dict[str, Any]]
    ) -> list[tuple[QRect, dict[str, Any]]]:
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


def _load_preview_payload(row: dict[str, Any]) -> dict[str, Any]:
    """Run off the GUI thread: returns image/PDF-page-1/text-snippet preview payload."""
    result: dict[str, Any] = {"mode": "none", "image": None, "text": None, "pages": None}
    thumb = row.get("thumb_path")
    if thumb and Path(thumb).is_file():
        img = QImage(str(thumb))
        if not img.isNull():
            result["mode"] = "image"
            result["image"] = img

    if row.get("connector_type") == "LOCAL_FS":
        if row.get("parent_dir"):
            local_path = (
                Path(row["root_path"]) / Path(*row["parent_dir"].split("/")) / row["filename"]
            )
        else:
            local_path = Path(row["root_path"]) / row["filename"]
        ext = normalize_ext(row.get("ext") or local_path.suffix)
        if local_path.is_file():
            if ext == ".pdf":
                result["pages"] = fetch_pdf_page_count(local_path)
                if result["image"] is None:
                    try:
                        import fitz

                        with fitz.open(local_path) as doc:
                            if doc.page_count > 0:
                                pix = doc[0].get_pixmap(dpi=110, alpha=False)
                                qimg = QImage(
                                    pix.samples,
                                    pix.width,
                                    pix.height,
                                    pix.stride,
                                    QImage.Format.Format_RGB888,
                                ).copy()
                                result["mode"] = "image"
                                result["image"] = qimg
                    except Exception:
                        pass
            elif ext in _IMAGE_PREVIEW_EXTS and result["image"] is None:
                img = QImage(str(local_path))
                if not img.isNull():
                    result["mode"] = "image"
                    result["image"] = img
            elif ext in TEXT_PREVIEW_EXTENSIONS and result["image"] is None:
                snippet = fetch_text_snippet(local_path, max_chars=400)
                if snippet:
                    result["mode"] = "text"
                    result["text"] = snippet
    return result


class ExplorerView(QWidget):
    """View 1 — Node Explorer with dynamic faceted sidebar & debounced Inspector."""

    syncNodeRequested = Signal(str)
    syncRootRequested = Signal(str, str)

    def __init__(
        self,
        get_conn,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("explorerView")
        self.ui = Ui_ExplorerViewForm()
        self.ui.setupUi(self)

        self._get_conn = get_conn
        self._db_path = Path(db_path) if db_path is not None else None
        self._query_gen: int = 0
        self._facet_state = FacetFilterState()
        self._current_row: dict[str, Any] | None = None
        self._selected_node_id: str | None = None
        self._selected_root_id: str | None = None
        self._selected_parent_dir: str | None = None
        self._tree_items_by_key: dict[tuple[str, str, str], QStandardItem] = {}
        self._family_expanded: dict[str, bool] = {}
        self._node_names: dict[str, str] = {}
        self._volume_names: dict[str, str] = {}

        # Monotonic generation counter + 40ms debounce timer for Inspector
        self._selection_gen: int = 0
        self._pending_row: dict[str, Any] | None = None
        self._active_workers: set[FunctionWorker] = set()
        self._pool = QThreadPool.globalInstance()
        self._inspector_timer = QTimer(self)
        self._inspector_timer.setSingleShot(True)
        self._inspector_timer.setInterval(_INSPECTOR_DEBOUNCE_MS)
        self._inspector_timer.timeout.connect(self._flush_inspector)

        # Search debounce
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self._on_search_changed)
        self.ui.searchEdit.textChanged.connect(lambda _t: self._search_timer.start())
        self.ui.resetAllBtn.clicked.connect(self.reset_all_filters)

        # Tree model & context menu
        self._tree_model = QStandardItemModel(self)
        self._tree_model.setHorizontalHeaderLabels(["Nodes & Folders"])
        self.ui.treeView.setModel(self._tree_model)
        self.ui.treeView.clicked.connect(self._on_tree_clicked)
        self.ui.treeView.customContextMenuRequested.connect(self._on_tree_context_menu)

        # Table model
        self._table_model = ExplorerTableModel(self)
        self.ui.tableView.setModel(self._table_model)
        self.ui.tableView.verticalHeader().setVisible(False)
        self.ui.tableView.verticalHeader().setDefaultSectionSize(30)
        self.ui.tableView.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        hdr = self.ui.tableView.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        hdr.resizeSection(4, 200)

        self._pill_delegate = AlsoOnPillDelegate(self.ui.tableView)
        self._pill_delegate.pillClicked.connect(self.jump_to_copy)
        self.ui.tableView.setItemDelegateForColumn(4, self._pill_delegate)
        self.ui.tableView.selectionModel().currentRowChanged.connect(self._on_row_selected)

        # Style preview & badge labels + prevent horizontal overflow in Inspector
        self.ui.facetHost.setMinimumWidth(0)
        self.ui.inspectorHost.setMinimumWidth(0)
        self.ui.thumbLabel.setMinimumWidth(0)
        for lbl in (
            self.ui.identityLabel,
            self.ui.historyLabel,
            self.ui.projectBadgeLabel,
        ):
            lbl.setWordWrap(True)
            lbl.setSizePolicy(
                QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
            )
            lbl.setMinimumWidth(0)
        self.ui.thumbLabel.setStyleSheet(
            "border: 1px solid rgba(128,128,128,0.35); border-radius: 6px; "
            "background: rgba(128,128,128,0.08); padding: 6px;"
        )
        self.ui.projectBadgeLabel.setStyleSheet(
            "background: #5C3D99; color: #FFFFFF; border-radius: 5px; "
            "padding: 3px 8px; font-weight: 600;"
        )

        # Smooth non-opaque splitter drag + pixel scrolling
        self.ui.mainSplitter.setOpaqueResize(False)
        self.ui.tableView.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.ui.tableView.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.ui.treeView.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)

        # Inspector action buttons
        self.ui.copyShaBtn.clicked.connect(self._copy_sha256)
        self.ui.revealBtn.clicked.connect(self._reveal_in_explorer)
        self.ui.copyPathBtn.clicked.connect(self._copy_full_path)
        self.ui.openDriveBtn.clicked.connect(self._open_in_drive)
        self.ui.searchPhotosBtn.clicked.connect(self._search_in_photos)
        self.ui.exportCsvBtn.clicked.connect(self._export_selected_csv)

        # Enforce exact layout stretch so splitter fills full window height
        self.ui.rootLayout.setStretch(0, 0)
        self.ui.rootLayout.setStretch(1, 1)
        self.ui.rootLayout.setStretch(2, 0)
        self.ui.topBarLayout.setStretch(0, 0)
        self.ui.topBarLayout.setStretch(1, 1)
        self.ui.topBarLayout.setStretch(2, 0)
        self.ui.resetAllBtn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.ui.statusLabel.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.ui.mainSplitter.setStretchFactor(0, 1)
        self.ui.mainSplitter.setStretchFactor(1, 1)
        self.ui.mainSplitter.setStretchFactor(2, 3)
        self.ui.mainSplitter.setStretchFactor(3, 2)
        self.ui.mainSplitter.setSizes([185, 225, 510, 290])

        # Facet sidebar sections container (escape '&' as '&&' so Qt never hides mnemonics)
        self._sec_nodes = _CollapsibleSection("Nodes && Volumes", expanded=True, parent=self.ui.facetHost)
        self._sec_types = _CollapsibleSection("File Family && Extensions", expanded=True, parent=self.ui.facetHost)
        self._sec_status = _CollapsibleSection("Copy Status", expanded=True, parent=self.ui.facetHost)
        self._sec_size = _CollapsibleSection("Size Range", expanded=False, parent=self.ui.facetHost)
        self._sec_date = _CollapsibleSection("Date Range", expanded=False, parent=self.ui.facetHost)
        self._sec_scope = _CollapsibleSection("Scope Flags", expanded=True, parent=self.ui.facetHost)
        for sec in (
            self._sec_nodes,
            self._sec_types,
            self._sec_status,
            self._sec_size,
            self._sec_date,
            self._sec_scope,
        ):
            self.ui.facetLayout.addWidget(sec)
        self.ui.facetLayout.addStretch(1)

        # Convenience aliases for existing tests / external callers
        self._table = self.ui.tableView
        self._tree = self.ui.treeView
        self._search = self.ui.searchEdit
        self._status_label = self.ui.statusLabel

    def refresh_all(self) -> None:
        self._rebuild_tree()
        self.reload_table()

    def _clear_layout(self, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _rebuild_tree(self) -> None:
        self.ui.treeView.setUpdatesEnabled(False)
        try:
            self._rebuild_tree_inner()
        finally:
            self.ui.treeView.setUpdatesEnabled(True)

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
                label = rinfo["root_path"]
                if rinfo.get("is_subscope"):
                    label = f"{label}  [sub-scope]"
                r_item = QStandardItem(label)
                if rinfo.get("is_subscope") and rinfo.get("parent_root_path"):
                    r_item.setToolTip(
                        f"Sub-scope of {rinfo['parent_root_path']} (volume-keyed, zero fake dupes)"
                    )
                r_item.setData(
                    {"type": "root", "node_id": nid, "root_id": rid, "root_info": rinfo},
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

        self.ui.treeView.expandToDepth(1)

    def _on_tree_context_menu(self, pos: QPoint) -> None:
        idx = self.ui.treeView.indexAt(pos)
        if not idx.isValid():
            return
        data = idx.data(Qt.ItemDataRole.UserRole) or {}
        t = data.get("type")
        if t not in ("node", "root"):
            return
        menu = QMenu(self)
        if t == "root":
            nid = data["node_id"]
            rid = data["root_id"]
            act_root = menu.addAction("Sync This Root Only")
            act_root.triggered.connect(lambda: self.syncRootRequested.emit(nid, rid))
            act_node = menu.addAction("Sync Entire Node")
            act_node.triggered.connect(lambda: self.syncNodeRequested.emit(nid))
        else:
            nid = data["node_id"]
            act_node = menu.addAction("Sync Entire Node")
            act_node.triggered.connect(lambda: self.syncNodeRequested.emit(nid))
        menu.exec(self.ui.treeView.viewport().mapToGlobal(pos))

    def _on_search_changed(self) -> None:
        self._facet_state.search_text = self.ui.searchEdit.text()
        self.reload_table()

    def _on_tree_clicked(self, index: QModelIndex) -> None:
        data = index.data(Qt.ItemDataRole.UserRole) or {}
        t = data.get("type")
        if t == "all":
            self._selected_node_id = None
            self._selected_root_id = None
            self._selected_parent_dir = None
            self._facet_state.node_ids.clear()
            self._facet_state.root_id = None
            self._facet_state.parent_dir = None
        elif t == "node":
            self._selected_node_id = data["node_id"]
            self._selected_root_id = None
            self._selected_parent_dir = None
            self._facet_state.node_ids = {data["node_id"]}
            self._facet_state.root_id = None
            self._facet_state.parent_dir = None
        elif t == "root":
            self._selected_node_id = data["node_id"]
            self._selected_root_id = data["root_id"]
            self._selected_parent_dir = None
            self._facet_state.node_ids = {data["node_id"]}
            self._facet_state.root_id = data["root_id"]
            self._facet_state.parent_dir = None
        elif t == "dir":
            self._selected_node_id = data["node_id"]
            self._selected_root_id = data["root_id"]
            self._selected_parent_dir = data["parent_dir"]
            self._facet_state.node_ids = {data["node_id"]}
            self._facet_state.root_id = data["root_id"]
            self._facet_state.parent_dir = data["parent_dir"]
        self.reload_table()

    def reset_all_filters(self) -> None:
        self._facet_state.clear(keep_tree=False)
        self._selected_node_id = None
        self._selected_root_id = None
        self._selected_parent_dir = None
        self.ui.searchEdit.blockSignals(True)
        self.ui.searchEdit.clear()
        self.ui.searchEdit.blockSignals(False)
        self.reload_table()

    def _toggle_facet_value(self, group_set: set[str], value: str, checked: bool) -> None:
        if checked:
            group_set.add(value)
        else:
            group_set.discard(value)
        self.reload_table()

    def _toggle_scope_flag(self, attr: str, checked: bool) -> None:
        setattr(self._facet_state, attr, checked)
        self.reload_table()

    def _remove_pill(self, group: str, value: str) -> None:
        self._facet_state.remove_pill(group, value)
        if group == "search":
            self.ui.searchEdit.blockSignals(True)
            self.ui.searchEdit.clear()
            self.ui.searchEdit.blockSignals(False)
        self.reload_table()

    def _rebuild_active_pills(self) -> None:
        self.ui.activePillsHost.setUpdatesEnabled(False)
        try:
            self._clear_layout(self.ui.activePillsLayout)
            pills = self._facet_state.active_pills(
                node_names=self._node_names,
                volume_names=self._volume_names,
            )
            for group, value, label in pills:
                esc_label = label.replace("&", "&&")
                btn = QPushButton(f"{esc_label}  ×", self.ui.activePillsHost)
                btn.setFixedHeight(24)
                btn.setSizePolicy(
                    QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
                )
                btn.setStyleSheet(
                    "QPushButton { background: #2D6CDF; color: #FFFFFF; border: none; "
                    "border-radius: 11px; padding: 2px 10px; font-size: 12px; }"
                    "QPushButton:hover { background: #2457B8; }"
                )
                btn.clicked.connect(
                    lambda _c=False, g=group, v=value: self._remove_pill(g, v)
                )
                self.ui.activePillsLayout.addWidget(btn)
            self.ui.activePillsLayout.addStretch(1)
            self.ui.resetAllBtn.setEnabled(
                bool(pills or self._facet_state.root_id or self._facet_state.parent_dir)
            )
        finally:
            self.ui.activePillsHost.setUpdatesEnabled(True)

    def _rebuild_facets(self, counts: dict[str, Any]) -> None:
        self.ui.facetHost.setUpdatesEnabled(False)
        try:
            self._rebuild_facets_inner(counts)
        finally:
            self.ui.facetHost.setUpdatesEnabled(True)

    def _rebuild_facets_inner(self, counts: dict[str, Any]) -> None:
        # 1. Nodes & Volumes
        self._clear_layout(self._sec_nodes.body_layout)
        self._node_names.clear()
        self._volume_names.clear()
        for n in counts["nodes"]:
            nid = n["node_id"]
            self._node_names[nid] = n["display_name"]
            checked = nid in self._facet_state.node_ids
            safe_name = n["display_name"].replace("&", "&&")
            cb = QCheckBox(f"{safe_name} ({n['count']:,})", self._sec_nodes.body)
            cb.setChecked(checked)
            cb.setEnabled(n["count"] > 0 or checked)
            cb.toggled.connect(
                lambda c, target=nid: self._toggle_facet_value(self._facet_state.node_ids, target, c)
            )
            self._sec_nodes.body_layout.addWidget(cb)
        # Disambiguate volume labels when multiple volumes share the same mount point (e.g. "My Drive")
        mount_counts: dict[str, int] = {}
        for v in counts["volumes"]:
            mp = v["last_mount_point"] or v["volume_fingerprint"]
            mount_counts[mp] = mount_counts.get(mp, 0) + 1
        for v in counts["volumes"]:
            vid = v["volume_id"]
            mp = v["last_mount_point"] or v["volume_fingerprint"]
            owner = v.get("owner_name")
            if mount_counts.get(mp, 0) > 1 and owner:
                label = f"{mp} ({owner})"
            else:
                label = mp
            self._volume_names[vid] = label
            checked = vid in self._facet_state.volume_ids
            safe_lbl = label.replace("&", "&&")
            cb = QCheckBox(f"Vol: {safe_lbl} ({v['count']:,})", self._sec_nodes.body)
            cb.setChecked(checked)
            cb.setEnabled(v["count"] > 0 or checked)
            cb.toggled.connect(
                lambda c, target=vid: self._toggle_facet_value(self._facet_state.volume_ids, target, c)
            )
            self._sec_nodes.body_layout.addWidget(cb)

        # 2. Dynamic File Family & Exact Extensions
        self._clear_layout(self._sec_types.body_layout)
        for fam_info in counts["families"]:
            fam = fam_info["family"]
            fam_cnt = fam_info["count"]
            fam_checked = fam in self._facet_state.families
            expanded = self._family_expanded.get(
                fam, any(e["ext"] in self._facet_state.extensions for e in fam_info["extensions"])
            )
            row_host = QWidget(self._sec_types.body)
            row_l = QHBoxLayout(row_host)
            row_l.setContentsMargins(0, 0, 0, 0)
            row_l.setSpacing(2)

            arrow = QToolButton(row_host)
            arrow.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
            arrow.setStyleSheet("QToolButton { border: none; padding: 0px; }")
            row_l.addWidget(arrow)

            safe_fam = fam.replace("&", "&&")
            fam_cb = QCheckBox(f"{safe_fam} ({fam_cnt:,})", row_host)
            fam_cb.setChecked(fam_checked)
            fam_cb.setEnabled(fam_cnt > 0 or fam_checked)
            fam_cb.toggled.connect(
                lambda c, f=fam: self._toggle_facet_value(self._facet_state.families, f, c)
            )
            row_l.addWidget(fam_cb, 1)
            self._sec_types.body_layout.addWidget(row_host)

            ext_box = QWidget(self._sec_types.body)
            ext_l = QVBoxLayout(ext_box)
            ext_l.setContentsMargins(18, 0, 0, 2)
            ext_l.setSpacing(1)
            for ext_info in fam_info["extensions"]:
                ext_val = ext_info["ext"]
                e_cnt = ext_info["count"]
                e_checked = ext_val in self._facet_state.extensions
                ecb = QCheckBox(f"{ext_info['label']} ({e_cnt:,})", ext_box)
                ecb.setChecked(e_checked)
                ecb.setEnabled(e_cnt > 0 or e_checked)
                ecb.toggled.connect(
                    lambda c, ev=ext_val: self._toggle_facet_value(self._facet_state.extensions, ev, c)
                )
                ext_l.addWidget(ecb)
            ext_box.setVisible(expanded)
            self._sec_types.body_layout.addWidget(ext_box)

            def _toggle_fam_expand(
                _checked=False, f=fam, box=ext_box, arr=arrow
            ) -> None:
                now_vis = not box.isVisible()
                self._family_expanded[f] = now_vis
                box.setVisible(now_vis)
                arr.setArrowType(Qt.ArrowType.DownArrow if now_vis else Qt.ArrowType.RightArrow)

            arrow.clicked.connect(_toggle_fam_expand)

        # 3. Copy Status
        self._clear_layout(self._sec_status.body_layout)
        for key, lbl in COPY_STATUS_OPTIONS:
            cnt = counts["copy_statuses"].get(key, 0)
            checked = key in self._facet_state.copy_statuses
            cb = QCheckBox(f"{lbl} ({cnt:,})", self._sec_status.body)
            cb.setChecked(checked)
            cb.setEnabled(cnt > 0 or checked)
            cb.toggled.connect(
                lambda c, k=key: self._toggle_facet_value(self._facet_state.copy_statuses, k, c)
            )
            self._sec_status.body_layout.addWidget(cb)

        # 4. Size Range
        self._clear_layout(self._sec_size.body_layout)
        for key, lbl, _lo, _hi in SIZE_RANGE_OPTIONS:
            cnt = counts["size_ranges"].get(key, 0)
            checked = key in self._facet_state.size_ranges
            cb = QCheckBox(f"{lbl} ({cnt:,})", self._sec_size.body)
            cb.setChecked(checked)
            cb.setEnabled(cnt > 0 or checked)
            cb.toggled.connect(
                lambda c, k=key: self._toggle_facet_value(self._facet_state.size_ranges, k, c)
            )
            self._sec_size.body_layout.addWidget(cb)

        # 5. Date Range
        self._clear_layout(self._sec_date.body_layout)
        for key, lbl in DATE_RANGE_OPTIONS:
            cnt = counts["date_ranges"].get(key, 0)
            checked = key in self._facet_state.date_ranges
            cb = QCheckBox(f"{lbl} ({cnt:,})", self._sec_date.body)
            cb.setChecked(checked)
            cb.setEnabled(cnt > 0 or checked)
            cb.toggled.connect(
                lambda c, k=key: self._toggle_facet_value(self._facet_state.date_ranges, k, c)
            )
            self._sec_date.body_layout.addWidget(cb)

        # 6. Scope Flags
        self._clear_layout(self._sec_scope.body_layout)
        proj_cnt = counts["scope_counts"]["project_internals"]
        trash_cnt = counts["scope_counts"]["trashed"]
        cb_proj = QCheckBox(f"Hide Project Internals ({proj_cnt:,})", self._sec_scope.body)
        cb_proj.setChecked(self._facet_state.hide_project_internals)
        cb_proj.toggled.connect(lambda c: self._toggle_scope_flag("hide_project_internals", c))
        self._sec_scope.body_layout.addWidget(cb_proj)

        cb_trash = QCheckBox(f"Hide Trashed ({trash_cnt:,})", self._sec_scope.body)
        cb_trash.setChecked(self._facet_state.hide_trashed)
        cb_trash.toggled.connect(lambda c: self._toggle_scope_flag("hide_trashed", c))
        self._sec_scope.body_layout.addWidget(cb_trash)

    def _snapshot_facet_state(self) -> FacetFilterState:
        st = self._facet_state
        return FacetFilterState(
            node_ids=set(st.node_ids),
            volume_ids=set(st.volume_ids),
            families=set(st.families),
            extensions=set(st.extensions),
            copy_statuses=set(st.copy_statuses),
            size_ranges=set(st.size_ranges),
            date_ranges=set(st.date_ranges),
            hide_project_internals=st.hide_project_internals,
            hide_trashed=st.hide_trashed,
            search_text=st.search_text,
            root_id=st.root_id,
            parent_dir=st.parent_dir,
        )

    def _apply_reload_result(
        self, counts: dict[str, Any], rows: list[dict[str, Any]]
    ) -> None:
        self._rebuild_facets(counts)
        self._rebuild_active_pills()
        self._table_model.set_rows(rows)
        if len(rows) >= 5_000:
            self.ui.statusLabel.setText(
                f"Showing first {len(rows):,} items — narrow with filters or search"
            )
        else:
            self.ui.statusLabel.setText(f"{len(rows):,} items displayed")

    def reload_table(self, *, sync: bool = False) -> None:
        self._query_gen += 1
        gen = self._query_gen
        # Immediately refresh active pill strip so UI feels instant
        self._rebuild_active_pills()

        if sync or self._db_path is None:
            conn = self._get_conn()
            counts = compute_facet_counts(conn, self._facet_state)
            rows = fetch_explorer_rows(conn, facet_state=self._facet_state, limit=5_000)
            self._apply_reload_result(counts, rows)
            return

        self.ui.statusLabel.setText("Updating filters…")
        db_path = self._db_path
        state_copy = self._snapshot_facet_state()

        def _query() -> tuple[dict[str, Any], list[dict[str, Any]]]:
            wconn = get_connection(db_path)
            try:
                counts = compute_facet_counts(wconn, state_copy)
                rows = fetch_explorer_rows(wconn, facet_state=state_copy, limit=5_000)
                return counts, rows
            finally:
                wconn.close()

        worker = FunctionWorker(_query)
        self._active_workers.add(worker)

        def _on_done(payload: tuple[dict[str, Any], list[dict[str, Any]]], target_gen: int = gen) -> None:
            self._active_workers.discard(worker)
            if target_gen != self._query_gen:
                return  # stale filter query discarded
            counts, rows = payload
            self._apply_reload_result(counts, rows)

        def _on_err(err: str, target_gen: int = gen) -> None:
            self._active_workers.discard(worker)
            if target_gen != self._query_gen:
                return
            self.ui.statusLabel.setText(f"Filter error: {err.splitlines()[0]}")

        worker.signals.finished.connect(_on_done)
        worker.signals.error.connect(_on_err)
        self._pool.start(worker)

    def jump_to_copy(self, peer: dict[str, Any]) -> None:
        nid = peer["node_id"]
        rid = peer["root_id"]
        pdir = peer["parent_dir"]
        fname = peer["filename"]
        bid = int(peer["blob_id"])

        self._facet_state.clear(keep_tree=False)
        self._facet_state.node_ids = {nid}
        self._facet_state.root_id = rid
        self._facet_state.parent_dir = pdir
        self._selected_node_id = nid
        self._selected_root_id = rid
        self._selected_parent_dir = pdir

        self.ui.searchEdit.blockSignals(True)
        self.ui.searchEdit.clear()
        self.ui.searchEdit.blockSignals(False)

        item = self._tree_items_by_key.get((nid, rid, pdir)) or self._tree_items_by_key.get((nid, rid, ""))
        if item is not None:
            idx = self._tree_model.indexFromItem(item)
            self.ui.treeView.setCurrentIndex(idx)
            self.ui.treeView.scrollTo(idx)

        self.reload_table(sync=True)
        row_idx = self._table_model.find_row_index(nid, rid, pdir, fname, bid)
        if row_idx >= 0:
            tbl_idx = self._table_model.index(row_idx, 0)
            self.ui.tableView.selectRow(row_idx)
            self.ui.tableView.scrollTo(tbl_idx)

    # ------------------------------------------------------------------
    # Comprehensive Debounced Inspector Pane (selection_gen + 40ms timer)
    # ------------------------------------------------------------------

    def _on_row_selected(self, current: QModelIndex, _prev: QModelIndex) -> None:
        self._selection_gen += 1
        if not current.isValid():
            self._current_row = None
            self._pending_row = None
            self._inspector_timer.stop()
            return
        self._pending_row = self._table_model.row_at(current.row())
        self._inspector_timer.start()

    def _flush_inspector(self) -> None:
        row = self._pending_row
        gen = self._selection_gen
        if row is None:
            return
        self._populate_inspector(gen, row)

    def _populate_inspector(
        self, gen: int, row: dict[str, Any], *, page_count: int | None = None
    ) -> None:
        if gen != self._selection_gen:
            return
        self._current_row = row

        # Project bundle badge
        if row.get("is_project_internal"):
            pr = row.get("project_root") or "(root)"
            self.ui.projectBadgeLabel.setText(f"Project Bundle Internal  •  {pr}")
            self.ui.projectBadgeLabel.setVisible(True)
        else:
            self.ui.projectBadgeLabel.setVisible(False)

        rel = f"{row['parent_dir']}/{row['filename']}" if row["parent_dir"] else row["filename"]
        fam = row.get("family") or classify_extension(row.get("ext"))
        dims = ""
        if row.get("width") and row.get("height"):
            dims = f"{row['width']} × {row['height']} px"
        elif page_count is not None:
            dims = f"{page_count} page(s)"

        meta_extra = ""
        try:
            meta = json.loads(row.get("meta_json") or "{}")
            if meta.get("albums"):
                meta_extra += f"\nAlbums: {', '.join(meta['albums'])}"
            if meta.get("is_edited"):
                meta_extra += "\nFlag: Edited copy"
        except (TypeError, ValueError):
            pass

        lines = [
            f"Name: {row['filename']}",
            f"Ext / Family: {row.get('ext') or '(no ext)'}  •  {fam}",
            f"Node: {row['node_name']} ({row['connector_type']})",
            f"Path: {rel}",
            f"Kind: {row['kind']}  •  {row['blob_status']}",
            f"Size: {human_bytes(row['byte_size'])} ({row['byte_size']} B)",
        ]
        if dims:
            lines.append(f"Dimensions / Pages: {dims}")
        lines.extend(
            [
                f"SHA-256: {row.get('sha256') or '-'}",
                f"MD5: {row.get('md5') or '-'}",
                f"CRC32: {row.get('crc32') or '-'}",
                f"Modified: {row.get('mtime_utc') or '-'}",
                f"Captured: {row.get('captured_utc') or '-'}",
            ]
        )
        self.ui.identityLabel.setText(_soft_wrap("\n".join(lines) + meta_extra))
        self.ui.copyShaBtn.setEnabled(bool(row.get("sha256")))

        # All Copies Across Nodes with direct [Jump] / [Reveal] / [Open Link]
        self._clear_layout(self.ui.copiesLayout)
        copies = fetch_copies_for_blob(self._get_conn(), int(row["blob_id"]))
        for c in copies:
            c_rel = f"{c['parent_dir']}/{c['filename']}" if c["parent_dir"] else c["filename"]
            card = QWidget(self.ui.copiesContainer)
            card.setMinimumWidth(0)
            card.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
            )
            cl = QVBoxLayout(card)
            cl.setContentsMargins(4, 4, 4, 4)
            cl.setSpacing(3)
            lbl = QLabel(_soft_wrap(f"• {c['node_name']}: {c_rel}"), card)
            lbl.setWordWrap(True)
            lbl.setSizePolicy(
                QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum
            )
            lbl.setMinimumWidth(0)
            cl.addWidget(lbl)

            btn_row = QHBoxLayout()
            btn_row.setSpacing(4)
            b_jump = QPushButton("Jump", card)
            b_jump.setFixedHeight(22)
            b_jump.clicked.connect(lambda _c=False, copy=c: self.jump_to_copy(copy))
            btn_row.addWidget(b_jump)

            if c["connector_type"] == "LOCAL_FS":
                b_rev = QPushButton("Reveal", card)
                b_rev.setFixedHeight(22)
                b_rev.clicked.connect(lambda _c=False, copy=c: self._reveal_copy(copy))
                btn_row.addWidget(b_rev)
            elif c["connector_type"] == "GDRIVE" or c.get("meta_json"):
                link = self._extract_open_link(c)
                if link:
                    b_open = QPushButton("Open Link", card)
                    b_open.setFixedHeight(22)
                    b_open.clicked.connect(lambda _c=False, u=link: webbrowser.open(u))
                    btn_row.addWidget(b_open)
            btn_row.addStretch(1)
            cl.addLayout(btn_row)
            self.ui.copiesLayout.addWidget(card)

        # Last 5 history_events
        hist = fetch_blob_history_events(self._get_conn(), int(row["blob_id"]), limit=5)
        if hist:
            h_lines = [
                f"• [{h['event_type']}] {(h.get('event_utc') or '')[:19].replace('T', ' ')} — {h.get('node_name') or h['node_id'][:8]}: {h['path']}"
                for h in hist
            ]
            self.ui.historyLabel.setText(_soft_wrap("\n".join(h_lines)))
        else:
            self.ui.historyLabel.setText("No history events yet.")

        # Reset preview and dispatch async worker guarded by selection_gen
        self.ui.thumbLabel.setPixmap(QPixmap())
        self.ui.thumbLabel.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.ui.thumbLabel.setText("Loading preview…")

        worker = FunctionWorker(_load_preview_payload, dict(row))
        self._active_workers.add(worker)

        def _on_preview(payload: dict[str, Any], target_gen: int = gen, target_row: dict[str, Any] = row) -> None:
            self._active_workers.discard(worker)
            if target_gen != self._selection_gen:
                return  # stale result discarded!
            self._apply_preview(payload, target_row)

        def _on_err(_err: str, target_gen: int = gen) -> None:
            self._active_workers.discard(worker)
            if target_gen != self._selection_gen:
                return
            self.ui.thumbLabel.setPixmap(QPixmap())
            self.ui.thumbLabel.setText("No preview")

        worker.signals.finished.connect(_on_preview)
        worker.signals.error.connect(_on_err)
        self._pool.start(worker)

    def _apply_preview(self, payload: dict[str, Any], row: dict[str, Any]) -> None:
        mode = payload.get("mode")
        if mode == "image" and payload.get("image") is not None:
            pix = QPixmap.fromImage(payload["image"])
            if not pix.isNull():
                self.ui.thumbLabel.setAlignment(Qt.AlignmentFlag.AlignCenter)
                self.ui.thumbLabel.setPixmap(
                    pix.scaled(
                        max(120, self.ui.thumbLabel.width() - 12),
                        max(120, self.ui.thumbLabel.height() - 12),
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
        elif mode == "text" and payload.get("text"):
            self.ui.thumbLabel.setPixmap(QPixmap())
            self.ui.thumbLabel.setAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
            )
            self.ui.thumbLabel.setText(payload["text"])
        else:
            self.ui.thumbLabel.setPixmap(QPixmap())
            self.ui.thumbLabel.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.ui.thumbLabel.setText("No preview")

        if payload.get("pages") is not None:
            txt = self.ui.identityLabel.text()
            if "Dimensions / Pages:" not in txt:
                self.ui.identityLabel.setText(f"{txt}\nPages: {payload['pages']}")

    def _extract_open_link(self, row: dict[str, Any]) -> str | None:
        try:
            meta = json.loads(row.get("meta_json") or "{}")
            link = meta.get("web_view_link")
            if link:
                return str(link)
        except (TypeError, ValueError):
            pass
        rid = row.get("remote_id")
        if row.get("connector_type") == "GDRIVE" and rid:
            return f"https://drive.google.com/file/d/{quote(str(rid))}/view"
        return None

    def _full_path(self, row: dict[str, Any]) -> str:
        if row["parent_dir"]:
            return str(Path(row["root_path"]) / Path(*row["parent_dir"].split("/")) / row["filename"])
        return str(Path(row["root_path"]) / row["filename"])

    def _reveal_copy(self, copy_row: dict[str, Any]) -> None:
        if copy_row.get("connector_type") != "LOCAL_FS":
            return
        subprocess.Popen(["explorer.exe", f"/select,{self._full_path(copy_row)}"])

    def _reveal_in_explorer(self) -> None:
        if self._current_row:
            self._reveal_copy(self._current_row)

    def _copy_sha256(self) -> None:
        if self._current_row and self._current_row.get("sha256"):
            QGuiApplication.clipboard().setText(str(self._current_row["sha256"]))
            self.ui.statusLabel.setText("Copied SHA-256 to clipboard.")

    def _copy_full_path(self) -> None:
        if self._current_row:
            QGuiApplication.clipboard().setText(self._full_path(self._current_row))

    def _open_in_drive(self) -> None:
        if not self._current_row:
            return
        link = self._extract_open_link(self._current_row)
        if link:
            webbrowser.open(link)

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
        fam = r.get("family") or classify_extension(r.get("ext"))
        with open(dest, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                ["node_name", "root_path", "parent_dir", "filename", "family", "kind", "byte_size", "sha256", "crc32", "status"]
            )
            writer.writerow(
                [r["node_name"], r["root_path"], r["parent_dir"], r["filename"], fam, r["kind"], r["byte_size"], r.get("sha256"), r.get("crc32"), r["blob_status"]]
            )
