"""View 3 — Change History Ledger with per-blob timeline drawer."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import BodyLabel, StrongBodyLabel

from master_py.ui.queries import fetch_history_events

_EVENT_TYPES = ("ALL", "SEEN", "GONE", "ZERO_COPIES", "QUARANTINED", "PLAN_COPIED", "PLAN_MOVED")


class HistoryView(QWidget):
    """View 3 — Filterable history_events ledger + per-blob timeline drawer."""

    def __init__(self, get_conn, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("historyView")
        self._get_conn = get_conn
        self._events = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        bar = QHBoxLayout()
        bar.addWidget(StrongBodyLabel("Event Type:", self))
        self._combo = QComboBox(self)
        self._combo.addItems(_EVENT_TYPES)
        self._combo.currentTextChanged.connect(self.refresh)
        bar.addWidget(self._combo)
        bar.addStretch(1)
        refresh_btn = QPushButton("Refresh", self)
        refresh_btn.clicked.connect(self.refresh)
        bar.addWidget(refresh_btn)
        layout.addLayout(bar)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        layout.addWidget(splitter, 1)

        self._table = QTableWidget(0, 5, splitter)
        self._table.setHorizontalHeaderLabels(["Timestamp (UTC)", "Event", "Node", "Path", "Blob ID"])
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.verticalHeader().setVisible(False)
        self._table.verticalHeader().setDefaultSectionSize(28)
        self._table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self._table.itemSelectionChanged.connect(self._on_selected)

        drawer = QWidget(splitter)
        dl = QVBoxLayout(drawer)
        dl.addWidget(StrongBodyLabel("Blob Timeline", drawer))
        self._timeline = BodyLabel("Select an event to view its blob's timeline.", drawer)
        self._timeline.setWordWrap(True)
        self._timeline.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        dl.addWidget(self._timeline)
        dl.addStretch(1)

        splitter.setSizes([780, 300])

    def refresh(self) -> None:
        ev_type = self._combo.currentText()
        self._events = fetch_history_events(self._get_conn(), event_type=ev_type)
        self._table.setRowCount(len(self._events))
        for idx, ev in enumerate(self._events):
            self._table.setItem(idx, 0, QTableWidgetItem((ev["event_utc"] or "")[:19].replace("T", " ")))
            self._table.setItem(idx, 1, QTableWidgetItem(ev["event_type"]))
            self._table.setItem(idx, 2, QTableWidgetItem(ev.get("node_name") or ev["node_id"]))
            self._table.setItem(idx, 3, QTableWidgetItem(ev["path"]))
            self._table.setItem(idx, 4, QTableWidgetItem(str(ev["blob_id"])))

    def _on_selected(self) -> None:
        row = self._table.currentRow()
        if not (0 <= row < len(self._events)):
            return
        bid = int(self._events[row]["blob_id"])
        history = fetch_history_events(self._get_conn(), blob_id=bid, limit=200)
        lines = [f"Blob #{bid} ({len(history)} events):"]
        for ev in history:
            ts = (ev["event_utc"] or "")[:19].replace("T", " ")
            lines.append(f"• {ts} [{ev['event_type']}] {ev.get('node_name') or ev['node_id']}: {ev['path']}")
        self._timeline.setText("\n".join(lines))
