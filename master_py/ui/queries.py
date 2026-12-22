"""Indexed SQLite read queries, composable faceted filtering & backup helper (Milestone 1.5C)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from master_py.db.connection import DEFAULT_DB_PATH, get_connection, init_db
from master_py.db.repository import find_overlapping_roots_for_node
from master_py.ui.ext_taxonomy import (
    classify_extension,
    display_ext_label,
    extensions_for_family,
    group_extension_counts,
    known_classified_extensions,
    normalize_ext,
)

COPY_STATUS_OPTIONS: tuple[tuple[str, str], ...] = (
    ("DUPLICATES", "Exact Dupe (2+)"),
    ("UNIQUE", "Unique (1)"),
    ("PHOTOS_ONLY", "Photos-Only"),
    ("ZERO_COPIES", "Zero Copies"),
    ("EMPTY", "Empty (0 B)"),
    ("CLOUD_NATIVE", "Cloud Native"),
    ("CLOUD_STUB", "Cloud Stub"),
)

SIZE_RANGE_OPTIONS: tuple[tuple[str, str, int | None, int | None], ...] = (
    ("TINY", "0 – 10 KB", 0, 10 * 1024),
    ("SMALL", "10 KB – 1 MB", 10 * 1024, 1024 * 1024),
    ("MEDIUM", "1 MB – 100 MB", 1024 * 1024, 100 * 1024 * 1024),
    ("LARGE", "100 MB – 1 GB", 100 * 1024 * 1024, 1024 * 1024 * 1024),
    ("HUGE", "> 1 GB", 1024 * 1024 * 1024, None),
)

DATE_RANGE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("LAST_7D", "Last 7 Days"),
    ("LAST_30D", "Last 30 Days"),
    ("LAST_YEAR", "Last Year"),
    ("OLDER", "Older (> 1 yr)"),
)

_SIZE_LABEL = {k: lbl for k, lbl, _, _ in SIZE_RANGE_OPTIONS}
_COPY_LABEL = dict(COPY_STATUS_OPTIONS)
_DATE_LABEL = dict(DATE_RANGE_OPTIONS)

_COPY_PREDICATES: dict[str, str] = {
    "DUPLICATES": (
        "(b.kind = 'BINARY' AND b.blob_id IN ("
        "SELECT blob_id FROM instances WHERE state = 'PRESENT' AND is_trashed = 0 "
        "GROUP BY blob_id HAVING COUNT(*) > 1))"
    ),
    "UNIQUE": (
        "(b.kind != 'EMPTY' AND b.blob_id IN ("
        "SELECT blob_id FROM instances WHERE state = 'PRESENT' AND is_trashed = 0 "
        "GROUP BY blob_id HAVING COUNT(*) = 1))"
    ),
    "PHOTOS_ONLY": (
        "(n.node_class = 'SNAPSHOT_ONLY' AND NOT EXISTS ("
        "SELECT 1 FROM instances i2 JOIN nodes n2 ON n2.node_id = i2.node_id "
        "WHERE i2.blob_id = b.blob_id AND i2.state = 'PRESENT' AND i2.is_trashed = 0 "
        "AND n2.node_class = 'CONTROLLABLE'))"
    ),
    "ZERO_COPIES": "(b.status = 'ZERO_COPIES')",
    "EMPTY": "(b.kind = 'EMPTY')",
    "CLOUD_NATIVE": "(b.kind = 'CLOUD_NATIVE')",
    "CLOUD_STUB": "(b.kind = 'CLOUD_STUB')",
}


@dataclass
class FacetFilterState:
    """Composable multi-select facet state (OR within group, AND across groups)."""

    node_ids: set[str] = field(default_factory=set)
    volume_ids: set[str] = field(default_factory=set)
    families: set[str] = field(default_factory=set)
    extensions: set[str] = field(default_factory=set)
    copy_statuses: set[str] = field(default_factory=set)
    size_ranges: set[str] = field(default_factory=set)
    date_ranges: set[str] = field(default_factory=set)
    hide_project_internals: bool = False
    hide_trashed: bool = False
    search_text: str = ""
    root_id: str | None = None
    parent_dir: str | None = None

    def has_any_facet(self) -> bool:
        return bool(
            self.node_ids
            or self.volume_ids
            or self.families
            or self.extensions
            or self.copy_statuses
            or self.size_ranges
            or self.date_ranges
            or self.hide_project_internals
            or self.hide_trashed
            or self.search_text.strip()
        )

    def clear(self, *, keep_tree: bool = True) -> None:
        self.node_ids.clear()
        self.volume_ids.clear()
        self.families.clear()
        self.extensions.clear()
        self.copy_statuses.clear()
        self.size_ranges.clear()
        self.date_ranges.clear()
        self.hide_project_internals = False
        self.hide_trashed = False
        self.search_text = ""
        if not keep_tree:
            self.root_id = None
            self.parent_dir = None

    def active_pills(
        self,
        *,
        node_names: dict[str, str] | None = None,
        volume_names: dict[str, str] | None = None,
    ) -> list[tuple[str, str, str]]:
        pills: list[tuple[str, str, str]] = []
        nn = node_names or {}
        vn = volume_names or {}
        for nid in sorted(self.node_ids):
            pills.append(("node", nid, f"Node: {nn.get(nid, nid[:8])}"))
        for vid in sorted(self.volume_ids):
            pills.append(("volume", vid, f"Vol: {vn.get(vid, vid[:12])}"))
        for fam in sorted(self.families):
            pills.append(("family", fam, fam))
        for ext in sorted(self.extensions):
            pills.append(("ext", ext, display_ext_label(ext)))
        for st in sorted(self.copy_statuses):
            pills.append(("copy_status", st, _COPY_LABEL.get(st, st)))
        for sr in sorted(self.size_ranges):
            pills.append(("size_range", sr, _SIZE_LABEL.get(sr, sr)))
        for dr in sorted(self.date_ranges):
            pills.append(("date_range", dr, _DATE_LABEL.get(dr, dr)))
        if self.hide_project_internals:
            pills.append(("scope", "hide_project_internals", "Hide Project Internals"))
        if self.hide_trashed:
            pills.append(("scope", "hide_trashed", "Hide Trashed"))
        if self.search_text.strip():
            pills.append(("search", self.search_text.strip(), f"“{self.search_text.strip()}”"))
        return pills

    def remove_pill(self, group: str, value: str) -> None:
        if group == "node":
            self.node_ids.discard(value)
        elif group == "volume":
            self.volume_ids.discard(value)
        elif group == "family":
            self.families.discard(value)
        elif group == "ext":
            self.extensions.discard(value)
        elif group == "copy_status":
            self.copy_statuses.discard(value)
        elif group == "size_range":
            self.size_ranges.discard(value)
        elif group == "date_range":
            self.date_ranges.discard(value)
        elif group == "scope" and value == "hide_project_internals":
            self.hide_project_internals = False
        elif group == "scope" and value == "hide_trashed":
            self.hide_trashed = False
        elif group == "search":
            self.search_text = ""


def _legacy_mode_to_state(
    filter_mode: str,
    *,
    node_id: str | None = None,
    root_id: str | None = None,
    parent_dir: str | None = None,
    search_text: str = "",
) -> FacetFilterState:
    st = FacetFilterState(
        root_id=root_id,
        parent_dir=parent_dir,
        search_text=search_text,
    )
    if node_id:
        st.node_ids.add(node_id)
    if filter_mode in _COPY_PREDICATES:
        st.copy_statuses.add(filter_mode)
    elif filter_mode == "TIER_1":
        st.families.update(("Images", "Videos"))
        st.extensions.add(".pdf")
    elif filter_mode == "TIER_2":
        st.families.add("Office")
    elif filter_mode == "TIER_3":
        st.families.update(("3D & Game Dev", "Code & Config", "Archives", "Audio", "Executables", "Other/Unknown"))
    return st


def _date_cutoff_isos(now_utc: datetime | None = None) -> tuple[str, str, str]:
    now = now_utc or datetime.now(timezone.utc)
    d7 = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    d30 = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    d365 = (now - timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return d7, d30, d365


def _size_bucket_sql(bucket_key: str) -> tuple[str, list[Any]] | None:
    for key, _lbl, lo, hi in SIZE_RANGE_OPTIONS:
        if key != bucket_key:
            continue
        if lo is not None and hi is not None:
            return "(b.byte_size >= ? AND b.byte_size < ?)", [lo, hi]
        if lo is not None:
            return "(b.byte_size >= ?)", [lo]
    return None


def _date_bucket_sql(
    bucket_key: str, cutoffs: tuple[str, str, str]
) -> tuple[str, list[Any]] | None:
    d7, d30, d365 = cutoffs
    col = "COALESCE(i.mtime_utc, i.captured_utc, '')"
    if bucket_key == "LAST_7D":
        return f"({col} >= ?)", [d7]
    if bucket_key == "LAST_30D":
        return f"({col} >= ? AND {col} < ?)", [d30, d7]
    if bucket_key == "LAST_YEAR":
        return f"({col} >= ? AND {col} < ?)", [d365, d30]
    if bucket_key == "OLDER":
        return f"({col} != '' AND {col} < ?)", [d365]
    return None


def _build_where(
    state: FacetFilterState,
    *,
    include_subfolders: bool = True,
    exclude_group: str | None = None,
    cutoffs: tuple[str, str, str] | None = None,
) -> tuple[str, list[Any]]:
    """Build parameterized SQL WHERE clause enforcing OR-within-group, AND-across-groups."""
    clauses: list[str] = ["1 = 1"]
    params: list[Any] = []
    date_cutoffs = cutoffs or _date_cutoff_isos()

    # Base state filter: allow ZERO_COPIES rows when ZERO_COPIES status is active or being counted
    allow_zero_copies = (
        exclude_group == "copy_status" or "ZERO_COPIES" in state.copy_statuses
    )
    if state.copy_statuses == {"ZERO_COPIES"} and exclude_group != "copy_status":
        clauses.append("b.status = 'ZERO_COPIES'")
    elif allow_zero_copies:
        clauses.append("(i.state = 'PRESENT' OR b.status = 'ZERO_COPIES')")
    else:
        clauses.append("i.state = 'PRESENT'")

    # Tree navigation scope (always applied)
    if state.root_id:
        clauses.append("i.root_id = ?")
        params.append(state.root_id)
    if state.parent_dir is not None:
        if include_subfolders and state.parent_dir:
            clauses.append("(i.parent_dir = ? OR i.parent_dir LIKE ?)")
            params.extend((state.parent_dir, f"{state.parent_dir}/%"))
        else:
            clauses.append("i.parent_dir = ?")
            params.append(state.parent_dir)

    if state.search_text.strip():
        clauses.append("(i.filename LIKE ? OR i.parent_dir LIKE ?)")
        pat = f"%{state.search_text.strip()}%"
        params.extend((pat, pat))

    # Facet group 1: Nodes / Volumes (OR within group)
    if exclude_group != "node_vol" and (state.node_ids or state.volume_ids):
        sub: list[str] = []
        if state.node_ids:
            n_sorted = sorted(state.node_ids)
            ph = ",".join("?" for _ in n_sorted)
            sub.append(f"i.node_id IN ({ph})")
            params.extend(n_sorted)
        if state.volume_ids:
            v_sorted = sorted(state.volume_ids)
            ph = ",".join("?" for _ in v_sorted)
            sub.append(f"i.volume_id IN ({ph})")
            params.extend(v_sorted)
        clauses.append(f"({' OR '.join(sub)})")

    # Facet group 2: File Family & Exact Extensions (OR within group)
    if exclude_group != "file_type" and (state.families or state.extensions):
        selected_exts: set[str] = {normalize_ext(e) for e in state.extensions}
        include_other = "Other/Unknown" in state.families
        for fam in state.families:
            if fam != "Other/Unknown":
                selected_exts.update(extensions_for_family(fam))

        sub = []
        if selected_exts:
            e_sorted = sorted(selected_exts)
            ph = ",".join("?" for _ in e_sorted)
            sub.append(f"LOWER(COALESCE(i.ext, '')) IN ({ph})")
            params.extend(e_sorted)
        if include_other:
            known = sorted(known_classified_extensions())
            ph = ",".join("?" for _ in known)
            sub.append(f"LOWER(COALESCE(i.ext, '')) NOT IN ({ph})")
            params.extend(known)
        if sub:
            clauses.append(f"({' OR '.join(sub)})")

    # Facet group 3: Copy Status (OR within group)
    if exclude_group != "copy_status" and state.copy_statuses:
        sub = [_COPY_PREDICATES[k] for k in sorted(state.copy_statuses) if k in _COPY_PREDICATES]
        if sub:
            clauses.append(f"({' OR '.join(sub)})")

    # Facet group 4: Size Range (OR within group)
    if exclude_group != "size_range" and state.size_ranges:
        sub = []
        for sk in sorted(state.size_ranges):
            built = _size_bucket_sql(sk)
            if built is not None:
                sql_part, part_params = built
                sub.append(sql_part)
                params.extend(part_params)
        if sub:
            clauses.append(f"({' OR '.join(sub)})")

    # Facet group 5: Date Range (OR within group)
    if exclude_group != "date_range" and state.date_ranges:
        sub = []
        for dk in sorted(state.date_ranges):
            built = _date_bucket_sql(dk, date_cutoffs)
            if built is not None:
                sql_part, part_params = built
                sub.append(sql_part)
                params.extend(part_params)
        if sub:
            clauses.append(f"({' OR '.join(sub)})")

    # Facet group 6: Scope Flags (AND)
    if exclude_group != "scope":
        if state.hide_project_internals:
            clauses.append("i.is_project_internal = 0")
        if state.hide_trashed:
            clauses.append("i.is_trashed = 0")

    return " AND ".join(clauses), params


def human_bytes(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "-"
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


def fetch_node_folder_tree(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """Return mapping ``node_id -> [{root_id, root_path, volume_id, scope_rel_dir, overlaps, is_subscope, parent_root_path, parent_dirs}]``."""
    nodes = conn.execute(
        "SELECT node_id, display_name, node_class, connector_type, last_sync_utc "
        "FROM nodes ORDER BY display_name, node_id"
    ).fetchall()
    result: dict[str, list[dict[str, Any]]] = {}
    for n in nodes:
        nid = n["node_id"]
        roots = conn.execute(
            "SELECT root_id, root_path, volume_id, scope_rel_dir, is_enabled "
            "FROM scan_roots WHERE node_id = ? ORDER BY root_path",
            (nid,),
        ).fetchall()
        root_list: list[dict[str, Any]] = []
        for r in roots:
            overlaps = find_overlapping_roots_for_node(
                conn,
                nid,
                r["root_path"],
                volume_id=r["volume_id"],
                scope_rel_dir=r["scope_rel_dir"] or "",
                exclude_root_id=r["root_id"],
            )
            parent_ov = [o for o in overlaps if o["overlap_type"] == "PARENT_OF"]
            dirs = [
                row[0]
                for row in conn.execute(
                    """
                    SELECT DISTINCT parent_dir FROM instances
                    WHERE node_id = ? AND root_id = ? AND state = 'PRESENT'
                    ORDER BY parent_dir
                    """,
                    (nid, r["root_id"]),
                ).fetchall()
            ]
            root_list.append(
                {
                    "root_id": r["root_id"],
                    "root_path": r["root_path"],
                    "volume_id": r["volume_id"],
                    "scope_rel_dir": r["scope_rel_dir"] or "",
                    "is_enabled": r["is_enabled"],
                    "overlaps": overlaps,
                    "is_subscope": bool(parent_ov),
                    "parent_root_path": parent_ov[0]["root_path"] if parent_ov else None,
                    "parent_dirs": dirs,
                }
            )
        result[nid] = root_list
    return result


def _get_blob_copy_stats(conn: sqlite3.Connection) -> dict[int, tuple[int, bool]]:
    """Single-pass map: ``blob_id -> (active_non_trashed_copies, has_controllable_copy)``."""
    rows = conn.execute(
        """
        SELECT i.blob_id,
               COUNT(*) AS cnt,
               MAX(CASE WHEN n.node_class = 'CONTROLLABLE' THEN 1 ELSE 0 END) AS has_ctrl
        FROM instances i
        JOIN nodes n ON n.node_id = i.node_id
        WHERE i.state = 'PRESENT' AND i.is_trashed = 0
        GROUP BY i.blob_id
        """
    ).fetchall()
    return {int(r[0]): (int(r[1]), bool(r[2])) for r in rows}


def compute_facet_counts(
    conn: sqlite3.Connection,
    state: FacetFilterState,
    *,
    include_subfolders: bool = True,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Single-pass cross-filtered live counts for every facet group (~280 ms on 60k+ rows)."""
    cutoffs = _date_cutoff_isos(now_utc)
    d7, d30, d365 = cutoffs

    # Base SQL scope: only tree navigation + search (fast!)
    clauses = ["(i.state = 'PRESENT' OR b.status = 'ZERO_COPIES')"]
    params: list[Any] = []
    if state.root_id:
        clauses.append("i.root_id = ?")
        params.append(state.root_id)
    if state.parent_dir is not None:
        if include_subfolders and state.parent_dir:
            clauses.append("(i.parent_dir = ? OR i.parent_dir LIKE ?)")
            params.extend((state.parent_dir, f"{state.parent_dir}/%"))
        else:
            clauses.append("i.parent_dir = ?")
            params.append(state.parent_dir)
    if state.search_text.strip():
        clauses.append("(i.filename LIKE ? OR i.parent_dir LIKE ?)")
        pat = f"%{state.search_text.strip()}%"
        params.extend((pat, pat))

    where_base = " AND ".join(clauses)
    blob_stats = _get_blob_copy_stats(conn)

    # Precompute active sets for fast Python membership checks
    sel_nodes = state.node_ids
    sel_vols = state.volume_ids
    has_nv = bool(sel_nodes or sel_vols)

    sel_exts = {normalize_ext(e) for e in state.extensions}
    include_other = "Other/Unknown" in state.families
    for fam in state.families:
        if fam != "Other/Unknown":
            sel_exts.update(extensions_for_family(fam))
    known_exts = known_classified_extensions()
    has_ft = bool(state.families or state.extensions)

    sel_cs = state.copy_statuses
    has_cs = bool(sel_cs)
    only_zero = sel_cs == {"ZERO_COPIES"}
    allow_zero = "ZERO_COPIES" in sel_cs

    sel_sr = state.size_ranges
    has_sr = bool(sel_sr)

    sel_dr = state.date_ranges
    has_dr = bool(sel_dr)

    hide_proj = state.hide_project_internals
    hide_trash = state.hide_trashed

    node_counts: dict[str, int] = {}
    vol_counts: dict[str, int] = {}
    ext_counts: dict[str, int] = {}
    copy_counts: dict[str, int] = {k: 0 for k, _lbl in COPY_STATUS_OPTIONS}
    size_counts: dict[str, int] = {k: 0 for k, _lbl, _, _ in SIZE_RANGE_OPTIONS}
    date_counts: dict[str, int] = {k: 0 for k, _lbl in DATE_RANGE_OPTIONS}
    proj_cnt = 0
    trash_cnt = 0

    rows = conn.execute(
        f"""
        SELECT
            i.blob_id, i.node_id, i.volume_id, LOWER(COALESCE(i.ext, '')),
            i.state, i.is_project_internal, i.is_trashed,
            COALESCE(i.mtime_utc, i.captured_utc, ''),
            b.byte_size, b.kind, b.status, n.node_class
        FROM instances i
        JOIN blobs b ON b.blob_id = i.blob_id
        JOIN nodes n ON n.node_id = i.node_id
        WHERE {where_base}
        """,
        tuple(params),
    ).fetchall()

    all_db_exts: set[str] = set()
    for (
        bid, nid, vid, ext_norm, i_state, is_proj, is_trash, dt_str,
        byte_size, kind, b_status, n_class
    ) in rows:
        all_db_exts.add(ext_norm)

        # Base state match
        base_ok = (b_status == "ZERO_COPIES") if only_zero else (
            (i_state == "PRESENT" or b_status == "ZERO_COPIES") if allow_zero else (i_state == "PRESENT")
        )
        base_ok_for_cs = (i_state == "PRESENT" or b_status == "ZERO_COPIES")

        # Per-group booleans
        m_nv = (not has_nv) or (nid in sel_nodes) or (vid in sel_vols)
        if not has_ft:
            m_ft = True
        else:
            m_ft = (ext_norm in sel_exts) or (include_other and ext_norm not in known_exts)

        stat = blob_stats.get(int(bid))
        is_dup = bool(stat and kind == "BINARY" and stat[0] > 1)
        is_uniq = bool(stat and kind != "EMPTY" and stat[0] == 1)
        is_po = bool(stat and n_class == "SNAPSHOT_ONLY" and not stat[1])
        is_zc = b_status == "ZERO_COPIES"
        is_em = kind == "EMPTY"
        is_cn = kind == "CLOUD_NATIVE"
        is_st = kind == "CLOUD_STUB"

        if not has_cs:
            m_cs = True
        else:
            m_cs = (
                ("DUPLICATES" in sel_cs and is_dup)
                or ("UNIQUE" in sel_cs and is_uniq)
                or ("PHOTOS_ONLY" in sel_cs and is_po)
                or ("ZERO_COPIES" in sel_cs and is_zc)
                or ("EMPTY" in sel_cs and is_em)
                or ("CLOUD_NATIVE" in sel_cs and is_cn)
                or ("CLOUD_STUB" in sel_cs and is_st)
            )

        if byte_size < 10240:
            s_bucket = "TINY"
        elif byte_size < 1048576:
            s_bucket = "SMALL"
        elif byte_size < 104857600:
            s_bucket = "MEDIUM"
        elif byte_size < 1073741824:
            s_bucket = "LARGE"
        else:
            s_bucket = "HUGE"
        m_sr = (not has_sr) or (s_bucket in sel_sr)

        if not dt_str:
            d_bucket = ""
        elif dt_str >= d7:
            d_bucket = "LAST_7D"
        elif dt_str >= d30:
            d_bucket = "LAST_30D"
        elif dt_str >= d365:
            d_bucket = "LAST_YEAR"
        else:
            d_bucket = "OLDER"
        m_dr = (not has_dr) or (d_bucket in sel_dr)

        m_sc = (not hide_proj or not is_proj) and (not hide_trash or not is_trash)

        # Accumulate cross-filtered counts (exclude each group from its own check)
        if base_ok and m_ft and m_cs and m_sr and m_dr and m_sc:
            node_counts[nid] = node_counts.get(nid, 0) + 1
            vol_counts[vid] = vol_counts.get(vid, 0) + 1
        if base_ok and m_nv and m_cs and m_sr and m_dr and m_sc:
            ext_counts[ext_norm] = ext_counts.get(ext_norm, 0) + 1
        if base_ok_for_cs and m_nv and m_ft and m_sr and m_dr and m_sc:
            if is_zc:
                copy_counts["ZERO_COPIES"] += 1
            if is_em:
                copy_counts["EMPTY"] += 1
            if is_cn:
                copy_counts["CLOUD_NATIVE"] += 1
            if is_st:
                copy_counts["CLOUD_STUB"] += 1
            if is_dup:
                copy_counts["DUPLICATES"] += 1
            if is_uniq:
                copy_counts["UNIQUE"] += 1
            if is_po:
                copy_counts["PHOTOS_ONLY"] += 1
        if base_ok and m_nv and m_ft and m_cs and m_dr and m_sc:
            size_counts[s_bucket] += 1
        if base_ok and m_nv and m_ft and m_cs and m_sr and m_sc and d_bucket:
            date_counts[d_bucket] += 1
        if base_ok and m_nv and m_ft and m_cs and m_sr and m_dr:
            if is_proj:
                proj_cnt += 1
            if is_trash:
                trash_cnt += 1

    # Ensure extensions observed outside current tree scope also appear with 0
    if state.root_id or state.parent_dir is not None or state.search_text.strip():
        all_db_exts.update(
            str(r[0])
            for r in conn.execute("SELECT DISTINCT LOWER(COALESCE(ext, '')) FROM instances").fetchall()
        )
    families = group_extension_counts(
        [(ext, ext_counts.get(ext, 0)) for ext in sorted(all_db_exts)]
    )

    all_nodes = conn.execute(
        "SELECT node_id, display_name FROM nodes ORDER BY display_name, node_id"
    ).fetchall()
    # Only show Volumes as separate filter checkboxes when a volume is shared
    # across multiple nodes (dual-boot) OR its node has >1 distinct non-takeout volume.
    all_vols = conn.execute(
        """
        SELECT v.volume_id, v.volume_fingerprint, v.last_mount_point,
               n.display_name AS owner_name,
               n.node_class AS owner_class,
               (SELECT COUNT(DISTINCT sr.node_id) FROM scan_roots sr WHERE sr.volume_id = v.volume_id) AS node_cnt,
               (SELECT COUNT(DISTINCT sr2.volume_id) FROM scan_roots sr2
                WHERE sr2.node_id = v.last_host_node_id AND sr2.volume_id IS NOT NULL) AS owner_vol_cnt
        FROM storage_volumes v
        LEFT JOIN nodes n ON n.node_id = v.last_host_node_id
        WHERE (
            EXISTS (SELECT 1 FROM scan_roots sr WHERE sr.volume_id = v.volume_id)
            OR EXISTS (SELECT 1 FROM instances i WHERE i.volume_id = v.volume_id)
        )
        AND COALESCE(n.node_class, 'CONTROLLABLE') != 'SNAPSHOT_ONLY'
        ORDER BY v.last_mount_point, v.volume_id
        """
    ).fetchall()
    visible_vols = [
        v for v in all_vols
        if int(v["node_cnt"] or 0) > 1 or int(v["owner_vol_cnt"] or 0) > 1
    ]

    return {
        "nodes": [
            {
                "node_id": n["node_id"],
                "display_name": n["display_name"],
                "count": node_counts.get(n["node_id"], 0),
            }
            for n in all_nodes
        ],
        "volumes": [
            {
                "volume_id": v["volume_id"],
                "volume_fingerprint": v["volume_fingerprint"],
                "last_mount_point": v["last_mount_point"],
                "owner_name": v["owner_name"],
                "node_cnt": int(v["node_cnt"] or 0),
                "count": vol_counts.get(v["volume_id"], 0),
            }
            for v in visible_vols
        ],
        "families": families,
        "copy_statuses": copy_counts,
        "size_ranges": size_counts,
        "date_ranges": date_counts,
        "scope_counts": {
            "project_internals": proj_cnt,
            "trashed": trash_cnt,
        },
    }


def fetch_explorer_rows(
    conn: sqlite3.Connection,
    *,
    facet_state: FacetFilterState | None = None,
    node_id: str | None = None,
    root_id: str | None = None,
    parent_dir: str | None = None,
    include_subfolders: bool = True,
    filter_mode: str = "ALL",
    search_text: str = "",
    limit: int = 5_000,
) -> list[dict[str, Any]]:
    """Fetch explorer rows with pre-computed ``also_on`` pills and dynamic File Family."""
    state = facet_state or _legacy_mode_to_state(
        filter_mode,
        node_id=node_id,
        root_id=root_id,
        parent_dir=parent_dir,
        search_text=search_text,
    )
    where_sql, params = _build_where(state, include_subfolders=include_subfolders)

    sql = f"""
        SELECT
            i.instance_id, i.blob_id, i.node_id, i.root_id, i.volume_id, i.remote_id,
            i.parent_dir, i.filename, i.ext, i.mtime_utc, i.captured_utc,
            i.is_trashed, i.is_project_internal, i.project_root, i.state, i.meta_json,
            b.kind, b.byte_size, b.sha256, b.md5, b.crc32, b.width, b.height,
            b.status AS blob_status,
            b.thumb_path, b.native_ref, b.mime_type,
            n.display_name AS node_name, n.connector_type, n.node_class,
            sr.root_path
        FROM instances i
        JOIN blobs b ON b.blob_id = i.blob_id
        JOIN nodes n ON n.node_id = i.node_id
        JOIN scan_roots sr ON sr.root_id = i.root_id
        WHERE {where_sql}
        ORDER BY i.parent_dir, i.filename
        LIMIT ?
    """
    params.append(limit)
    rows = [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
    for row in rows:
        row["family"] = classify_extension(row.get("ext"))

    if not rows:
        return rows

    row_blob_ids = {int(r["blob_id"]) for r in rows if r.get("kind") != "EMPTY"}
    if not row_blob_ids:
        for row in rows:
            row["also_on"] = []
        return rows

    dup_peers: dict[int, list[dict[str, Any]]] = {}
    id_list = list(row_blob_ids)
    for start in range(0, len(id_list), 900):
        chunk = id_list[start : start + 900]
        ph = ",".join("?" for _ in chunk)
        dup_ids = [
            int(x[0])
            for x in conn.execute(
                f"SELECT blob_id FROM instances WHERE state = 'PRESENT' AND blob_id IN ({ph}) "
                f"GROUP BY blob_id HAVING COUNT(*) > 1",
                tuple(chunk),
            ).fetchall()
        ]
        if not dup_ids:
            continue
        dph = ",".join("?" for _ in dup_ids)
        peer_rows = conn.execute(
            f"""
            SELECT i.instance_id, i.blob_id, i.node_id, i.root_id, i.volume_id,
                   i.remote_id, i.parent_dir, i.filename, i.is_trashed, i.state,
                   i.meta_json, n.display_name AS node_name,
                   n.connector_type, sr.root_path
            FROM instances i
            JOIN nodes n ON n.node_id = i.node_id
            JOIN scan_roots sr ON sr.root_id = i.root_id
            WHERE i.state = 'PRESENT' AND i.blob_id IN ({dph})
            ORDER BY n.display_name, i.parent_dir, i.filename
            """,
            tuple(dup_ids),
        ).fetchall()
        for pr in peer_rows:
            dup_peers.setdefault(int(pr["blob_id"]), []).append(dict(pr))

    for row in rows:
        peers = dup_peers.get(int(row["blob_id"]))
        if not peers:
            row["also_on"] = []
            continue
        seen_nodes: set[str] = set()
        also_on: list[dict[str, Any]] = []
        for cp in peers:
            if cp["instance_id"] == row["instance_id"]:
                continue
            if cp["node_id"] in seen_nodes:
                continue
            seen_nodes.add(cp["node_id"])
            also_on.append(cp)
        row["also_on"] = also_on

    return rows


def fetch_copies_for_blob(conn: sqlite3.Connection, blob_id: int) -> list[dict[str, Any]]:
    """Return all PRESENT copies of a single blob (loaded lazily for Inspector)."""
    rows = conn.execute(
        """
        SELECT i.instance_id, i.blob_id, i.node_id, i.root_id, i.volume_id,
               i.remote_id, i.parent_dir, i.filename, i.is_trashed,
               i.is_project_internal, i.project_root, i.state, i.meta_json,
               n.display_name AS node_name, n.connector_type, sr.root_path
        FROM instances i
        JOIN nodes n ON n.node_id = i.node_id
        JOIN scan_roots sr ON sr.root_id = i.root_id
        WHERE i.blob_id = ? AND i.state = 'PRESENT'
        ORDER BY n.display_name, i.parent_dir, i.filename
        """,
        (blob_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def fetch_blob_history_events(
    conn: sqlite3.Connection, blob_id: int, *, limit: int = 5
) -> list[dict[str, Any]]:
    """Return the last ``limit`` history_events for a specific blob."""
    return fetch_history_events(conn, blob_id=blob_id, limit=limit)


def fetch_text_snippet(local_path: Path, *, max_chars: int = 400) -> str | None:
    """Safely read a short read-only UTF-8 preview snippet from a local text file."""
    try:
        if not local_path.is_file():
            return None
        with local_path.open("rb") as fh:
            raw = fh.read(max_chars * 4)
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        return text[:max_chars] + ("…" if len(text) > max_chars else "")
    except OSError:
        return None


def fetch_pdf_page_count(local_path: Path) -> int | None:
    try:
        import fitz

        with fitz.open(local_path) as doc:
            return int(doc.page_count)
    except Exception:
        return None


def fetch_history_events(
    conn: sqlite3.Connection,
    *,
    event_type: str | None = None,
    blob_id: int | None = None,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if event_type and event_type != "ALL":
        clauses.append("h.event_type = ?")
        params.append(event_type)
    if blob_id is not None:
        clauses.append("h.blob_id = ?")
        params.append(blob_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT h.event_id, h.event_utc, h.run_id, h.blob_id, h.instance_id,
               h.node_id, h.event_type, h.path, h.target_path,
               n.display_name AS node_name
        FROM history_events h
        LEFT JOIN nodes n ON n.node_id = h.node_id
        {where}
        ORDER BY h.event_utc DESC, h.event_id DESC
        LIMIT ?
    """
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def fetch_pending_similarity_pairs(
    conn: sqlite3.Connection, *, verdict: str = "PENDING"
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT p.pair_id, p.blob_id_a, p.blob_id_b, p.match_level,
               p.match_method, p.score, p.verdict,
               ba.byte_size AS size_a, ba.thumb_path AS thumb_a, ba.sha256 AS sha_a,
               bb.byte_size AS size_b, bb.thumb_path AS thumb_b, bb.sha256 AS sha_b
        FROM similarity_pairs p
        JOIN blobs ba ON ba.blob_id = p.blob_id_a
        JOIN blobs bb ON bb.blob_id = p.blob_id_b
        WHERE p.verdict = ?
          AND EXISTS (SELECT 1 FROM instances WHERE blob_id = p.blob_id_a)
          AND EXISTS (SELECT 1 FROM instances WHERE blob_id = p.blob_id_b)
        ORDER BY p.score DESC, p.pair_id
        """,
        (verdict,),
    ).fetchall()

    results: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        for suffix, bid in (("a", r["blob_id_a"]), ("b", r["blob_id_b"])):
            insts = conn.execute(
                """
                SELECT i.parent_dir, i.filename, i.ext, n.display_name, sr.root_path,
                       n.connector_type
                FROM instances i
                JOIN nodes n ON n.node_id = i.node_id
                JOIN scan_roots sr ON sr.root_id = i.root_id
                WHERE i.blob_id = ? AND i.state = 'PRESENT'
                ORDER BY (n.connector_type = 'LOCAL_FS') DESC, i.instance_id
                """,
                (bid,),
            ).fetchall()
            item[f"instances_{suffix}"] = [dict(x) for x in insts]
        results.append(item)
    return results


def backup_database(
    src_db_path: Path | str | None,
    dst_backup_path: Path | str,
) -> Path:
    """Safely back up ``atlas.db`` using SQLite's online ``backup()`` API."""
    src_path = Path(DEFAULT_DB_PATH if src_db_path is None else src_db_path)
    dst_path = Path(dst_backup_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src_conn = get_connection(src_path)
    dst_conn = sqlite3.connect(str(dst_path))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dst_path


def purge_node_catalog(conn: sqlite3.Connection, node_id: str) -> dict[str, int]:
    """Remove a node and its catalog rows from ``atlas.db`` in FK-safe order."""
    counts = {
        "scan_runs": int(
            conn.execute("SELECT COUNT(*) FROM scan_runs WHERE node_id = ?", (node_id,)).fetchone()[0]
        ),
        "instances": int(
            conn.execute("SELECT COUNT(*) FROM instances WHERE node_id = ?", (node_id,)).fetchone()[0]
        ),
        "history_events": int(
            conn.execute("SELECT COUNT(*) FROM history_events WHERE node_id = ?", (node_id,)).fetchone()[0]
        ),
    }
    fk_was_on = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0]) == 1
    if fk_was_on:
        conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM action_items WHERE dst_node_id = ?", (node_id,))
            conn.execute(
                "DELETE FROM action_items WHERE src_instance_id IN (SELECT instance_id FROM instances WHERE node_id = ?)",
                (node_id,),
            )
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS _atlas_cand_blobs (blob_id INTEGER PRIMARY KEY)")
            conn.execute("DELETE FROM _atlas_cand_blobs")
            conn.execute(
                "INSERT OR IGNORE INTO _atlas_cand_blobs (blob_id) "
                "SELECT DISTINCT blob_id FROM instances WHERE node_id = ? "
                "UNION SELECT DISTINCT blob_id FROM history_events WHERE node_id = ?",
                (node_id, node_id),
            )
            conn.execute(
                """
                DELETE FROM history_events
                WHERE node_id = ?
                   OR instance_id IN (SELECT instance_id FROM instances WHERE node_id = ?)
                   OR run_id IN (SELECT run_id FROM scan_runs WHERE node_id = ?)
                """,
                (node_id, node_id, node_id),
            )
            conn.execute("DELETE FROM instances WHERE node_id = ?", (node_id,))
            conn.execute("DELETE FROM imported_snapshots WHERE node_id = ?", (node_id,))
            conn.execute("DELETE FROM scan_runs WHERE node_id = ?", (node_id,))
            conn.execute("DELETE FROM scan_roots WHERE node_id = ?", (node_id,))
            conn.execute("DELETE FROM nodes WHERE node_id = ?", (node_id,))
            # Prune similarity pairs whose blobs no longer have any remaining instances
            conn.execute(
                """
                DELETE FROM similarity_pairs
                WHERE blob_id_a IN (SELECT blob_id FROM _atlas_cand_blobs)
                   AND blob_id_a NOT IN (SELECT DISTINCT blob_id FROM instances)
                   OR (
                       blob_id_b IN (SELECT blob_id FROM _atlas_cand_blobs)
                       AND blob_id_b NOT IN (SELECT DISTINCT blob_id FROM instances)
                   )
                """
            )
            conn.execute(
                """
                DELETE FROM blobs
                WHERE blob_id IN (SELECT blob_id FROM _atlas_cand_blobs)
                  AND blob_id NOT IN (
                      SELECT blob_id FROM instances
                      UNION SELECT blob_id FROM history_events
                      UNION SELECT blob_id_a FROM similarity_pairs
                      UNION SELECT blob_id_b FROM similarity_pairs
                      UNION SELECT blob_id FROM action_items
                  )
                """
            )
            # Prune orphaned storage_volumes no longer referenced by any root/instance/snapshot
            conn.execute(
                """
                DELETE FROM storage_volumes
                WHERE volume_id NOT IN (
                    SELECT volume_id FROM scan_roots WHERE volume_id IS NOT NULL
                    UNION SELECT volume_id FROM instances WHERE volume_id IS NOT NULL
                    UNION SELECT volume_id FROM imported_snapshots WHERE volume_id IS NOT NULL
                )
                """
            )
            conn.execute("DROP TABLE IF EXISTS _atlas_cand_blobs")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if fk_was_on:
            conn.execute("PRAGMA foreign_keys = ON;")
    return counts


def purge_root_catalog(conn: sqlite3.Connection, root_id: str) -> int:
    """Remove a scan root and its catalog rows from ``atlas.db`` in FK-safe order."""
    inst_count = int(
        conn.execute("SELECT COUNT(*) FROM instances WHERE root_id = ?", (root_id,)).fetchone()[0]
    )
    fk_was_on = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0]) == 1
    if fk_was_on:
        conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM action_items WHERE dst_root_id = ?", (root_id,))
            conn.execute(
                "DELETE FROM action_items WHERE src_instance_id IN (SELECT instance_id FROM instances WHERE root_id = ?)",
                (root_id,),
            )
            conn.execute(
                "DELETE FROM history_events WHERE instance_id IN (SELECT instance_id FROM instances WHERE root_id = ?)",
                (root_id,),
            )
            conn.execute("DELETE FROM instances WHERE root_id = ?", (root_id,))
            conn.execute("DELETE FROM scan_roots WHERE root_id = ?", (root_id,))
            # Prune orphaned similarity pairs & storage volumes left behind by root removal
            conn.execute(
                """
                DELETE FROM similarity_pairs
                WHERE blob_id_a NOT IN (SELECT DISTINCT blob_id FROM instances)
                   OR blob_id_b NOT IN (SELECT DISTINCT blob_id FROM instances)
                """
            )
            conn.execute(
                """
                DELETE FROM storage_volumes
                WHERE volume_id NOT IN (
                    SELECT volume_id FROM scan_roots WHERE volume_id IS NOT NULL
                    UNION SELECT volume_id FROM instances WHERE volume_id IS NOT NULL
                    UNION SELECT volume_id FROM imported_snapshots WHERE volume_id IS NOT NULL
                )
                """
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if fk_was_on:
            conn.execute("PRAGMA foreign_keys = ON;")
    return inst_count


def open_readonly_or_init(db_path: Path | str | None = None) -> sqlite3.Connection:
    return init_db(db_path)
