"""Level 2 visual & normalized document similarity engine (Milestone 1.6).

Computes for Laptop-accessible PDFs, Images, and cached thumbnails:
  - ``blobs.text_hash``: SHA-256 of normalized PDF text (lowercased, dates,
    timestamps, and whitespace stripped) -> emits ``TEXT_HASH`` pairs.
  - ``blobs.visual_hash``: 64-bit perceptual hash (``imagehash.phash``) for
    BOTH Images AND rendered PDF Page 1 -> emits ``VISUAL_PHASH`` pairs when
    Hamming distance <= threshold.

Strictly enforces ``blob_id_a < blob_id_b`` and permanently skips any pair
already marked ``DIFFERENT``.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

import imagehash
from PIL import Image, ImageOps

from master_py.similarity.thumbs import IMAGE_EXTS, PDF_EXTS

DEFAULT_PHASH_THRESHOLD = 8

_DATE_TIME_PATTERNS: tuple[re.Pattern[str], ...] = (
    # ISO-8601 dates/timestamps: 2026-12-21, 2026-12-21T20:15:00Z
    re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[t ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?z?)?\b"),
    # Numeric dates: 21/12/2026, 12-21-26, 21.12.2026
    re.compile(r"\b\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}\b"),
    # Written dates: 21 dec 2026, dec 21, 2026
    re.compile(
        r"\b\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{2,4}\b"
    ),
    re.compile(
        r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2},?\s+\d{2,4}\b"
    ),
    # Times: 14:30, 14:30:59, 8:05 pm
    re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]m)?\b"),
)


def normalize_pdf_text(text: str) -> str:
    """Lowercase text and strip date/timestamp patterns and all whitespace."""
    norm = text.lower()
    for pat in _DATE_TIME_PATTERNS:
        norm = pat.sub("", norm)
    norm = re.sub(r"\s+", "", norm)
    return norm


def compute_pdf_text_hash(pdf_path: Path) -> str | None:
    """Extract and hash normalized text from a PDF, returning ``None`` if empty."""
    import fitz  # PyMuPDF

    with fitz.open(pdf_path) as doc:
        chunks = [page.get_text("text") for page in doc]
    normalized = normalize_pdf_text("\n".join(chunks))
    if not normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compute_file_phash(file_path: Path, *, is_pdf: bool = False) -> str:
    """Compute a 64-bit hex perceptual hash (``imagehash.phash``) for Image or PDF p.1."""
    if is_pdf:
        import fitz  # PyMuPDF

        with fitz.open(file_path) as doc:
            if doc.page_count < 1:
                raise ValueError(f"PDF has no pages: {file_path}")
            pix = doc[0].get_pixmap(dpi=150, alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        return str(imagehash.phash(img))

    with Image.open(file_path) as img:
        transposed = ImageOps.exif_transpose(img)
        return str(imagehash.phash(transposed))


def hamming_distance_hex(hex_a: str, hex_b: str) -> int:
    """Return Hamming distance between two 64-bit hex perceptual hashes."""
    return (int(hex_a, 16) ^ int(hex_b, 16)).bit_count()


def _join_local_path(root_path: str, parent_dir: str, filename: str) -> Path:
    if parent_dir:
        return Path(root_path) / Path(*parent_dir.split("/")) / filename
    return Path(root_path) / filename


def _find_local_file_for_blob(
    conn: sqlite3.Connection, blob_id: int
) -> tuple[Path | None, str]:
    rows = conn.execute(
        """
        SELECT sr.root_path, i.parent_dir, i.filename, i.ext
        FROM instances i
        JOIN nodes n ON n.node_id = i.node_id
        JOIN scan_roots sr ON sr.root_id = i.root_id
        WHERE i.blob_id = ? AND i.state = 'PRESENT' AND i.is_trashed = 0
              AND n.connector_type = 'LOCAL_FS'
        ORDER BY i.instance_id
        """,
        (blob_id,),
    ).fetchall()
    for row in rows:
        ext = (row["ext"] or Path(row["filename"]).suffix).lower()
        p = _join_local_path(row["root_path"], row["parent_dir"], row["filename"])
        if p.is_file():
            return p, ext
    return None, ""


def _upsert_pair(
    conn: sqlite3.Connection,
    blob_id_1: int,
    blob_id_2: int,
    match_method: str,
    score: float,
) -> bool:
    """Insert a Level 2 similarity pair enforcing ``a < b`` and honoring ``DIFFERENT``."""
    if blob_id_1 == blob_id_2:
        return False
    low, high = (blob_id_1, blob_id_2) if blob_id_1 < blob_id_2 else (blob_id_2, blob_id_1)

    existing = conn.execute(
        """
        SELECT pair_id, verdict FROM similarity_pairs
        WHERE blob_id_a = ? AND blob_id_b = ? AND match_method = ?
        """,
        (low, high, match_method),
    ).fetchone()
    if existing is not None:
        return False  # permanently skip DIFFERENT, keep SAME_CONTENT / PENDING untouched

    conn.execute(
        """
        INSERT INTO similarity_pairs (
            blob_id_a, blob_id_b, match_level, match_method, score, verdict
        ) VALUES (?, ?, 2, ?, ?, 'PENDING')
        """,
        (low, high, match_method, float(score)),
    )
    return True


def run_level2_similarity(
    conn: sqlite3.Connection,
    *,
    phash_threshold: int = DEFAULT_PHASH_THRESHOLD,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict[str, int]:
    """Compute missing hashes and emit ``TEXT_HASH`` & ``VISUAL_PHASH`` pairs."""
    stats = {
        "hashed_text": 0,
        "hashed_visual": 0,
        "text_pairs_created": 0,
        "visual_pairs_created": 0,
        "errors": 0,
    }

    blobs = conn.execute(
        """
        SELECT blob_id, text_hash, visual_hash, thumb_path
        FROM blobs
        WHERE kind = 'BINARY' AND status = 'ACTIVE' AND tier = 1
        ORDER BY blob_id
        """
    ).fetchall()

    total = len(blobs)
    for idx, row in enumerate(blobs, start=1):
        blob_id = int(row["blob_id"])
        text_hash = row["text_hash"]
        visual_hash = row["visual_hash"]
        thumb_path = Path(row["thumb_path"]) if row["thumb_path"] else None

        if text_hash is None or visual_hash is None:
            local_path, ext = _find_local_file_for_blob(conn, blob_id)
            try:
                if local_path is not None and ext in PDF_EXTS:
                    if text_hash is None:
                        th = compute_pdf_text_hash(local_path)
                        if th is not None:
                            conn.execute(
                                "UPDATE blobs SET text_hash = ? WHERE blob_id = ?",
                                (th, blob_id),
                            )
                            stats["hashed_text"] += 1
                    if visual_hash is None:
                        vh = compute_file_phash(local_path, is_pdf=True)
                        conn.execute(
                            "UPDATE blobs SET visual_hash = ? WHERE blob_id = ?",
                            (vh, blob_id),
                        )
                        stats["hashed_visual"] += 1
                elif local_path is not None and ext in IMAGE_EXTS:
                    if visual_hash is None:
                        vh = compute_file_phash(local_path, is_pdf=False)
                        conn.execute(
                            "UPDATE blobs SET visual_hash = ? WHERE blob_id = ?",
                            (vh, blob_id),
                        )
                        stats["hashed_visual"] += 1
                elif visual_hash is None and thumb_path is not None and thumb_path.is_file():
                    vh = compute_file_phash(thumb_path, is_pdf=False)
                    conn.execute(
                        "UPDATE blobs SET visual_hash = ? WHERE blob_id = ?",
                        (vh, blob_id),
                    )
                    stats["hashed_visual"] += 1
            except Exception:
                stats["errors"] += 1
        if progress_cb is not None:
            progress_cb(idx, total)

    conn.commit()

    # Emit TEXT_HASH pairs for identical normalized PDF text hashes
    by_text: dict[str, list[int]] = defaultdict(list)
    for row in conn.execute(
        "SELECT blob_id, text_hash FROM blobs WHERE text_hash IS NOT NULL ORDER BY blob_id"
    ).fetchall():
        by_text[row["text_hash"]].append(int(row["blob_id"]))

    for ids in by_text.values():
        if len(ids) < 2:
            continue
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                if _upsert_pair(conn, ids[i], ids[j], "TEXT_HASH", 1.0):
                    stats["text_pairs_created"] += 1

    # Emit VISUAL_PHASH pairs for unified 64-bit pHash within Hamming threshold
    visual_rows = conn.execute(
        "SELECT blob_id, visual_hash FROM blobs WHERE visual_hash IS NOT NULL ORDER BY blob_id"
    ).fetchall()
    parsed: list[tuple[int, int]] = []
    for row in visual_rows:
        try:
            parsed.append((int(row["blob_id"]), int(row["visual_hash"], 16)))
        except ValueError:
            continue

    for i in range(len(parsed)):
        id_a, h_a = parsed[i]
        for j in range(i + 1, len(parsed)):
            id_b, h_b = parsed[j]
            dist = (h_a ^ h_b).bit_count()
            if dist <= phash_threshold:
                score = round(1.0 - (dist / 64.0), 4)
                if _upsert_pair(conn, id_a, id_b, "VISUAL_PHASH", score):
                    stats["visual_pairs_created"] += 1

    conn.commit()
    return stats
