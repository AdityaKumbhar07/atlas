"""Laptop-only background WebP thumbnail cache generator (Milestone 1.6).

Caches thumbnails at ``data/thumbs/<sha256[:2]>/<blob_id>.webp`` for:
  - Local Laptop images (via Pillow)
  - Local Laptop PDF Page 1 (via PyMuPDF / fitz)
  - Optional Drive ``thumbnailLink`` on demand (never decoding on remote LAN nodes)
"""

from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path
from typing import Any, Callable

import httpx
from PIL import Image, ImageOps

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_THUMBS_DIR = REPO_ROOT / "data" / "thumbs"
DEFAULT_THUMB_SIZE = (256, 256)

IMAGE_EXTS = frozenset(
    {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".avif"}
)
PDF_EXTS = frozenset({".pdf"})


def thumb_path_for_blob(
    blob_id: int,
    sha256: str | None,
    thumbs_dir: Path = DEFAULT_THUMBS_DIR,
) -> Path:
    bucket = sha256[:2].lower() if sha256 and len(sha256) >= 2 else "xx"
    return thumbs_dir / bucket / f"{blob_id}.webp"


def _join_local_path(root_path: str, parent_dir: str, filename: str) -> Path:
    if parent_dir:
        return Path(root_path) / Path(*parent_dir.split("/")) / filename
    return Path(root_path) / filename


def render_image_thumbnail(
    src_path: Path, dst_path: Path, max_size: tuple[int, int] = DEFAULT_THUMB_SIZE
) -> Path:
    with Image.open(src_path) as img:
        transposed = ImageOps.exif_transpose(img)
        rgb = transposed.convert("RGB") if transposed.mode not in ("RGB", "RGBA") else transposed.copy()
        rgb.thumbnail(max_size, Image.Resampling.LANCZOS)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        rgb.save(dst_path, format="WEBP", quality=80)
    return dst_path


def render_pdf_page1_thumbnail(
    src_path: Path, dst_path: Path, max_size: tuple[int, int] = DEFAULT_THUMB_SIZE
) -> Path:
    import fitz  # PyMuPDF

    with fitz.open(src_path) as doc:
        if doc.page_count < 1:
            raise ValueError(f"PDF has no pages: {src_path}")
        page = doc[0]
        pix = page.get_pixmap(dpi=150, alpha=False)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        img.thumbnail(max_size, Image.Resampling.LANCZOS)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(dst_path, format="WEBP", quality=80)
    return dst_path


def download_drive_thumbnail(
    thumbnail_url: str,
    dst_path: Path,
    *,
    access_token: str | None = None,
    client: httpx.Client | None = None,
    max_size: tuple[int, int] = DEFAULT_THUMB_SIZE,
) -> Path:
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
    owns = client is None
    http = client or httpx.Client(timeout=20.0, follow_redirects=True)
    try:
        resp = http.get(thumbnail_url, headers=headers)
        resp.raise_for_status()
        with Image.open(io.BytesIO(resp.content)) as img:
            rgb = img.convert("RGB") if img.mode not in ("RGB", "RGBA") else img.copy()
            rgb.thumbnail(max_size, Image.Resampling.LANCZOS)
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            rgb.save(dst_path, format="WEBP", quality=80)
        return dst_path
    finally:
        if owns:
            http.close()


def generate_thumbnail_for_blob(
    conn: sqlite3.Connection,
    blob_id: int,
    *,
    thumbs_dir: Path = DEFAULT_THUMBS_DIR,
    max_size: tuple[int, int] = DEFAULT_THUMB_SIZE,
    drive_token_provider: Callable[[str], str | None] | None = None,
    http_client: httpx.Client | None = None,
) -> Path | None:
    """Generate and persist a WebP thumbnail for a single blob if feasible locally."""
    blob = conn.execute(
        "SELECT blob_id, sha256, kind, thumb_path FROM blobs WHERE blob_id = ?",
        (blob_id,),
    ).fetchone()
    if blob is None or blob["kind"] != "BINARY":
        return None
    if blob["thumb_path"] and Path(blob["thumb_path"]).is_file():
        return Path(blob["thumb_path"])

    dst = thumb_path_for_blob(blob_id, blob["sha256"], thumbs_dir=thumbs_dir)

    # Strictly prefer LOCAL_FS instances (never decode on remote LAN agents).
    local_rows = conn.execute(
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

    for row in local_rows:
        ext = (row["ext"] or Path(row["filename"]).suffix).lower()
        src = _join_local_path(row["root_path"], row["parent_dir"], row["filename"])
        if not src.is_file():
            continue
        if ext in IMAGE_EXTS:
            out = render_image_thumbnail(src, dst, max_size=max_size)
            w: int | None = None
            h: int | None = None
            try:
                with Image.open(src) as im:
                    t = ImageOps.exif_transpose(im)
                    w, h = int(t.width), int(t.height)
            except Exception:
                pass
            conn.execute(
                "UPDATE blobs SET thumb_path = ?, width = COALESCE(width, ?), height = COALESCE(height, ?) WHERE blob_id = ?",
                (str(out), w, h, blob_id),
            )
            conn.commit()
            return out
        if ext in PDF_EXTS:
            out = render_pdf_page1_thumbnail(src, dst, max_size=max_size)
            conn.execute(
                "UPDATE blobs SET thumb_path = ? WHERE blob_id = ?",
                (str(out), blob_id),
            )
            conn.commit()
            return out

    # Optional on-demand Drive thumbnailLink fallback
    drive_rows = conn.execute(
        """
        SELECT i.node_id, i.meta_json
        FROM instances i
        JOIN nodes n ON n.node_id = i.node_id
        WHERE i.blob_id = ? AND i.state = 'PRESENT' AND i.is_trashed = 0
              AND n.connector_type = 'GDRIVE'
        """,
        (blob_id,),
    ).fetchall()
    for row in drive_rows:
        meta_raw = row["meta_json"]
        if not meta_raw:
            continue
        try:
            meta = json.loads(meta_raw)
        except (TypeError, ValueError):
            continue
        thumb_url = meta.get("thumbnail_link")
        if not thumb_url:
            continue
        token = drive_token_provider(row["node_id"]) if drive_token_provider else None
        try:
            out = download_drive_thumbnail(
                thumb_url,
                dst,
                access_token=token,
                client=http_client,
                max_size=max_size,
            )
            conn.execute(
                "UPDATE blobs SET thumb_path = ? WHERE blob_id = ?",
                (str(out), blob_id),
            )
            conn.commit()
            return out
        except Exception:
            continue

    return None


def generate_local_thumbnails(
    conn: sqlite3.Connection,
    *,
    thumbs_dir: Path = DEFAULT_THUMBS_DIR,
    max_size: tuple[int, int] = DEFAULT_THUMB_SIZE,
    limit: int | None = None,
    include_project_internals: bool = False,
    node_ids: set[str] | list[str] | None = None,
    root_ids: set[str] | list[str] | None = None,
    families: set[str] | list[str] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict[str, int]:
    """Batch-generate WebP thumbnails for Laptop-accessible image/PDF blobs."""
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
        return {"processed": 0, "generated": 0, "errors": 0}

    media_exts = tuple(sorted(allowed_exts))
    placeholders = ",".join("?" for _ in media_exts)
    clauses = [
        "b.kind = 'BINARY'",
        f"LOWER(COALESCE(i.ext, '')) IN ({placeholders})",
        "(b.thumb_path IS NULL OR b.thumb_path = '')",
        "i.state = 'PRESENT'",
        "i.is_trashed = 0",
        "n.connector_type = 'LOCAL_FS'",
    ]
    params: list[Any] = list(media_exts)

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

    sql = f"""
        SELECT DISTINCT b.blob_id
        FROM blobs b
        JOIN instances i ON i.blob_id = b.blob_id
        JOIN nodes n ON n.node_id = i.node_id
        WHERE {' AND '.join(clauses)}
        ORDER BY b.blob_id
    """
    rows = conn.execute(sql, tuple(params)).fetchall()
    if limit is not None:
        rows = rows[:limit]

    stats = {"processed": 0, "generated": 0, "errors": 0}
    total = len(rows)
    for idx, row in enumerate(rows, start=1):
        stats["processed"] += 1
        try:
            out = generate_thumbnail_for_blob(
                conn, int(row["blob_id"]), thumbs_dir=thumbs_dir, max_size=max_size
            )
            if out is not None:
                stats["generated"] += 1
        except Exception:
            stats["errors"] += 1
        if progress_cb is not None:
            progress_cb(idx, total)
    return stats
