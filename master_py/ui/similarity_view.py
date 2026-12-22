"""View 2 — Similarity Review UI (Milestone 1.5D Hardened & Scoped)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import BodyLabel, PrimaryPushButton, StrongBodyLabel

from master_py.db.connection import get_connection
from master_py.db.repository import list_nodes, list_scan_roots, update_similarity_pair
from master_py.similarity import generate_local_thumbnails, run_level2_similarity
from master_py.similarity.level2 import clear_pending_similarity_pairs
from master_py.ui.queries import fetch_pending_similarity_pairs, human_bytes
from master_py.ui.workers import FunctionWorker


def _inspect_side_details(instances: list[dict[str, Any]], size: int, sha: str | None) -> str:
    if not instances:
        return f"Size: {human_bytes(size)}\nSHA-256: {sha or '-'}"
    paths = []
    extra = ""
    for inst in instances:
        rel = f"{inst['parent_dir']}/{inst['filename']}" if inst["parent_dir"] else inst["filename"]
        paths.append(f"• {inst['display_name']}: {rel}")
        if not extra and inst.get("connector_type") == "LOCAL_FS":
            fp = (
                Path(inst["root_path"]) / Path(*inst["parent_dir"].split("/")) / inst["filename"]
                if inst["parent_dir"]
                else Path(inst["root_path"]) / inst["filename"]
            )
            ext = (inst.get("ext") or fp.suffix).lower()
            if fp.is_file():
                try:
                    if ext == ".pdf":
                        import fitz

                        with fitz.open(fp) as doc:
                            extra = f"Format: PDF • {doc.page_count} page(s)"
                    else:
                        from PIL import Image

                        with Image.open(fp) as im:
                            extra = f"Format: {im.format} • {im.width}×{im.height}"
                except Exception:
                    pass
    lines = []
    if extra:
        lines.append(extra)
    lines.append(f"Size: {human_bytes(size)} ({size} B)")
    lines.append(f"SHA-256: {sha or '-'}")
    lines.append("Paths:")
    lines.extend(paths)
    return "\n".join(lines)


class SimilarityView(QWidget):
    """View 2 — Level 2/3 Similarity Review with scoped runs & noise purging."""

    def __init__(self, db_path: Path | str | None, get_conn, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("similarityView")
        self._db_path = db_path
        self._get_conn = get_conn
        self._pairs: list[dict[str, Any]] = []
        self._current_pair: dict[str, Any] | None = None
        self._pool = QThreadPool.globalInstance()
        self._active_workers: set[FunctionWorker] = set()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # Header row
        top = QHBoxLayout()
        top.addWidget(StrongBodyLabel("Pending Similarity Pairs", self))
        top.addStretch(1)
        self._scan_status = BodyLabel("", self)
        top.addWidget(self._scan_status)
        self._clear_rescan_btn = QPushButton("Clear Pending & Rescan", self)
        self._clear_rescan_btn.clicked.connect(lambda: self._run_scan(clear_pending=True))
        top.addWidget(self._clear_rescan_btn)
        self._scan_btn = PrimaryPushButton("Run Similarity Scan", self)
        self._scan_btn.clicked.connect(lambda: self._run_scan(clear_pending=False))
        top.addWidget(self._scan_btn)
        refresh_btn = QPushButton("Refresh", self)
        refresh_btn.clicked.connect(self.refresh)
        top.addWidget(refresh_btn)
        layout.addLayout(top)

        # Scope controls row: Node | Root | File Families | Include Project Internals
        scope_row = QHBoxLayout()
        scope_row.setSpacing(8)
        scope_row.addWidget(BodyLabel("Scope:", self))
        self._node_combo = QComboBox(self)
        self._node_combo.setMinimumWidth(160)
        self._node_combo.currentIndexChanged.connect(self._on_node_filter_changed)
        scope_row.addWidget(self._node_combo)

        self._root_combo = QComboBox(self)
        self._root_combo.setMinimumWidth(200)
        scope_row.addWidget(self._root_combo)

        self._fam_images_cb = QCheckBox("Images", self)
        self._fam_images_cb.setChecked(True)
        self._fam_docs_cb = QCheckBox("Documents (PDF)", self)
        self._fam_docs_cb.setChecked(True)
        self._include_proj_cb = QCheckBox("Include Project Internals", self)
        self._include_proj_cb.setChecked(False)
        scope_row.addWidget(self._fam_images_cb)
        scope_row.addWidget(self._fam_docs_cb)
        scope_row.addWidget(self._include_proj_cb)
        scope_row.addStretch(1)
        layout.addLayout(scope_row)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        layout.addWidget(splitter, 1)

        self._list = QListWidget(splitter)
        self._list.setMinimumWidth(260)
        self._list.currentRowChanged.connect(self._on_pair_selected)

        right = QWidget(splitter)
        rlayout = QVBoxLayout(right)
        preview_split = QSplitter(Qt.Orientation.Horizontal, right)
        rlayout.addWidget(preview_split, 1)

        self._img_a, self._meta_a = self._build_side(preview_split, "Side A")
        self._img_b, self._meta_b = self._build_side(preview_split, "Side B")

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        same_btn = PrimaryPushButton("Same Content", right)
        same_btn.clicked.connect(lambda: self._apply_verdict("SAME_CONTENT"))
        diff_btn = QPushButton("Different Files", right)
        diff_btn.clicked.connect(lambda: self._apply_verdict("DIFFERENT"))
        skip_btn = QPushButton("Skip", right)
        skip_btn.clicked.connect(self._skip_pair)
        btn_row.addWidget(same_btn)
        btn_row.addWidget(diff_btn)
        btn_row.addWidget(skip_btn)
        rlayout.addLayout(btn_row)

        splitter.setSizes([300, 760])

    def _build_side(self, parent: QWidget, heading: str) -> tuple[QLabel, BodyLabel]:
        box = QWidget(parent)
        v = QVBoxLayout(box)
        v.addWidget(StrongBodyLabel(heading, box))
        img = QLabel("No preview", box)
        img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        img.setMinimumHeight(280)
        img.setStyleSheet(
            "border: 1px solid rgba(128,128,128,0.35); border-radius: 6px; "
            "background: rgba(128,128,128,0.08);"
        )
        v.addWidget(img, 1)
        meta = BodyLabel("", box)
        meta.setWordWrap(True)
        meta.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v.addWidget(meta)
        return img, meta

    def _reload_scope_combos(self) -> None:
        conn = self._get_conn()
        prev_node = self._node_combo.currentData()
        self._node_combo.blockSignals(True)
        self._node_combo.clear()
        self._node_combo.addItem("All Nodes", None)
        restore_idx = 0
        for idx, n in enumerate(list_nodes(conn, include_archived=False), start=1):
            self._node_combo.addItem(n["display_name"], n["node_id"])
            if n["node_id"] == prev_node:
                restore_idx = idx
        self._node_combo.setCurrentIndex(restore_idx)
        self._node_combo.blockSignals(False)
        self._on_node_filter_changed(restore_idx)

    def _on_node_filter_changed(self, _idx: int) -> None:
        conn = self._get_conn()
        selected_nid = self._node_combo.currentData()
        prev_root = self._root_combo.currentData()
        self._root_combo.clear()
        self._root_combo.addItem("All Roots", None)
        roots = (
            list_scan_roots(conn, node_id=selected_nid)
            if selected_nid
            else list_scan_roots(conn)
        )
        restore_idx = 0
        for idx, r in enumerate(roots, start=1):
            self._root_combo.addItem(r["root_path"], r["root_id"])
            if r["root_id"] == prev_root:
                restore_idx = idx
        self._root_combo.setCurrentIndex(restore_idx)

    def current_scan_scope(self) -> dict[str, Any]:
        node_id = self._node_combo.currentData()
        root_id = self._root_combo.currentData()
        families: set[str] = set()
        if self._fam_images_cb.isChecked():
            families.add("Images")
        if self._fam_docs_cb.isChecked():
            families.add("Documents")
        return {
            "node_ids": [node_id] if node_id else None,
            "root_ids": [root_id] if root_id else None,
            "families": families,
            "include_project_internals": self._include_proj_cb.isChecked(),
        }

    def refresh(self) -> None:
        self._reload_scope_combos()
        self._pairs = fetch_pending_similarity_pairs(self._get_conn(), verdict="PENDING")
        self._list.clear()
        for p in self._pairs:
            fa = p["instances_a"][0]["filename"] if p["instances_a"] else f"Blob {p['blob_id_a']}"
            fb = p["instances_b"][0]["filename"] if p["instances_b"] else f"Blob {p['blob_id_b']}"
            item = QListWidgetItem(f"[{p['match_method']}] {p['score']:.2f}  —  {fa}  ↔  {fb}")
            self._list.addItem(item)
        if self._pairs:
            self._list.setCurrentRow(0)
        else:
            self._current_pair = None
            self._img_a.setPixmap(QPixmap())
            self._img_a.setText("No pending pairs")
            self._img_b.setPixmap(QPixmap())
            self._img_b.setText("No pending pairs")
            self._meta_a.setText("")
            self._meta_b.setText("")

    def _set_preview(self, label: QLabel, thumb_path: str | None) -> None:
        if thumb_path and Path(thumb_path).is_file():
            pix = QPixmap(thumb_path)
            if not pix.isNull():
                label.setPixmap(
                    pix.scaled(
                        360,
                        360,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
                return
        label.setPixmap(QPixmap())
        label.setText("No preview")

    def _on_pair_selected(self, row: int) -> None:
        if not (0 <= row < len(self._pairs)):
            self._current_pair = None
            return
        p = self._pairs[row]
        self._current_pair = p
        self._set_preview(self._img_a, p.get("thumb_a"))
        self._set_preview(self._img_b, p.get("thumb_b"))
        self._meta_a.setText(_inspect_side_details(p["instances_a"], p["size_a"], p.get("sha_a")))
        self._meta_b.setText(_inspect_side_details(p["instances_b"], p["size_b"], p.get("sha_b")))

    def _apply_verdict(self, verdict: str) -> None:
        if not self._current_pair:
            return
        update_similarity_pair(self._get_conn(), self._current_pair["pair_id"], verdict=verdict)
        self.refresh()

    def _skip_pair(self) -> None:
        cur = self._list.currentRow()
        if cur >= 0 and cur + 1 < self._list.count():
            self._list.setCurrentRow(cur + 1)

    def _run_scan(self, *, clear_pending: bool = False) -> None:
        scope = self.current_scan_scope()
        if not scope["families"]:
            self._scan_status.setText("Select at least one File Family (Images / Documents).")
            return
        self._scan_btn.setEnabled(False)
        self._clear_rescan_btn.setEnabled(False)
        self._scan_status.setText(
            "Clearing pending & rescanning..." if clear_pending else "Running scoped similarity scan..."
        )
        db_path = self._db_path

        def _task() -> dict[str, Any]:
            wconn = get_connection(db_path)
            try:
                cleared = clear_pending_similarity_pairs(wconn) if clear_pending else 0
                t_stats = generate_local_thumbnails(
                    wconn,
                    include_project_internals=scope["include_project_internals"],
                    node_ids=scope["node_ids"],
                    root_ids=scope["root_ids"],
                    families=scope["families"],
                )
                l_stats = run_level2_similarity(
                    wconn,
                    include_project_internals=scope["include_project_internals"],
                    node_ids=scope["node_ids"],
                    root_ids=scope["root_ids"],
                    families=scope["families"],
                )
                return {"cleared": cleared, "thumbs": t_stats, "level2": l_stats}
            finally:
                wconn.close()

        worker = FunctionWorker(_task)
        self._active_workers.add(worker)
        worker.signals.finished.connect(
            lambda st, w=worker: (self._active_workers.discard(w), self._on_scan_done(st))
        )
        worker.signals.error.connect(
            lambda err, w=worker: (self._active_workers.discard(w), self._on_scan_error(err))
        )
        self._pool.start(worker)

    def _on_scan_done(self, stats: dict[str, Any]) -> None:
        self._scan_btn.setEnabled(True)
        self._clear_rescan_btn.setEnabled(True)
        t = stats["thumbs"]
        l = stats["level2"]
        prefix = f"Cleared: {stats['cleared']} • " if stats.get("cleared") else ""
        self._scan_status.setText(
            f"{prefix}Thumbs: {t['generated']} • Text pairs: {l['text_pairs_created']} • "
            f"Visual pairs: {l['visual_pairs_created']} • Skipped noise: "
            f"{l['skipped_small'] + l['skipped_low_entropy'] + l['skipped_aspect_ratio']}"
        )
        self.refresh()

    def _on_scan_error(self, err: str) -> None:
        self._scan_btn.setEnabled(True)
        self._clear_rescan_btn.setEnabled(True)
        self._scan_status.setText(f"Error: {err.splitlines()[0]}")
