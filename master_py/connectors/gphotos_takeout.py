"""Multi-account Google Photos Takeout ZIP HTTP 206 Range connector.

Parses standard ZIP and Zip64 EOCD + Central Directory entirely in RAM using
HTTP 206 Partial Content Range requests and emits SNAPSHOT_ONLY `.jsonl.gz`.
"""

from __future__ import annotations

import gzip
import json
import struct
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from master_py.connectors.base import BaseConnector

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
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
ZIP64_EXTRA_HEADER_ID = 0x0001
SENTINEL_U32 = 0xFFFFFFFF
SENTINEL_U16 = 0xFFFF
UTF8_FLAG_BIT = 0x0800
MAX_RETRIES = 5

_TIER1_EXTS = frozenset(
    {
        ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff",
        ".heic", ".heif", ".raw", ".cr2", ".nef", ".arw", ".dng", ".svg",
        ".avif", ".mp4", ".mov", ".mkv", ".avi", ".wmv", ".flv", ".webm",
        ".m4v", ".3gp", ".mts", ".m2ts", ".pdf",
    }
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
) -> int:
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
                fp += 8
            if lh_off == SENTINEL_U32 and fp + 8 <= fe:
                fp += 8
            if disk_start == SENTINEL_U16 and fp + 4 <= fe:
                fp += 4
            break
        pos += data_sz
    return u_size


def parse_central_directory(cd_bytes: bytes) -> list[ZipEntry]:
    entries: list[ZipEntry] = []
    pos = 0
    total = len(cd_bytes)
    while pos < total:
        if pos + CDH_FIXED_SIZE > total:
            raise ValueError(f"Truncated Central Directory header at {pos}")
        (
            sig, _, _, flags, _, mod_time, mod_date, crc32,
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
        if uncomp_size == SENTINEL_U32 and extra:
            uncomp_size = _apply_zip64_extra(extra, uncomp_size, comp_size, lh_offset, disk_start)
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
            )
        )
        pos = rec_end
    return entries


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


def _fetch_zip_size(client: httpx.Client, file_id: str) -> int:
    url = f"{DRIVE_API_BASE}/{quote(file_id, safe='')}"
    resp = client.get(url, params={"fields": "id,name,size"})
    resp.raise_for_status()
    data = resp.json()
    size = int(data["size"])
    if size < EOCD_MIN_SIZE:
        raise ValueError(f"ZIP {file_id!r} too small ({size} bytes)")
    return size


class GPhotosTakeoutConnector(BaseConnector):
    """Emits ``SNAPSHOT_ONLY`` ``.jsonl.gz`` snapshots from Drive-hosted Takeout ZIPs."""

    def __init__(
        self,
        node: dict[str, Any],
        roots: list[dict[str, Any]],
        *,
        config: dict[str, Any] | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(node, roots, config=config)
        self._injected_client = client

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
                for r in self.roots
                if r.get("is_enabled", 1)
            ],
        }

    def scan_to_snapshot(self, out_path: str | Path) -> Path:
        enabled = [r for r in self.roots if r.get("is_enabled", 1)]
        if not enabled:
            raise ValueError(f"No enabled Takeout ZIP roots for {self.display_name!r}")

        captured_utc = datetime.now(timezone.utc).isoformat()
        roots_checked: list[dict[str, Any]] = []
        entry_lines: list[str] = []

        client, owns = self._open_client()
        try:
            for root in enabled:
                file_id = root["root_path"]
                vol_id = root.get("volume_id") or f"takeout:{file_id}"
                total_size = _fetch_zip_size(client, file_id)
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
                zip_entries = parse_central_directory(cd_bytes)
                roots_checked.append(
                    {
                        "root_id": root["root_id"],
                        "path": file_id,
                        "volume_id": vol_id,
                        "reachable": True,
                        "free_bytes": 0,
                    }
                )
                for ze in zip_entries:
                    dot = ze.filename.rfind(".")
                    ext = ze.filename[dot:].lower() if dot > 0 else ""
                    if ext == ".json":
                        continue  # skip Takeout sidecar metadata JSONs as separate blobs
                    tier = 1 if ext in _TIER1_EXTS else 3
                    kind = "EMPTY" if ze.uncompressed_size == 0 else "BINARY"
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
                                "is_trashed": False,
                                "meta_json": {"source_zip_id": file_id},
                            }
                        )
                    )
        finally:
            if owns:
                client.close()

        header = {
            "type": "header",
            "schema_version": 1,
            "node_id": self.node_id,
            "roots_checked": roots_checked,
        }
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(
            gzip.compress(("\n".join([json.dumps(header)] + entry_lines) + "\n").encode("utf-8"))
        )
        return dest
