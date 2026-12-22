"""Tests for Milestone 1.5D (Similarity Engine Hardening & Scoped Review UI)."""

from __future__ import annotations

import hashlib
import os
import random
import sqlite3
import sys
from pathlib import Path

import fitz  # PyMuPDF
import pytest
from PIL import Image, ImageDraw

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from master_py.db import (
    create_blob,
    create_instance,
    create_node,
    create_scan_root,
    create_scan_run,
    create_similarity_pair,
    create_storage_volume,
    init_db,
    list_similarity_pairs,
    update_similarity_pair,
)
from master_py.similarity import (
    aspect_ratios_compatible,
    clear_pending_similarity_pairs,
    compute_grayscale_stddev,
    generate_local_thumbnails,
    run_level2_similarity,
)


def _draw_rich_document(path: Path, size: tuple[int, int] = (500, 700), *, fmt: str = "JPEG") -> Path:
    """Create a realistic high-entropy document image guaranteed > 10 KB."""
    rng = random.Random(42)
    img = Image.new("RGB", size, color=(245, 245, 245))
    draw = ImageDraw.Draw(img)
    # Subtle textured background so JPEG output is realistically > 15 KB
    for _ in range(1800):
        x = rng.randint(0, size[0] - 1)
        y = rng.randint(0, size[1] - 1)
        c = rng.randint(200, 250)
        img.putpixel((x, y), (c, c, c))
    draw.rectangle([25, 25, size[0] - 25, 110], fill=(18, 55, 130))
    draw.ellipse([40, 140, 160, 260], fill=(195, 45, 45))
    for y in range(150, 260, 22):
        draw.rectangle([185, y, size[0] - 40, y + 12], fill=(35, 35, 35))
    for y in range(300, size[1] - 100, 42):
        draw.rectangle([35, y, size[0] - 35, y + 18], fill=(55, 55, 55))
    draw.rectangle([35, size[1] - 70, 220, size[1] - 35], fill=(25, 140, 60))
    if fmt == "JPEG":
        img.save(path, format="JPEG", quality=92)
    else:
        img.save(path, format=fmt)
    return path


def _save_image_as_pdf(image_path: Path, pdf_path: Path) -> Path:
    with fitz.open() as doc:
        with Image.open(image_path) as im:
            w, h = im.size
        page = doc.new_page(width=w, height=h)
        page.insert_image(fitz.Rect(0, 0, w, h), filename=str(image_path))
        doc.save(pdf_path)
    return pdf_path


def _register(
    conn: sqlite3.Connection,
    node_id: str,
    root_id: str,
    run_id: int,
    file_path: Path,
    root_dir: Path,
    *,
    is_project_internal: int = 0,
    project_root: str | None = None,
) -> int:
    data = file_path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    blob = create_blob(conn, "BINARY", len(data), sha256=sha)
    rel = file_path.relative_to(root_dir)
    parent = rel.parent.as_posix()
    if parent == ".":
        parent = ""
    create_instance(
        conn,
        blob["blob_id"],
        node_id,
        root_id,
        parent,
        file_path.name,
        "PRESENT",
        run_id,
        run_id,
        ext=file_path.suffix.lower(),
        is_project_internal=is_project_internal,
        project_root=project_root,
    )
    return int(blob["blob_id"])


def test_similarity_guards_filter_icons_flat_aspect_and_project_internals(tmp_path: Path) -> None:
    root_dir = tmp_path / "data"
    proj_dir = root_dir / "Games" / "MyGame" / "Content"
    proj_dir.mkdir(parents=True)
    thumbs_dir = tmp_path / "thumbs"

    # 1. Real pair: IMG.jpg <-> IMG_200kb.pdf (MUST BE CAUGHT)
    img_real = _draw_rich_document(root_dir / "IMG.jpg", size=(500, 700), fmt="JPEG")
    assert img_real.stat().st_size >= 10 * 1024
    pdf_real = _save_image_as_pdf(img_real, root_dir / "IMG_200kb.pdf")

    # 2. Tiny 32x32 UI icon (duplicate pair — MUST BE SKIPPED)
    icon_a = root_dir / "icon_a.png"
    icon_b = root_dir / "icon_b.png"
    tiny = Image.new("RGB", (32, 32), color=(255, 0, 0))
    ImageDraw.Draw(tiny).rectangle([4, 4, 28, 28], fill=(0, 255, 0))
    tiny.save(icon_a)
    tiny_b = tiny.copy()
    tiny_b.putpixel((0, 0), (254, 0, 0))
    tiny_b.save(icon_b)

    # 3. Flat solid textures > 128x128 and > 10 KB (normal/roughness masks — MUST BE SKIPPED)
    flat_a = root_dir / "roughness_a.bmp"
    flat_b = root_dir / "roughness_b.bmp"
    solid = Image.new("RGB", (256, 256), color=(128, 128, 255))
    assert compute_grayscale_stddev(solid) < 1.0
    solid.save(flat_a)
    solid_b = solid.copy()
    solid_b.putpixel((1, 1), (129, 128, 255))
    solid_b.save(flat_b)
    assert flat_a.stat().st_size >= 10 * 1024

    # 4. Mismatched aspect ratio images (square 400x400 vs wide 800x400 -> ratio diff 2.0 > 1.35)
    assert aspect_ratios_compatible(400, 400, 800, 400) is False
    assert aspect_ratios_compatible(400, 400, 500, 400) is True
    ar_a = _draw_rich_document(root_dir / "square.jpg", size=(400, 400), fmt="JPEG")
    ar_b = _draw_rich_document(root_dir / "wide.jpg", size=(800, 400), fmt="JPEG")

    # 5. UE5 .uproject internal asset (copy of real doc — MUST BE SKIPPED by default)
    ue_asset = _draw_rich_document(proj_dir / "ui_banner.png", size=(500, 700), fmt="PNG")

    conn = init_db(tmp_path / "sim15d.db")
    try:
        node = create_node(conn, "Workstation", "CONTROLLABLE", "LOCAL_FS")
        vol = create_storage_volume(conn, "FP-15D", volume_id="VOL-15D", last_host_node_id=node["node_id"])
        root = create_scan_root(conn, node["node_id"], str(root_dir), volume_id=vol["volume_id"])
        run = create_scan_run(conn, node["node_id"], status="COMPLETED")

        b_img = _register(conn, node["node_id"], root["root_id"], run["run_id"], img_real, root_dir)
        b_pdf = _register(conn, node["node_id"], root["root_id"], run["run_id"], pdf_real, root_dir)
        b_ic_a = _register(conn, node["node_id"], root["root_id"], run["run_id"], icon_a, root_dir)
        b_ic_b = _register(conn, node["node_id"], root["root_id"], run["run_id"], icon_b, root_dir)
        b_fl_a = _register(conn, node["node_id"], root["root_id"], run["run_id"], flat_a, root_dir)
        b_fl_b = _register(conn, node["node_id"], root["root_id"], run["run_id"], flat_b, root_dir)
        b_ar_a = _register(conn, node["node_id"], root["root_id"], run["run_id"], ar_a, root_dir)
        b_ar_b = _register(conn, node["node_id"], root["root_id"], run["run_id"], ar_b, root_dir)
        b_ue = _register(
            conn,
            node["node_id"],
            root["root_id"],
            run["run_id"],
            ue_asset,
            root_dir,
            is_project_internal=1,
            project_root="Games/MyGame",
        )

        # Run default hardened scan (project internals excluded)
        generate_local_thumbnails(conn, thumbs_dir=thumbs_dir)
        stats = run_level2_similarity(conn, phash_threshold=8)
        assert stats["skipped_small"] >= 2
        assert stats["skipped_low_entropy"] >= 2

        pairs = list_similarity_pairs(conn)
        pair_sets = {(p["blob_id_a"], p["blob_id_b"]) for p in pairs}

        # Real IMG.jpg <-> IMG_200kb.pdf pair MUST be caught
        assert tuple(sorted((b_img, b_pdf))) in pair_sets
        # Tiny icons, flat solid textures, mismatched aspect ratio, and UE5 internal asset MUST be absent
        assert tuple(sorted((b_ic_a, b_ic_b))) not in pair_sets
        assert tuple(sorted((b_fl_a, b_fl_b))) not in pair_sets
        assert tuple(sorted((b_ar_a, b_ar_b))) not in pair_sets
        all_ids_in_pairs = {bid for a, b in pair_sets for bid in (a, b)}
        assert b_ue not in all_ids_in_pairs

        # Explicitly enabling include_project_internals includes the UE5 asset
        stats_proj = run_level2_similarity(conn, include_project_internals=True)
        assert stats_proj["visual_pairs_created"] >= 1
        pairs_with_ue = list_similarity_pairs(conn, blob_id=b_ue)
        assert len(pairs_with_ue) >= 1
    finally:
        conn.close()


def test_clear_pending_preserves_user_verdicts_and_view_scope(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QApplication
    from master_py.ui.similarity_view import SimilarityView

    db_file = tmp_path / "verdicts.db"
    conn = init_db(db_file)
    try:
        n1 = create_node(conn, "Node 1", "CONTROLLABLE", "LOCAL_FS")
        v1 = create_storage_volume(conn, "FP-V1", volume_id="VOL-V1", last_host_node_id=n1["node_id"])
        create_scan_root(conn, n1["node_id"], "D:\\Photos", volume_id=v1["volume_id"])

        b1 = create_blob(conn, "BINARY", 50_000, sha256="1" * 64)
        b2 = create_blob(conn, "BINARY", 50_000, sha256="2" * 64)
        b3 = create_blob(conn, "BINARY", 50_000, sha256="3" * 64)

        p_pend = create_similarity_pair(conn, b1["blob_id"], b2["blob_id"], 2, "VISUAL_PHASH", 0.90)
        p_same = create_similarity_pair(conn, b1["blob_id"], b3["blob_id"], 2, "VISUAL_PHASH", 0.95)
        p_diff = create_similarity_pair(conn, b2["blob_id"], b3["blob_id"], 2, "VISUAL_PHASH", 0.88)
        update_similarity_pair(conn, p_same["pair_id"], verdict="SAME_CONTENT")
        update_similarity_pair(conn, p_diff["pair_id"], verdict="DIFFERENT")

        removed = clear_pending_similarity_pairs(conn)
        assert removed == 1
        remaining = list_similarity_pairs(conn)
        assert {r["pair_id"]: r["verdict"] for r in remaining} == {
            p_same["pair_id"]: "SAME_CONTENT",
            p_diff["pair_id"]: "DIFFERENT",
        }
        assert all(r["pair_id"] != p_pend["pair_id"] for r in remaining)

        app = QApplication.instance() or QApplication([])
        view = SimilarityView(db_file, lambda: conn)
        view.refresh()
        scope = view.current_scan_scope()
        assert scope["families"] == {"Images", "Documents"}
        assert scope["include_project_internals"] is False
        assert view._clear_rescan_btn.text() == "Clear Pending & Rescan"
        app.processEvents()
        view.close()
    finally:
        conn.close()
