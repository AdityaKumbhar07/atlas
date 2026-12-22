"""Multi-account Google Photos Takeout ZIP HTTP 206 Range connector (Milestone 1.5B).

Hardening:
- Anchors account identity on Drive owner ``permissionId`` and verifies Takeout
  ZIP ownership matches the target Photos node.
- Groups multi-part Takeout ZIPs (``takeout-YYYYMMDDTHHMMSSZ-001.zip..N.zip``)
  into one verified Export Set (aborts if any part in ``1..N`` is missing) and
  parses all Central Directories into a single snapshot.
- Excludes ``.json`` sidecars and ``archive_browser.html`` from emitted instances;
  matches standard and 46-char truncated ``.supplemental-metadata.json`` sidecars
  internally to extract ``captured_utc`` and ``geoData``.
- Marks Takeout ``Trash/`` items ``is_trashed = True``; tags ``-edited`` copies
  in ``meta_json``; detects partial-year exports missing previously indexed
  ``Photos from YYYY`` folders and requires confirmation.
- Supports per-root targeted sync via ``target_root_id``.
"""

from __future__ import annotations

import gzip
import json
import re
import sqlite3
import struct
import time
import uuid
import zlib
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from master_py.connectors.base import BaseConnector, validate_root_for_connector

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
DRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3/files"
TAIL_WINDOW_BYTES = 65_536
EOCD_SIG = 0x06054B50
EOCD_SIG_BYTES = b"PK\x05\x06"
EOCD_MIN_SIZE = 22
ZIP64_LOCATOR_SIG = 0x07064B50
ZIP64_LOCATOR_SIZE = 20
ZIP64_EOCD_SIG = 0x06064B50
ZIP64_EOCD_MIN_SIZE = 56
CDH_SIG = 0x02014B50
CDH_FIXED_SIZE = 46
LFH_FIXED_SIZE = 30
ZIP64_EXTRA_HEADER_ID = 0x0001
SENTINEL_U32 = 0xFFFFFFFF
SENTINEL_U16 = 0xFFFF
UTF8_FLAG_BIT = 0x0800
MAX_RETRIES = 5

TAKEOUT_PART_RE = re.compile(
    r"^(takeout-\d{8}T\d{6}Z(?:-\d+)?)-(\d{3,})(?:\s*\(\d+\))?\.zip$", re.IGNORECASE
)
PHOTOS_YEAR_RE = re.compile(r"(?:^|/)Photos from (\d{4})(?:/|$)", re.IGNORECASE)
DUP_SUFFIX_RE = re.compile(r"^(.*?)(\(\d+\))(\.[^./]+)$")
SIDECAR_DUP_RE = re.compile(r"^(.*?)(\(\d+\))\.json$", re.IGNORECASE)
TAKEOUT_TRUNCATE_LEN = 46

_TIER1_EXTS = frozenset(
    {
        ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff",
        ".heic", ".heif", ".raw", ".cr2", ".nef", ".arw", ".dng", ".svg",
        ".avif", ".mp4", ".mov", ".mkv", ".avi", ".wmv", ".flv", ".webm",
        ".m4v", ".3gp", ".mts", ".m2ts", ".pdf",
    }
)


class PartialYearExportError(ValueError):
    """Raised when a Takeout export omits previously indexed ``Photos from YYYY`` years."""

    def __init__(self, missing_years: list[int]) -> None:
        self.missing_years = missing_years
        years_str = ", ".join(str(y) for y in missing_years)
        super().__init__(
            f"Partial-year Takeout export detected: missing previously indexed "
            f"'Photos from YYYY' folder(s) for year(s): {years_str}. "
            "Pass confirm_partial_year=True (or --confirm-partial-year) to proceed."
        )


@dataclass(frozen=True)
class CentralDirectoryInfo:
    cd_offset: int
    cd_size: int
    total_entries: int
    is_zip64: bool


@dataclass(frozen=True)
class ZipEntry:
    path: str
    parent_dir: str
    filename: str
    uncompressed_size: int
    crc32: str
    mtime_iso: str
    local_header_offset: int = 0
    compression_method: int = 0
    compressed_size: int = 0
    source_file_id: str = ""


def _assert_readonly_scopes(creds: Credentials) -> None:
    granted = set(creds.scopes or ())
    if granted and granted != set(SCOPES):
        raise RuntimeError(
            f"Refusing non-readonly scopes: expected {SCOPES}, got {sorted(granted)}"
        )


def _find_eocd_offset(tail_bytes: bytes) -> int:
    search_end = len(tail_bytes)
    while True:
        pos = tail_bytes.rfind(EOCD_SIG_BYTES, 0, search_end)
        if pos == -1:
            raise ValueError("EOCD signature (0x06054b50) not found in tail window.")
        if pos + EOCD_MIN_SIZE <= len(tail_bytes):
            comment_len = struct.unpack_from("<H", tail_bytes, pos + 20)[0]
            if pos + EOCD_MIN_SIZE + comment_len == len(tail_bytes):
                return pos
        search_end = pos


def _parse_zip64_eocd(record: bytes, offset: int = 0) -> CentralDirectoryInfo:
    if offset + ZIP64_EOCD_MIN_SIZE > len(record):
        raise ValueError("Truncated Zip64 EOCD record.")
    sig, size_of_rec, _, _, _, _, _, total_entries, cd_size, cd_offset = struct.unpack_from(
        "<IQHHIIQQQQ", record, offset
    )
    if sig != ZIP64_EOCD_SIG or size_of_rec < 44:
        raise ValueError(f"Invalid Zip64 EOCD header: sig=0x{sig:08x}")
    return CentralDirectoryInfo(
        cd_offset=cd_offset, cd_size=cd_size, total_entries=total_entries, is_zip64=True
    )


def parse_eocd(
    tail_bytes: bytes,
    tail_start: int,
    fetch_zip64_eocd: Any | None = None,
) -> CentralDirectoryInfo:
    eocd_pos = _find_eocd_offset(tail_bytes)
    sig, _, _, _, total_entries, cd_size, cd_offset, _ = struct.unpack_from(
        "<IHHHHIIH", tail_bytes, eocd_pos
    )
    if sig != EOCD_SIG:
        raise ValueError(f"Invalid EOCD signature: 0x{sig:08x}")

    needs_zip64 = (
        total_entries == SENTINEL_U16
        or cd_size == SENTINEL_U32
        or cd_offset == SENTINEL_U32
    )
    loc_pos = eocd_pos - ZIP64_LOCATOR_SIZE
    if loc_pos >= 0:
        loc_sig, _, loc_offset, _ = struct.unpack_from("<IIQI", tail_bytes, loc_pos)
        if loc_sig == ZIP64_LOCATOR_SIG:
            local_pos = loc_offset - tail_start
            if local_pos >= 0 and local_pos + ZIP64_EOCD_MIN_SIZE <= len(tail_bytes):
                return _parse_zip64_eocd(tail_bytes, local_pos)
            if fetch_zip64_eocd is None:
                raise ValueError("Zip64 EOCD outside tail window and no fetcher supplied.")
            rec = fetch_zip64_eocd(loc_offset, loc_offset + ZIP64_EOCD_MIN_SIZE - 1)
            return _parse_zip64_eocd(rec, 0)

    if needs_zip64:
        raise ValueError("Zip64 sentinel values present without Zip64 EOCD Locator.")
    return CentralDirectoryInfo(
        cd_offset=cd_offset, cd_size=cd_size, total_entries=total_entries, is_zip64=False
    )


def _dos_to_iso(dos_date: int, dos_time: int) -> str:
    year = ((dos_date >> 9) & 0x7F) + 1980
    month = max(1, min(12, (dos_date >> 5) & 0x0F))
    day = max(1, min(31, dos_date & 0x1F))
    hour = min(23, (dos_time >> 11) & 0x1F)
    minute = min(59, (dos_time >> 5) & 0x3F)
    second = min(59, (dos_time & 0x1F) * 2)
    return f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}Z"


def _apply_zip64_extra(
    extra: bytes, u_size: int, c_size: int, lh_off: int, disk_start: int
) -> tuple[int, int, int]:
    pos = 0
    end = len(extra)
    while pos + 4 <= end:
        hdr_id, data_sz = struct.unpack_from("<HH", extra, pos)
        pos += 4
        if pos + data_sz > end:
            break
        if hdr_id == ZIP64_EXTRA_HEADER_ID:
            fp = pos
            fe = pos + data_sz
            if u_size == SENTINEL_U32 and fp + 8 <= fe:
                u_size = struct.unpack_from("<Q", extra, fp)[0]
                fp += 8
            if c_size == SENTINEL_U32 and fp + 8 <= fe:
                c_size = struct.unpack_from("<Q", extra, fp)[0]
                fp += 8
            if lh_off == SENTINEL_U32 and fp + 8 <= fe:
                lh_off = struct.unpack_from("<Q", extra, fp)[0]
                fp += 8
            if disk_start == SENTINEL_U16 and fp + 4 <= fe:
                fp += 4
            break
        pos += data_sz
    return u_size, c_size, lh_off


def parse_central_directory(
    cd_bytes: bytes, *, source_file_id: str = ""
) -> list[ZipEntry]:
    entries: list[ZipEntry] = []
    pos = 0
    total = len(cd_bytes)
    while pos < total:
        if pos + CDH_FIXED_SIZE > total:
            raise ValueError(f"Truncated Central Directory header at {pos}")
        (
            sig, _, _, flags, method, mod_time, mod_date, crc32,
            comp_size, uncomp_size, fname_len, extra_len, comment_len,
            disk_start, _, _, lh_offset,
        ) = struct.unpack_from("<IHHHHHHIIIHHHHHII", cd_bytes, pos)
        if sig != CDH_SIG:
            raise ValueError(f"Invalid CDH signature 0x{sig:08x} at {pos}")
        rec_end = pos + CDH_FIXED_SIZE + fname_len + extra_len + comment_len
        if rec_end > total:
            raise ValueError(f"Truncated CDH entry at {pos}")
        ns = pos + CDH_FIXED_SIZE
        ne = ns + fname_len
        ee = ne + extra_len
        enc = "utf-8" if (flags & UTF8_FLAG_BIT) else "cp437"
        raw_path = cd_bytes[ns:ne].decode(enc, errors="replace").replace("\\", "/")
        if raw_path.endswith("/"):
            pos = rec_end
            continue
        extra = cd_bytes[ne:ee]
        if (
            uncomp_size == SENTINEL_U32
            or comp_size == SENTINEL_U32
            or lh_offset == SENTINEL_U32
        ) and extra:
            uncomp_size, comp_size, lh_offset = _apply_zip64_extra(
                extra, uncomp_size, comp_size, lh_offset, disk_start
            )
        if "/" in raw_path:
            parent_dir, filename = raw_path.rsplit("/", 1)
        else:
            parent_dir, filename = "", raw_path
        entries.append(
            ZipEntry(
                path=raw_path,
                parent_dir=parent_dir.strip("/"),
                filename=filename,
                uncompressed_size=uncomp_size,
                crc32=f"{crc32:08x}",
                mtime_iso=_dos_to_iso(mod_date, mod_time),
                local_header_offset=lh_offset,
                compression_method=method,
                compressed_size=comp_size,
                source_file_id=source_file_id,
            )
        )
        pos = rec_end
    return entries


# ---------------------------------------------------------------------------
# Export Set Verification, Sidecar Matching & Takeout Metadata Helpers
# ---------------------------------------------------------------------------


def group_takeout_export_sets(
    zip_metas: list[dict[str, Any]],
    *,
    expected_part_count: int | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Group Takeout ZIP metadata dicts into verified contiguous Export Sets.

    Multi-part exports matching ``takeout-YYYYMMDDTHHMMSSZ-NNN.zip`` must contain
    every part number ``1..N`` with no gaps and no duplicates; otherwise raises
    ``ValueError``. Non-matching names form single-ZIP export sets.
    """
    grouped: dict[str, list[tuple[int | None, dict[str, Any]]]] = defaultdict(list)
    for meta in zip_metas:
        name = str(meta.get("name") or "")
        m = TAKEOUT_PART_RE.match(name)
        if m:
            export_id = m.group(1).lower()
            part_num = int(m.group(2))
            grouped[export_id].append((part_num, meta))
        else:
            fid = str(meta.get("id") or name)
            grouped[f"single:{fid}"].append((None, meta))

    verified: dict[str, list[dict[str, Any]]] = {}
    for export_id, items in grouped.items():
        if items[0][0] is None:
            verified[export_id] = [m for _, m in items]
            continue

        part_nums = [p for p, _ in items if p is not None]
        if len(part_nums) != len(set(part_nums)):
            raise ValueError(
                f"Duplicate part number detected in Takeout export set {export_id!r}: {sorted(part_nums)}"
            )
        max_part = max(part_nums)
        expected_max = max(max_part, expected_part_count or max_part)
        missing = sorted(set(range(1, expected_max + 1)) - set(part_nums))
        if missing:
            raise ValueError(
                f"Incomplete Takeout export set {export_id!r}: missing part(s) {missing} "
                f"(found {sorted(part_nums)})."
            )
        items.sort(key=lambda pair: pair[0] or 0)
        verified[export_id] = [m for _, m in items]
    return verified


def is_takeout_trashed_path(parent_dir: str) -> bool:
    return any(seg.lower() == "trash" for seg in parent_dir.split("/") if seg)


def is_takeout_edited_filename(filename: str) -> bool:
    dot = filename.rfind(".")
    stem = filename[:dot] if dot > 0 else filename
    return stem.lower().endswith("-edited")


def is_excluded_takeout_file(filename: str) -> bool:
    low = filename.lower()
    return low.endswith(".json") or low == "archive_browser.html"


def extract_photos_from_years(parent_dirs: Iterable[str]) -> set[int]:
    years: set[int] = set()
    for pd in parent_dirs:
        for m in PHOTOS_YEAR_RE.finditer(pd.replace("\\", "/")):
            years.add(int(m.group(1)))
    return years


def get_indexed_takeout_years(conn: sqlite3.Connection, node_id: str) -> set[int]:
    rows = conn.execute(
        """
        SELECT DISTINCT parent_dir FROM instances
        WHERE node_id = ? AND state = 'PRESENT'
        """,
        (node_id,),
    ).fetchall()
    return extract_photos_from_years(row[0] for row in rows if row[0])


def match_takeout_sidecar(
    media: ZipEntry,
    sidecars_by_dir: dict[str, dict[str, ZipEntry]],
) -> ZipEntry | None:
    """Match standard and 46-char truncated ``.supplemental-metadata.json`` sidecars."""
    dir_map = sidecars_by_dir.get(media.parent_dir.lower())
    if not dir_map:
        return None

    fname = media.filename
    fname_low = fname.lower()
    dup_match = DUP_SUFFIX_RE.match(fname)
    dup_num = dup_match.group(2) if dup_match else ""
    base_no_dup = f"{dup_match.group(1)}{dup_match.group(3)}" if dup_match else fname

    # Build ordered exact candidate sidecar filenames
    candidates: list[str] = [
        f"{fname}.json",
        f"{fname}.supplemental-metadata.json",
    ]
    supp_full = f"{fname}.supplemental-metadata"
    if len(supp_full) > TAKEOUT_TRUNCATE_LEN:
        candidates.append(f"{supp_full[:TAKEOUT_TRUNCATE_LEN]}.json")
    if len(fname) > TAKEOUT_TRUNCATE_LEN:
        candidates.append(f"{fname[:TAKEOUT_TRUNCATE_LEN]}.json")

    if dup_num:
        candidates.extend(
            [
                f"{base_no_dup}{dup_num}.json",
                f"{base_no_dup}.supplemental-metadata{dup_num}.json",
            ]
        )
        supp_base = f"{base_no_dup}.supplemental-metadata"
        if len(supp_base) + len(dup_num) > TAKEOUT_TRUNCATE_LEN:
            avail = max(1, TAKEOUT_TRUNCATE_LEN - len(dup_num))
            candidates.append(f"{supp_base[:avail]}{dup_num}.json")
        # Truncated base at 46 chars before dup suffix
        if len(supp_base) > TAKEOUT_TRUNCATE_LEN:
            candidates.append(f"{supp_base[:TAKEOUT_TRUNCATE_LEN]}{dup_num}.json")

    for cand in candidates:
        hit = dir_map.get(cand.lower())
        if hit is not None:
            return hit

    # Fallback: match any truncated prefix of `.supplemental-metadata` in same dir
    supp_low = f"{base_no_dup}.supplemental-metadata".lower()
    for sc_name_low, sc_entry in dir_map.items():
        if dup_num:
            dm = SIDECAR_DUP_RE.match(sc_name_low)
            if not dm or dm.group(2) != dup_num:
                continue
            sc_base = dm.group(1)
        else:
            if not sc_name_low.endswith(".json"):
                continue
            sc_base = sc_name_low[:-5]
        # Accept truncated `.supplemental-metadata` prefixes (e.g. `.suppl`, `.supplemental-meta`, or 46-char cut)
        if sc_base.startswith(f"{fname_low}.") and supp_low.startswith(sc_base):
            return sc_entry
        if len(sc_base) == TAKEOUT_TRUNCATE_LEN and supp_low.startswith(sc_base):
            return sc_entry
    return None


def parse_takeout_sidecar_json(raw_bytes: bytes) -> dict[str, Any]:
    """Extract ``captured_utc`` and ``geo_data`` from a Takeout sidecar JSON payload."""
    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    out: dict[str, Any] = {}

    for ts_key in ("photoTakenTime", "creationTime"):
        block = data.get(ts_key)
        if isinstance(block, dict) and block.get("timestamp") is not None:
            try:
                ts = int(block["timestamp"])
                dt = datetime.fromtimestamp(ts, tz=timezone.utc)
                out["captured_utc"] = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                break
            except (TypeError, ValueError, OSError):
                continue

    for geo_key in ("geoData", "geoDataExif"):
        geo = data.get(geo_key)
        if not isinstance(geo, dict):
            continue
        lat = float(geo.get("latitude") or 0.0)
        lon = float(geo.get("longitude") or 0.0)
        alt = float(geo.get("altitude") or 0.0)
        if lat != 0.0 or lon != 0.0 or alt != 0.0:
            out["geo_data"] = {"latitude": lat, "longitude": lon, "altitude": alt}
            break

    if data.get("description"):
        out["description"] = str(data["description"])
    return out


# ---------------------------------------------------------------------------
# HTTP 206 Range Helpers
# ---------------------------------------------------------------------------


def _fetch_range(
    client: httpx.Client, file_id: str, start: int, end: int
) -> bytes:
    url = f"{DRIVE_API_BASE}/{quote(file_id, safe='')}"
    headers = {"Range": f"bytes={start}-{end}"}
    for attempt in range(MAX_RETRIES):
        with client.stream("GET", url, params={"alt": "media"}, headers=headers) as resp:
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES - 1:
                time.sleep(min(2 ** (attempt + 1), 32))
                continue
            if resp.status_code != 206:
                raise RuntimeError(
                    f"Expected HTTP 206 for Range {start}-{end}, got HTTP {resp.status_code}"
                )
            content = resp.read()
        expected = end - start + 1
        if len(content) != expected:
            raise RuntimeError(
                f"Short range read: expected {expected}, got {len(content)}"
            )
        return content
    raise RuntimeError("Exceeded max retries for HTTP Range request.")


def _fetch_zip_meta(client: httpx.Client, file_id: str) -> dict[str, Any]:
    url = f"{DRIVE_API_BASE}/{quote(file_id, safe='')}"
    resp = client.get(
        url, params={"fields": "id,name,size,owners(permissionId,emailAddress)"}
    )
    resp.raise_for_status()
    data = resp.json()
    size = int(data["size"])
    if size < EOCD_MIN_SIZE:
        raise ValueError(f"ZIP {file_id!r} too small ({size} bytes)")
    data["size"] = size
    return data


def _fetch_owner_permission_id(client: httpx.Client) -> str | None:
    try:
        resp = client.get(
            DRIVE_ABOUT_URL, params={"fields": "user(permissionId,emailAddress)"}
        )
        if resp.status_code != 200:
            return None
        user = (resp.json() or {}).get("user") or {}
        perm = str(user.get("permissionId") or "").strip()
        return perm or None
    except Exception:
        return None


def _read_zip_entry_bytes(client: httpx.Client, file_id: str, entry: ZipEntry) -> bytes:
    lfh = _fetch_range(
        client,
        file_id,
        entry.local_header_offset,
        entry.local_header_offset + LFH_FIXED_SIZE - 1,
    )
    sig, _, _, _, _, _, _, _, _, fname_len, extra_len = struct.unpack_from(
        "<IHHHHHIIIHH", lfh, 0
    )
    if sig != 0x04034B50:
        raise ValueError(f"Invalid Local File Header signature for {entry.path!r}: 0x{sig:08x}")
    data_start = entry.local_header_offset + LFH_FIXED_SIZE + fname_len + extra_len
    if entry.compressed_size == 0:
        return b""
    raw = _fetch_range(client, file_id, data_start, data_start + entry.compressed_size - 1)
    if entry.compression_method == 0:
        return raw
    if entry.compression_method == 8:
        return zlib.decompress(raw, -zlib.MAX_WBITS)
    raise ValueError(f"Unsupported ZIP compression method {entry.compression_method} for {entry.path!r}")


class GPhotosTakeoutConnector(BaseConnector):
    """Emits ``SNAPSHOT_ONLY`` ``.jsonl.gz`` snapshots from Drive-hosted Takeout ZIPs."""

    def __init__(
        self,
        node: dict[str, Any],
        roots: list[dict[str, Any]],
        *,
        config: dict[str, Any] | None = None,
        client: httpx.Client | None = None,
        previous_years: set[int] | None = None,
        sidecar_reader: Callable[[ZipEntry], dict[str, Any] | None] | None = None,
    ) -> None:
        super().__init__(node, roots, config=config)
        self._injected_client = client
        self._previous_years = set(previous_years) if previous_years else set()
        self._sidecar_reader = sidecar_reader
        self.origin_id: str | None = node.get("canonical_origin_id") or None

    def _open_client(self) -> tuple[httpx.Client, bool]:
        if self._injected_client is not None:
            return self._injected_client, False
        token_path = Path(self.config.get("token_path") or "")
        if not token_path.is_file():
            raise FileNotFoundError(f"Takeout Drive token not found: {token_path}")
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        _assert_readonly_scopes(creds)
        if not creds.valid and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            _assert_readonly_scopes(creds)
        client = httpx.Client(
            headers={"Authorization": f"Bearer {creds.token}"},
            timeout=60.0,
            follow_redirects=True,
        )
        return client, True

    def check_readiness(self) -> dict[str, Any]:
        token_path = self.config.get("token_path")
        ok = self._injected_client is not None or (
            bool(token_path) and Path(token_path).is_file()
        )
        return {
            "node_id": self.node_id,
            "origin_id": self.origin_id,
            "ready": ok,
            "status": "snapshot" if ok else "offline",
            "message": "Takeout ZIP Range reader ready (snapshot-only)"
            if ok
            else "Missing Drive token for Takeout ZIPs",
            "link_speed": "HTTPS Range",
            "roots": [
                {
                    "root_id": r["root_id"],
                    "path": r["root_path"],
                    "volume_id": r.get("volume_id") or r["root_path"],
                    "reachable": ok,
                    "free_bytes": 0,
                }
                for r in self.select_enabled_roots()
            ],
        }

    def scan_to_snapshot(
        self,
        out_path: str | Path,
        *,
        target_root_id: str | None = None,
        confirm_partial_year: bool = False,
    ) -> Path:
        enabled = self.select_enabled_roots(target_root_id)
        if not enabled:
            raise ValueError(f"No enabled Takeout ZIP roots for {self.display_name!r}")
        for r in enabled:
            err = validate_root_for_connector("GPHOTOS_TAKEOUT", r["root_path"])
            if err:
                raise ValueError(f"Invalid GPHOTOS_TAKEOUT root {r['root_path']!r}: {err}")

        captured_now = datetime.now(timezone.utc).isoformat()
        snapshot_uuid = str(uuid.uuid4())
        expected_origin = (
            self.config.get("expected_owner_permission_id")
            or self.node.get("canonical_origin_id")
            or None
        )
        expected_part_count = self.config.get("expected_part_count")

        roots_checked: list[dict[str, Any]] = []
        entry_lines: list[str] = []

        client, owns = self._open_client()
        try:
            acct_perm_id = _fetch_owner_permission_id(client)
            if expected_origin and acct_perm_id and acct_perm_id != expected_origin:
                raise PermissionError(
                    f"Drive account permissionId {acct_perm_id!r} does not match "
                    f"Photos node canonical_origin_id {expected_origin!r}."
                )
            resolved_origin = acct_perm_id or expected_origin
            if resolved_origin:
                self.origin_id = resolved_origin

            # Fetch metadata for all enabled ZIP roots and verify ownership
            meta_by_root: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for root in enabled:
                file_id = root["root_path"]
                meta = _fetch_zip_meta(client, file_id)
                owners = meta.get("owners") or []
                if expected_origin and owners:
                    owner_perms = {str(o.get("permissionId") or "") for o in owners}
                    if expected_origin not in owner_perms:
                        raise PermissionError(
                            f"Takeout ZIP {meta.get('name', file_id)!r} owners {sorted(owner_perms)} "
                            f"do not match Photos node canonical_origin_id {expected_origin!r}."
                        )
                meta["_atlas_root"] = root
                meta_by_root.append((root, meta))

            # Group multi-part Takeout ZIPs into verified contiguous Export Sets
            export_sets = group_takeout_export_sets(
                [m for _, m in meta_by_root],
                expected_part_count=int(expected_part_count) if expected_part_count else None,
            )

            # Parse ALL Central Directories across each export set BEFORE matching sidecars
            all_media_records: list[tuple[dict[str, Any], str, str, ZipEntry]] = []
            sidecars_by_dir: dict[str, dict[str, ZipEntry]] = defaultdict(dict)

            for export_id, part_metas in export_sets.items():
                for meta in part_metas:
                    root = meta["_atlas_root"]
                    file_id = str(meta.get("id") or root["root_path"])
                    total_size = int(meta["size"])
                    vol_id = root.get("volume_id") or f"takeout:{export_id}"
                    tail_len = min(TAIL_WINDOW_BYTES, total_size)
                    tail_start = total_size - tail_len
                    tail = _fetch_range(client, file_id, tail_start, total_size - 1)
                    cd_info = parse_eocd(
                        tail,
                        tail_start,
                        fetch_zip64_eocd=lambda s, e, fid=file_id: _fetch_range(
                            client, fid, s, e
                        ),
                    )
                    cd_bytes = (
                        b""
                        if cd_info.cd_size == 0
                        else _fetch_range(
                            client,
                            file_id,
                            cd_info.cd_offset,
                            cd_info.cd_offset + cd_info.cd_size - 1,
                        )
                    )
                    zip_entries = parse_central_directory(cd_bytes, source_file_id=file_id)
                    roots_checked.append(
                        {
                            "root_id": root["root_id"],
                            "path": file_id,
                            "volume_id": vol_id,
                            "volume_fingerprint": f"takeout:{resolved_origin or self.node_id}:{export_id}",
                            "mount_point": export_id,
                            "scope_rel_dir": "",
                            "reachable": True,
                            "free_bytes": 0,
                        }
                    )
                    for ze in zip_entries:
                        if ze.filename.lower().endswith(".json"):
                            sidecars_by_dir[ze.parent_dir.lower()][ze.filename.lower()] = ze
                        elif ze.filename.lower() == "archive_browser.html":
                            continue
                        else:
                            all_media_records.append((root, file_id, export_id, ze))

            # Partial-year Takeout guard
            if self._previous_years:
                current_years = extract_photos_from_years(
                    ze.parent_dir for _, _, _, ze in all_media_records
                )
                missing_years = sorted(self._previous_years - current_years)
                if missing_years and not confirm_partial_year:
                    raise PartialYearExportError(missing_years)

            # Match sidecars (standard + 46-char truncated) and emit entries
            for root, file_id, export_id, ze in all_media_records:
                dot = ze.filename.rfind(".")
                ext = ze.filename[dot:].lower() if dot > 0 else ""
                tier = 1 if ext in _TIER1_EXTS else 3
                kind = "EMPTY" if ze.uncompressed_size == 0 else "BINARY"
                is_trashed = is_takeout_trashed_path(ze.parent_dir)
                is_edited = is_takeout_edited_filename(ze.filename)

                meta_json: dict[str, Any] = {
                    "source_zip_id": file_id,
                    "export_set_id": export_id,
                }
                if is_edited:
                    meta_json["is_edited"] = True

                captured_utc = captured_now
                sidecar = match_takeout_sidecar(ze, sidecars_by_dir)
                if sidecar is not None:
                    meta_json["sidecar_path"] = sidecar.path
                    parsed_sc: dict[str, Any] | None = None
                    if self._sidecar_reader is not None:
                        parsed_sc = self._sidecar_reader(sidecar)
                    elif sidecar.uncompressed_size > 0 and sidecar.local_header_offset >= 0:
                        try:
                            raw_sc = _read_zip_entry_bytes(
                                client, sidecar.source_file_id or file_id, sidecar
                            )
                            parsed_sc = parse_takeout_sidecar_json(raw_sc)
                        except Exception:
                            parsed_sc = None
                    if parsed_sc:
                        if parsed_sc.get("captured_utc"):
                            captured_utc = str(parsed_sc["captured_utc"])
                        if parsed_sc.get("geo_data"):
                            meta_json["geo_data"] = parsed_sc["geo_data"]
                        if parsed_sc.get("description"):
                            meta_json["description"] = parsed_sc["description"]

                entry_lines.append(
                    json.dumps(
                        {
                            "type": "entry",
                            "root_id": root["root_id"],
                            "remote_id": f"{file_id}:{ze.path}",
                            "parent_dir": ze.parent_dir,
                            "filename": ze.filename,
                            "ext": ext,
                            "kind": kind,
                            "tier": tier,
                            "byte_size": ze.uncompressed_size,
                            "sha256": None,
                            "md5": None,
                            "crc32": ze.crc32,
                            "mtime_utc": ze.mtime_iso,
                            "captured_utc": captured_utc,
                            "is_trashed": is_trashed,
                            "meta_json": meta_json,
                        }
                    )
                )
        finally:
            if owns:
                client.close()

        header: dict[str, Any] = {
            "type": "header",
            "schema_version": 1,
            "node_id": self.node_id,
            "snapshot_uuid": snapshot_uuid,
            "snapshot_utc": captured_now,
            "roots_checked": roots_checked,
        }
        if resolved_origin:
            header["origin_id"] = resolved_origin
        if confirm_partial_year:
            header["partial_year_confirmed"] = True

        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(
            gzip.compress(("\n".join([json.dumps(header)] + entry_lines) + "\n").encode("utf-8"))
        )
        return dest
