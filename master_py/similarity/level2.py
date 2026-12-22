"""Level 2 visual & normalized document similarity engine (Milestone 1.5D Hardened).

Eligibility guards:
  - Skips ``is_project_internal = 1`` instances (UE5/Unity/Blender/Git) by default
    unless ``include_project_internals=True``.
  - Skips images smaller than 128x128 px or < 10 KB (eliminates UI icons/logos).
  - Computes grayscale pixel standard deviation (entropy check) and skips
    flat/near-solid masks (normal/roughness/alpha textures).
  - Enforces aspect-ratio compatibility (``max(r1/r2, r2/r1) <= 1.35``) before
    emitting ``VISUAL_PHASH`` pairs.
  - Supports scoped runs filtered by ``node_ids``, ``root_ids``, and ``families``.
  - Provides ``clear_pending_similarity_pairs`` to wipe noisy ``PENDING`` pairs
    while preserving user ``SAME_CONTENT`` / ``DIFFERENT`` verdicts.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Callable

import imagehash
from PIL import Image, ImageOps, ImageStat

from master_py.similarity.thumbs import IMAGE_EXTS, PDF_EXTS

DEFAULT_PHASH_THRESHOLD = 8
MIN_IMAGE_DIM = 128
MIN_IMAGE_BYTES = 10 * 1024
MIN_GRAYSCALE_STDDEV = 8.0
MAX_ASPECT_RATIO_DIFF = 1.35

_DATE_TIME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[t ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?z?)?\b"),
    re.compile(r"\b\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}\b"),
    re.compile(
        r"\b\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{2,4}\b"
    ),
    re.compile(
        r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2},?\s+\d{2,4}\b"
    ),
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


def compute_grayscale_stddev(img: Image.Image) -> float:
    """Return grayscale pixel standard deviation (low values indicate flat/solid masks)."""
    gray = img.convert("L")
    return float(ImageStat.Stat(gray).stddev[0])


def aspect_ratios_compatible(
    w1: int | None,
    h1: int | None,
    w2: int | None,
    h2: int | None,
    *,
    max_ratio: float = MAX_ASPECT_RATIO_DIFF,
) -> bool:
    """Return True if two media items have compatible aspect ratios (<= ``max_ratio``)."""
    if not w1 or not h1 or not w2 or not h2:
        return True
    if w1 <= 0 or h1 <= 0 or w2 <= 0 or h2 <= 0:
        return True
    r1 = float(w1) / float(h1)
    r2 = float(w2) / float(h2)
    return max(r1 / r2, r2 / r1) <= max_ratio


def _analyze_visual(
    file_path: Path,
    *,
    is_pdf: bool,
    min_dim: int,
    min_stddev: float,
) -> tuple[str | None, int, int, float, str | None]:
    """Return ``(phash_or_None, width, height, stddev, skip_reason)``."""
    if is_pdf:
        import fitz  # PyMuPDF

        with fitz.open(file_path) as doc:
            if doc.page_count < 1:
                raise ValueError(f"PDF has no pages: {file_path}")
            pix = doc[0].get_pixmap(dpi=150, alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        width, height = int(img.width), int(img.height)
        stddev = compute_grayscale_stddev(img)
        if stddev < min_stddev:
            return None, width, height, stddev, "low_entropy"
        return str(imagehash.phash(img)), width, height, stddev, None

    with Image.open(file_path) as img:
        transposed = ImageOps.exif_transpose(img)
        width, height = int(transposed.width), int(transposed.height)
        if width < min_dim or height < min_dim:
            return None, width, height, 0.0, "too_small_dims"
        stddev = compute_grayscale_stddev(transposed)
        if stddev < min_stddev:
            return None, width, height, stddev, "low_entropy"
        return str(imagehash.phash(transposed)), width, height, stddev, None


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
    conn: sqlite3.Connection,
    blob_id: int,
    *,
    include_project_internals: bool = False,
) -> tuple[Path | None, str]:
    extra = "" if include_project_internals else " AND i.is_project_internal = 0"
    rows = conn.execute(
        f"""
        SELECT sr.root_path, i.parent_dir, i.filename, i.ext
        FROM instances i
        JOIN nodes n ON n.node_id = i.node_id
        JOIN scan_roots sr ON sr.root_id = i.root_id
        WHERE i.blob_id = ? AND i.state = 'PRESENT' AND i.is_trashed = 0
              AND n.connector_type = 'LOCAL_FS'{extra}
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
        return False

    conn.execute(
        """
        INSERT INTO similarity_pairs (
            blob_id_a, blob_id_b, match_level, match_method, score, verdict
        ) VALUES (?, ?, 2, ?, ?, 'PENDING')
        """,
        (low, high, match_method, float(score)),
    )
    return True


def clear_pending_similarity_pairs(conn: sqlite3.Connection) -> int:
    """Delete all ``PENDING`` similarity pairs while preserving user verdicts."""
    cur = conn.execute("DELETE FROM similarity_pairs WHERE verdict = 'PENDING'")
    conn.commit()
    return int(cur.rowcount)


def run_level2_similarity(
    conn: sqlite3.Connection,
    *,
    phash_threshold: int = DEFAULT_PHASH_THRESHOLD,
    include_project_internals: bool = False,
    min_image_dim: int = MIN_IMAGE_DIM,
    min_image_bytes: int = MIN_IMAGE_BYTES,
    min_grayscale_stddev: float = MIN_GRAYSCALE_STDDEV,
    max_aspect_ratio_diff: float = MAX_ASPECT_RATIO_DIFF,
    node_ids: set[str] | list[str] | None = None,
    root_ids: set[str] | list[str] | None = None,
    families: set[str] | list[str] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict[str, int]:
    """Compute missing hashes and emit ``TEXT_HASH`` & ``VISUAL_PHASH`` pairs with strict guards."""
    stats = {
        "hashed_text": 0,
        "hashed_visual": 0,
        "text_pairs_created": 0,
        "visual_pairs_created": 0,
        "skipped_small": 0,
        "skipped_low_entropy": 0,
        "skipped_aspect_ratio": 0,
        "errors": 0,
    }

    allowed_exts: set[str] = set()
    if families:
        fam_set = {str(f) for f in families}
        if "Images" in fam_set:
            allowed_exts.update(IMAGE_EXTS)
        if "Documents" in fam_set:
            allowed_exts.update(PDF_EXTS)
    else:
        allowed_exts = set(IMAGE_EXTS | PDF_EXTS)

    if not allowed_exts:
        return stats

    media_exts = tuple(sorted(allowed_exts))
    placeholders = ",".join("?" for _ in media_exts)
    clauses = [
        "b.kind = 'BINARY'",
        "b.status = 'ACTIVE'",
        "i.state = 'PRESENT'",
        "i.is_trashed = 0",
        f"LOWER(COALESCE(i.ext, '')) IN ({placeholders})",
    ]
    params: list[object] = list(media_exts)

    if not include_project_internals:
        clauses.append("i.is_project_internal = 0")
    if node_ids:
        n_list = sorted(set(node_ids))
        clauses.append(f"i.node_id IN ({','.join('?' for _ in n_list)})")
        params.extend(n_list)
    if root_ids:
        r_list = sorted(set(root_ids))
        clauses.append(f"i.root_id IN ({','.join('?' for _ in r_list)})")
        params.extend(r_list)

    blobs = conn.execute(
        f"""
        SELECT DISTINCT b.blob_id, b.byte_size, b.width, b.height,
                        b.text_hash, b.visual_hash, b.thumb_path,
                        LOWER(COALESCE(i.ext, '')) AS inst_ext
        FROM blobs b
        JOIN instances i ON i.blob_id = b.blob_id
        WHERE {' AND '.join(clauses)}
        ORDER BY b.blob_id
        """,
        tuple(params),
    ).fetchall()

    # Deduplicate by blob_id preserving first matching ext
    seen_blob_ids: set[int] = set()
    unique_blobs = []
    for r in blobs:
        bid = int(r["blob_id"])
        if bid not in seen_blob_ids:
            seen_blob_ids.add(bid)
            unique_blobs.append(r)

    eligible_blob_ids: set[int] = set()
    dims_by_blob: dict[int, tuple[int | None, int | None]] = {}
    visual_eligible_ids: set[int] = set()

    total = len(unique_blobs)
    for idx, row in enumerate(unique_blobs, start=1):
        blob_id = int(row["blob_id"])
        byte_size = int(row["byte_size"] or 0)
        ext = str(row["inst_ext"] or "")
        is_pdf = ext in PDF_EXTS
        is_img = ext in IMAGE_EXTS
        width = int(row["width"]) if row["width"] is not None else None
        height = int(row["height"]) if row["height"] is not None else None
        text_hash = row["text_hash"]
        visual_hash = row["visual_hash"]
        thumb_path = Path(row["thumb_path"]) if row["thumb_path"] else None

        # Pre-check byte size & known dimensions for images (skip tiny UI icons early)
        if is_img:
            if byte_size < min_image_bytes:
                stats["skipped_small"] += 1
                if progress_cb is not None:
                    progress_cb(idx, total)
                continue
            if width is not None and height is not None and (
                width < min_image_dim or height < min_image_dim
            ):
                stats["skipped_small"] += 1
                if progress_cb is not None:
                    progress_cb(idx, total)
                continue

        local_path: Path | None = None
        if text_hash is None or visual_hash is None or (width is None or height is None):
            local_path, found_ext = _find_local_file_for_blob(
                conn, blob_id, include_project_internals=include_project_internals
            )
            if found_ext:
                ext = found_ext
                is_pdf = ext in PDF_EXTS
                is_img = ext in IMAGE_EXTS

        skip_visual = False
        try:
            if local_path is not None and is_pdf:
                if text_hash is None:
                    th = compute_pdf_text_hash(local_path)
                    if th is not None:
                        conn.execute(
                            "UPDATE blobs SET text_hash = ? WHERE blob_id = ?",
                            (th, blob_id),
                        )
                        text_hash = th
                        stats["hashed_text"] += 1
                if visual_hash is None or width is None or height is None:
                    vh, w, h, _std, reason = _analyze_visual(
                        local_path,
                        is_pdf=True,
                        min_dim=min_image_dim,
                        min_stddev=min_grayscale_stddev,
                    )
                    width, height = w, h
                    if reason == "low_entropy":
                        stats["skipped_low_entropy"] += 1
                        skip_visual = True
                    elif vh is not None:
                        conn.execute(
                            "UPDATE blobs SET visual_hash = ?, width = COALESCE(width, ?), height = COALESCE(height, ?) WHERE blob_id = ?",
                            (vh, w, h, blob_id),
                        )
                        visual_hash = vh
                        stats["hashed_visual"] += 1
                elif visual_hash is not None:
                    # Cached visual_hash kept; PDF dims already known
                    pass
            elif local_path is not None and is_img:
                if visual_hash is None or width is None or height is None:
                    vh, w, h, _std, reason = _analyze_visual(
                        local_path,
                        is_pdf=False,
                        min_dim=min_image_dim,
                        min_stddev=min_grayscale_stddev,
                    )
                    width, height = w, h
                    conn.execute(
                        "UPDATE blobs SET width = COALESCE(width, ?), height = COALESCE(height, ?) WHERE blob_id = ?",
                        (w, h, blob_id),
                    )
                    if reason == "too_small_dims":
                        stats["skipped_small"] += 1
                        skip_visual = True
                    elif reason == "low_entropy":
                        stats["skipped_low_entropy"] += 1
                        skip_visual = True
                    elif vh is not None:
                        conn.execute(
                            "UPDATE blobs SET visual_hash = ? WHERE blob_id = ?",
                            (vh, blob_id),
                        )
                        visual_hash = vh
                        stats["hashed_visual"] += 1
            elif visual_hash is None and thumb_path is not None and thumb_path.is_file():
                vh, w, h, _std, reason = _analyze_visual(
                    thumb_path,
                    is_pdf=False,
                    min_dim=min_image_dim,
                    min_stddev=min_grayscale_stddev,
                )
                if width is None or height is None:
                    width, height = w, h
                if reason == "too_small_dims":
                    stats["skipped_small"] += 1
                    skip_visual = True
                elif reason == "low_entropy":
                    stats["skipped_low_entropy"] += 1
                    skip_visual = True
                elif vh is not None:
                    conn.execute(
                        "UPDATE blobs SET visual_hash = ? WHERE blob_id = ?",
                        (vh, blob_id),
                    )
                    visual_hash = vh
                    stats["hashed_visual"] += 1
        except Exception:
            stats["errors"] += 1

        eligible_blob_ids.add(blob_id)
        dims_by_blob[blob_id] = (width, height)
        if not skip_visual and visual_hash is not None:
            visual_eligible_ids.add(blob_id)

        if progress_cb is not None:
            progress_cb(idx, total)

    conn.commit()

    if not eligible_blob_ids:
        return stats

    id_list = sorted(eligible_blob_ids)
    # Emit TEXT_HASH pairs for eligible PDFs only
    by_text: dict[str, list[int]] = defaultdict(list)
    for start in range(0, len(id_list), 900):
        chunk = id_list[start : start + 900]
        ph = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT blob_id, text_hash FROM blobs WHERE text_hash IS NOT NULL AND blob_id IN ({ph}) ORDER BY blob_id",
            tuple(chunk),
        ).fetchall():
            by_text[row["text_hash"]].append(int(row["blob_id"]))

    for ids in by_text.values():
        if len(ids) < 2:
            continue
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                if _upsert_pair(conn, ids[i], ids[j], "TEXT_HASH", 1.0):
                    stats["text_pairs_created"] += 1

    # Emit VISUAL_PHASH pairs for eligible blobs with aspect-ratio compatibility
    v_ids = sorted(visual_eligible_ids)
    parsed: list[tuple[int, int, int | None, int | None]] = []
    for start in range(0, len(v_ids), 900):
        chunk = v_ids[start : start + 900]
        ph = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT blob_id, visual_hash, width, height FROM blobs "
            f"WHERE visual_hash IS NOT NULL AND blob_id IN ({ph}) ORDER BY blob_id",
            tuple(chunk),
        ).fetchall():
            try:
                bid = int(row["blob_id"])
                w, h = dims_by_blob.get(bid, (row["width"], row["height"]))
                if w is None and row["width"] is not None:
                    w = int(row["width"])
                if h is None and row["height"] is not None:
                    h = int(row["height"])
                parsed.append((bid, int(row["visual_hash"], 16), w, h))
            except ValueError:
                continue

    for i in range(len(parsed)):
        id_a, h_a, w_a, ht_a = parsed[i]
        for j in range(i + 1, len(parsed)):
            id_b, h_b, w_b, ht_b = parsed[j]
            dist = (h_a ^ h_b).bit_count()
            if dist <= phash_threshold:
                if not aspect_ratios_compatible(
                    w_a, ht_a, w_b, ht_b, max_ratio=max_aspect_ratio_diff
                ):
                    stats["skipped_aspect_ratio"] += 1
                    continue
                score = round(1.0 - (dist / 64.0), 4)
                if _upsert_pair(conn, id_a, id_b, "VISUAL_PHASH", score):
                    stats["visual_pairs_created"] += 1

    conn.commit()
    return stats
