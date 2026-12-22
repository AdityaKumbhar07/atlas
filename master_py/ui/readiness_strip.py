"""Persistent Top Readiness Strip with clickable node chips & Readiness Drawer."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import BodyLabel, CardWidget, PrimaryPushButton, StrongBodyLabel, SubtitleLabel

from master_py.ui.queries import human_bytes
from master_py.ui.theme import apply_dialog_theme

_STATUS_COLORS = {
    "ready": "#2ECC71",     # Green
    "active": "#F39C12",    # Amber
    "offline": "#7F8C8D",   # Gray
    "snapshot": "#7F8C8D",  # Gray
    "error": "#E74C3C",     # Red
}


class ReadinessDrawerDialog(QDialog):
    """Modal/drawer displaying node link speed, mounted roots, free space, Sync Now."""

    syncRequested = Signal(str)

    def __init__(
        self,
        node: dict[str, Any],
        state: dict[str, Any],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.node_id = node["node_id"]
        self.setWindowTitle(f"Readiness — {node['display_name']}")
        self.setMinimumWidth(460)
        apply_dialog_theme(self)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        layout.addWidget(SubtitleLabel(node["display_name"], self))
        meta = BodyLabel(
            f"Class: {node['node_class']}  •  Connector: {node['connector_type']}\n"
            f"Status: {state.get('status', 'offline').upper()}  —  {state.get('message', 'Not checked')}\n"
            f"Link Speed: {state.get('link_speed') or 'N/A'}\n"
            f"Last Sync: {node.get('last_sync_utc') or 'Never'}",
            self,
        )
        layout.addWidget(meta)

        roots = state.get("roots") or []
        if roots:
            layout.addWidget(StrongBodyLabel("Scan Roots", self))
            for r in roots:
                card = CardWidget(self)
                cl = QVBoxLayout(card)
                reach = "Reachable" if r.get("reachable") else "Offline"
                free_s = human_bytes(r.get("free_bytes"))
                cl.addWidget(
                    BodyLabel(
                        f"{r.get('path')}  [{reach}]\n"
                        f"Volume: {r.get('volume_id') or '-'}  •  Free: {free_s}",
                        card,
                    )
                )
                layout.addWidget(card)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        sync_btn = PrimaryPushButton("Sync Now", self)
        sync_btn.clicked.connect(self._on_sync)
        close_btn = QPushButton("Close", self)
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(sync_btn)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

    def _on_sync(self) -> None:
        self.syncRequested.emit(self.node_id)
        self.accept()


class ReadinessStrip(QWidget):
    """Horizontal strip of live in-memory status chips (one per registered node)."""

    syncRequested = Signal(str)
    refreshRequested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._nodes_by_id: dict[str, dict[str, Any]] = {}
        self._states_by_id: dict[str, dict[str, Any]] = {}
        self._chips: dict[str, QPushButton] = {}

        outer = QHBoxLayout(self)
        outer.setContentsMargins(12, 4, 12, 4)
        outer.setSpacing(8)
        self.setObjectName("readinessStrip")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            "#readinessStrip { background-color: rgba(128,128,128,0.08); "
            "border-bottom: 1px solid rgba(128,128,128,0.25); }"
        )

        title = StrongBodyLabel("Nodes:", self)
        outer.addWidget(title)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; border: none; }")
        scroll.setMaximumHeight(36)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._chip_host = QWidget()
        self._chip_layout = QHBoxLayout(self._chip_host)
        self._chip_layout.setContentsMargins(0, 0, 0, 0)
        self._chip_layout.setSpacing(6)
        self._chip_layout.addStretch(1)
        scroll.setWidget(self._chip_host)
        outer.addWidget(scroll, 1)

        refresh_btn = QPushButton("Refresh Status", self)
        refresh_btn.setFixedHeight(28)
        refresh_btn.clicked.connect(self.refreshRequested.emit)
        outer.addWidget(refresh_btn)

    def set_nodes(self, nodes: list[dict[str, Any]]) -> None:
        self._nodes_by_id = {n["node_id"]: n for n in nodes}
        while self._chip_layout.count():
            item = self._chip_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._chips.clear()

        if not nodes:
            self._chip_layout.addWidget(QLabel("No nodes registered", self._chip_host))
        else:
            for n in nodes:
                nid = n["node_id"]
                btn = QPushButton(self._chip_host)
                btn.setFixedHeight(28)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(lambda _checked=False, node_id=nid: self._open_drawer(node_id))
                self._chips[nid] = btn
                self._chip_layout.addWidget(btn)
                default_status = (
                    "snapshot" if n["node_class"] == "SNAPSHOT_ONLY" else "offline"
                )
                state = self._states_by_id.get(
                    nid, {"status": default_status, "message": "Not probed yet"}
                )
                self._states_by_id[nid] = state
                self._style_chip(nid, n["display_name"], state)

        self._chip_layout.addStretch(1)

    def update_node_state(self, node_id: str, state: dict[str, Any]) -> None:
        self._states_by_id[node_id] = state
        node = self._nodes_by_id.get(node_id)
        if node is not None and node_id in self._chips:
            self._style_chip(node_id, node["display_name"], state)

    def _style_chip(self, node_id: str, label: str, state: dict[str, Any]) -> None:
        btn = self._chips[node_id]
        status = state.get("status", "offline")
        color = _STATUS_COLORS.get(status, "#7F8C8D")
        progress_text = state.get("progress_text")
        pct = state.get("progress_pct")
        if status == "active" and progress_text:
            suffix = f" ({progress_text})"
        elif status == "active" and pct is not None:
            suffix = f" {pct}%"
        else:
            suffix = ""
        btn.setText(f"● {label}{suffix}")
        btn.setToolTip(str(state.get("message") or status))
        btn.setStyleSheet(
            f"QPushButton {{ border: 1px solid {color}; border-radius: 13px; "
            f"padding: 2px 10px; font-weight: 600; color: {color}; "
            f"background: rgba(128,128,128,0.12); }}"
            f"QPushButton:hover {{ background: rgba(128,128,128,0.24); }}"
        )

    def _open_drawer(self, node_id: str) -> None:
        node = self._nodes_by_id.get(node_id)
        if node is None:
            return
        state = self._states_by_id.get(node_id, {"status": "offline"})
        dlg = ReadinessDrawerDialog(node, state, self)
        dlg.syncRequested.connect(self.syncRequested.emit)
        dlg.exec()
