"""Tests for Milestone 1.6 — WebP Thumbnails & Level 2 Visual/PDF Similarity."""

from __future__ import annotations

import hashlib
import sqlite3
import sys
from pathlib import Path

import fitz  # PyMuPDF
import pytest
from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from master_py.db import (
    create_blob,
    create_instance,
    create_node,
    create_scan_root,
    create_scan_run,
    create_storage_volume,
    get_blob,
    init_db,
    list_similarity_pairs,
    update_similarity_pair,
)
from master_py.similarity import (
    generate_local_thumbnails,
    normalize_pdf_text,
    run_level2_similarity,
    thumb_path_for_blob,
)


def _draw_document_image(path: Path, size: tuple[int, int] = (400, 560)) -> Path:
    import random

    rng = random.Random(7)
    img = Image.new("RGB", size, color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Realistic scan grain so PNG/JPEG outputs exceed the 10 KB icon guard
    for _ in range(2500):
        x = rng.randint(0, size[0] - 1)
        y = rng.randint(0, size[1] - 1)
        c = rng.randint(210, 252)
        img.putpixel((x, y), (c, c, c))
    # Distinct structured layout (header band, geometric emblem, horizontal lines)
    draw.rectangle([20, 20, size[0] - 20, 90], fill=(20, 60, 140))
    draw.ellipse([35, 115, 125, 205], fill=(200, 50, 50))
    for y in range(125, 205, 20):
        draw.rectangle([145, y, size[0] - 30, y + 10], fill=(40, 40, 40))
    for y in range(240, 480, 35):
        draw.rectangle([30, y, size[0] - 30, y + 14], fill=(60, 60, 60))
    draw.rectangle([30, 500, 180, 530], fill=(30, 140, 60))
    img.save(path)
    return path


def _save_image_as_pdf(image_path: Path, pdf_path: Path) -> Path:
    with fitz.open() as doc:
        with Image.open(image_path) as im:
            w, h = im.size
        page = doc.new_page(width=w, height=h)
        page.insert_image(fitz.Rect(0, 0, w, h), filename=str(image_path))
        doc.save(pdf_path)
    return pdf_path


def _save_text_pdf(pdf_path: Path, text: str) -> Path:
    with fitz.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100), text, fontsize=12)
        doc.save(pdf_path)
    return pdf_path


def _register_local_file(
    conn: sqlite3.Connection,
    node_id: str,
    root_id: str,
    run_id: int,
    file_path: Path,
    root_dir: Path,
) -> int:
    data = file_path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    blob = create_blob(
        conn, "BINARY", len(data), sha256=sha
    )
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
    )
    return int(blob["blob_id"])


def test_normalize_pdf_text_strips_dates_times_and_whitespace() -> None:
    a = "Invoice #42   Date: 2026-12-21T10:30:00Z\nTotal: USD 500"
    b = "invoice #42 date: 21/12/2026 8:05 pm   total: usd 500"
    assert normalize_pdf_text(a) == normalize_pdf_text(b)


def test_thumbs_level2_visual_match_and_different_suppression(tmp_path: Path) -> None:
    root_dir = tmp_path / "docs"
    root_dir.mkdir()
    thumbs_dir = tmp_path / "thumbs"

    img_orig = _draw_document_image(root_dir / "scan.png", size=(400, 560))
    img_small = root_dir / "scan_compressed.jpg"
    with Image.open(img_orig) as im:
        im.resize((200, 280), Image.Resampling.LANCZOS).save(img_small, format="JPEG", quality=85)
    pdf_copy = _save_image_as_pdf(img_orig, root_dir / "scan.pdf")

    pdf_t1 = _save_text_pdf(root_dir / "invoice_a.pdf", "Invoice 9901\nIssued 2026-01-10\nAmount 420")
    pdf_t2 = _save_text_pdf(root_dir / "invoice_b.pdf", "Invoice   9901\nIssued 15/11/2026 14:22\nAmount   420")

    conn = init_db(tmp_path / "sim.db")
    try:
        node = create_node(conn, "Local Node", "CONTROLLABLE", "LOCAL_FS")
        vol = create_storage_volume(conn, "FP-SIM", volume_id="VOL-SIM", last_host_node_id=node["node_id"])
        root = create_scan_root(conn, node["node_id"], str(root_dir), volume_id=vol["volume_id"])
        run = create_scan_run(conn, node["node_id"], status="COMPLETED")

        b_png = _register_local_file(conn, node["node_id"], root["root_id"], run["run_id"], img_orig, root_dir)
        b_jpg = _register_local_file(conn, node["node_id"], root["root_id"], run["run_id"], img_small, root_dir)
        b_pdf = _register_local_file(conn, node["node_id"], root["root_id"], run["run_id"], pdf_copy, root_dir)
        b_t1 = _register_local_file(conn, node["node_id"], root["root_id"], run["run_id"], pdf_t1, root_dir)
        b_t2 = _register_local_file(conn, node["node_id"], root["root_id"], run["run_id"], pdf_t2, root_dir)

        # Generate Laptop WebP thumbnails
        t_stats = generate_local_thumbnails(conn, thumbs_dir=thumbs_dir)
        assert t_stats["generated"] == 5
        blob_png = get_blob(conn, b_png)
        assert blob_png is not None and blob_png["thumb_path"] is not None
        expected_thumb = thumb_path_for_blob(b_png, blob_png["sha256"], thumbs_dir=thumbs_dir)
        assert Path(blob_png["thumb_path"]) == expected_thumb
        assert expected_thumb.is_file()

        # Run Level 2 similarity
        l_stats = run_level2_similarity(conn, phash_threshold=8)
        assert l_stats["visual_pairs_created"] >= 3  # png<->jpg, png<->pdf, jpg<->pdf
        assert l_stats["text_pairs_created"] >= 1

        pairs = list_similarity_pairs(conn)
        assert all(p["blob_id_a"] < p["blob_id_b"] for p in pairs)

        visual_sets = {
            (p["blob_id_a"], p["blob_id_b"])
            for p in pairs
            if p["match_method"] == "VISUAL_PHASH"
        }
        assert tuple(sorted((b_png, b_jpg))) in visual_sets
        assert tuple(sorted((b_png, b_pdf))) in visual_sets

        text_sets = {
            (p["blob_id_a"], p["blob_id_b"])
            for p in pairs
            if p["match_method"] == "TEXT_HASH"
        }
        assert tuple(sorted((b_t1, b_t2))) in text_sets

        # Marking a pair DIFFERENT permanently suppresses it across re-runs
        target = [p for p in pairs if p["match_method"] == "VISUAL_PHASH"][0]
        update_similarity_pair(conn, target["pair_id"], verdict="DIFFERENT")

        l_stats_2 = run_level2_similarity(conn, phash_threshold=8)
        assert l_stats_2["visual_pairs_created"] == 0
        assert l_stats_2["text_pairs_created"] == 0
        refreshed = [
            p for p in list_similarity_pairs(conn) if p["pair_id"] == target["pair_id"]
        ][0]
        assert refreshed["verdict"] == "DIFFERENT"
    finally:
        conn.close()
