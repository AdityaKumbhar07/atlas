"""Dynamic Extension Taxonomy for Project Atlas (Milestone 1.5C).

Replaces rigid Tier 1 / Tier 2 / Tier 3 buckets by querying all distinct
extensions observed in ``atlas.db`` and grouping them into collapsible
File Families with live per-extension counts.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any

FAMILY_ORDER: tuple[str, ...] = (
    "Images",
    "Videos",
    "Documents",
    "Office",
    "3D & Game Dev",
    "Code & Config",
    "Archives",
    "Audio",
    "Executables",
    "Other/Unknown",
)

FAMILY_EXTENSIONS: dict[str, frozenset[str]] = {
    "Images": frozenset(
        {
            ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff",
            ".heic", ".heif", ".raw", ".cr2", ".nef", ".arw", ".dng", ".svg",
            ".avif", ".ico", ".psd", ".exr", ".hdr", ".tga",
        }
    ),
    "Videos": frozenset(
        {
            ".mp4", ".mov", ".mkv", ".avi", ".wmv", ".flv", ".webm", ".m4v",
            ".3gp", ".mts", ".m2ts", ".mpg", ".mpeg", ".ogv",
        }
    ),
    "Documents": frozenset(
        {
            ".pdf", ".txt", ".md", ".rst", ".rtf", ".odt", ".epub", ".tex",
            ".log", ".srt", ".vtt",
        }
    ),
    "Office": frozenset(
        {
            ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv", ".tsv",
            ".ods", ".odp", ".accdb", ".mdb",
        }
    ),
    "3D & Game Dev": frozenset(
        {
            ".uproject", ".uasset", ".umap", ".blend", ".fbx", ".obj", ".glb",
            ".gltf", ".dae", ".stl", ".unity", ".prefab", ".mat", ".shader",
            ".hlsl", ".glsl", ".spv", ".pak", ".wad",
        }
    ),
    "Code & Config": frozenset(
        {
            ".py", ".js", ".ts", ".jsx", ".tsx", ".c", ".h", ".cpp", ".hpp",
            ".cc", ".cs", ".java", ".kt", ".go", ".rs", ".rb", ".php", ".sh",
            ".bat", ".ps1", ".sql", ".html", ".htm", ".css", ".scss", ".json",
            ".jsonl", ".xml", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".cmake",
            ".gradle",
        }
    ),
    "Archives": frozenset(
        {
            ".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz", ".zst",
            ".iso", ".cab", ".tgz", ".tbz2",
        }
    ),
    "Audio": frozenset(
        {
            ".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg", ".opus", ".wma",
            ".aiff", ".mid", ".midi",
        }
    ),
    "Executables": frozenset(
        {
            ".exe", ".msi", ".dll", ".so", ".dylib", ".apk", ".aab", ".appimage",
            ".sys", ".com", ".dmg", ".deb", ".rpm",
        }
    ),
}

_EXT_TO_FAMILY: dict[str, str] = {
    ext: family
    for family, exts in FAMILY_EXTENSIONS.items()
    for ext in exts
}

TEXT_PREVIEW_EXTENSIONS: frozenset[str] = (
    FAMILY_EXTENSIONS["Code & Config"]
    | frozenset({".txt", ".md", ".rst", ".log", ".csv", ".tsv", ".srt", ".vtt"})
)


def normalize_ext(ext: str | None) -> str:
    if not ext:
        return ""
    s = str(ext).strip().lower()
    if not s:
        return ""
    return s if s.startswith(".") else f".{s}"


def classify_extension(ext: str | None) -> str:
    """Map a file extension to one of the canonical File Families."""
    return _EXT_TO_FAMILY.get(normalize_ext(ext), "Other/Unknown")


def extensions_for_family(family: str) -> frozenset[str]:
    return FAMILY_EXTENSIONS.get(family, frozenset())


def known_classified_extensions() -> frozenset[str]:
    return frozenset(_EXT_TO_FAMILY.keys())


def display_ext_label(ext: str | None) -> str:
    norm = normalize_ext(ext)
    return norm if norm else "(no ext)"


def fetch_extension_taxonomy(
    conn: sqlite3.Connection, *, state: str | None = "PRESENT"
) -> list[dict[str, Any]]:
    """Query all distinct extensions in ``atlas.db`` grouped by File Family.

    Returns ordered list of dicts:
      ``[{"family": str, "count": int, "extensions": [{"ext": str, "label": str, "count": int}, ...]}, ...]``
    """
    if state is not None:
        rows = conn.execute(
            """
            SELECT LOWER(COALESCE(ext, '')) AS ext_norm, COUNT(*) AS cnt
            FROM instances
            WHERE state = ?
            GROUP BY ext_norm
            ORDER BY cnt DESC, ext_norm
            """,
            (state,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT LOWER(COALESCE(ext, '')) AS ext_norm, COUNT(*) AS cnt
            FROM instances
            GROUP BY ext_norm
            ORDER BY cnt DESC, ext_norm
            """
        ).fetchall()

    return group_extension_counts(
        [(str(r["ext_norm"]), int(r["cnt"])) for r in rows]
    )


def group_extension_counts(
    ext_counts: list[tuple[str, int]],
) -> list[dict[str, Any]]:
    """Group ``(ext, count)`` tuples into ordered File Family buckets."""
    by_family: dict[str, list[dict[str, Any]]] = defaultdict(list)
    family_totals: dict[str, int] = defaultdict(int)

    for raw_ext, cnt in ext_counts:
        norm = normalize_ext(raw_ext)
        fam = classify_extension(norm)
        by_family[fam].append(
            {"ext": norm, "label": display_ext_label(norm), "count": int(cnt)}
        )
        family_totals[fam] += int(cnt)

    result: list[dict[str, Any]] = []
    for fam in FAMILY_ORDER:
        items = by_family.get(fam)
        if not items:
            continue
        items.sort(key=lambda x: (-x["count"], x["ext"]))
        result.append(
            {
                "family": fam,
                "count": family_totals[fam],
                "extensions": items,
            }
        )
    return result
