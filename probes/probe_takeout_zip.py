"""Milestone 0.2 — Standalone Google Photos Takeout ZIP Range probe.

Read-only lock: strictly uses https://www.googleapis.com/auth/drive.readonly,
uses streaming HTTP 206 Partial Content Range requests to read only the EOCD
and Central Directory into RAM, and never downloads full ZIP archives.
"""

from __future__ import annotations

import argparse
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3/files"
TAIL_WINDOW_BYTES = 65_536
SAMPLE_COUNT = 10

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


@dataclass(frozen=True)
class CentralDirectoryInfo:
    cd_offset: int
    cd_size: int
    total_entries: int
    is_zip64: bool


@dataclass(frozen=True)
class ZipEntry:
    filename: str
    uncompressed_size: int
    crc32: str
    dos_timestamp: str


@dataclass(frozen=True)
class ProbeResult:
    file_id: str
    file_name: str
    zip_total_size: int
    cd_info: CentralDirectoryInfo
    entries: list[ZipEntry]
    metadata_bytes: int
    tail_bytes_downloaded: int
    zip64_eocd_bytes_downloaded: int
    cd_bytes_downloaded: int

    @property
    def total_bytes_downloaded(self) -> int:
        return (
            self.metadata_bytes
            + self.tail_bytes_downloaded
            + self.zip64_eocd_bytes_downloaded
            + self.cd_bytes_downloaded
        )


def _assert_readonly_scopes(creds: Credentials) -> None:
    """Fail closed if credentials include non-readonly scopes."""
    granted = set(creds.scopes or ())
    if granted and granted != set(SCOPES):
        raise RuntimeError(
            f"Refusing non-readonly scopes: expected {SCOPES}, got {sorted(granted)}"
        )


def load_token_credentials(token_path: Path) -> Credentials:
    """Load read-only OAuth credentials from a saved token JSON file."""
    if not token_path.is_file():
        raise FileNotFoundError(f"Token file not found: {token_path}")

    creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    _assert_readonly_scopes(creds)

    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            _assert_readonly_scopes(creds)
        else:
            raise RuntimeError(
                f"Token at {token_path} is invalid and cannot be refreshed."
            )

    if not creds.token:
        raise RuntimeError(f"Token at {token_path} did not yield an access token.")

    return creds


def fetch_zip_metadata(client: httpx.Client, file_id: str) -> tuple[str, int, int]:
    """Fetch Drive file name and total byte size via metadata API."""
    safe_id = quote(file_id, safe="")
    url = f"{DRIVE_API_BASE}/{safe_id}"
    resp = client.get(url, params={"fields": "id,name,size,mimeType"})
    resp.raise_for_status()
    raw_len = len(resp.content)
    data: dict[str, Any] = resp.json()

    size_str = data.get("size")
    if size_str is None:
        raise ValueError(f"Drive file {file_id!r} has no binary 'size' metadata.")

    total_size = int(size_str)
    if total_size < EOCD_MIN_SIZE:
        raise ValueError(
            f"Drive file {file_id!r} is too small to be a ZIP ({total_size} bytes)."
        )

    return str(data.get("name") or file_id), total_size, raw_len


def fetch_range(
    client: httpx.Client,
    file_id: str,
    start: int,
    end: int,
) -> bytes:
    """Fetch an inclusive byte range using streaming GET and enforce HTTP 206."""
    if start < 0 or end < start:
        raise ValueError(f"Invalid byte range: [{start}, {end}]")

    safe_id = quote(file_id, safe="")
    url = f"{DRIVE_API_BASE}/{safe_id}"
    headers = {"Range": f"bytes={start}-{end}"}

    with client.stream("GET", url, params={"alt": "media"}, headers=headers) as resp:
        if resp.status_code != 206:
            raise RuntimeError(
                f"Expected HTTP 206 Partial Content for Range bytes={start}-{end}, "
                f"got HTTP {resp.status_code}; aborting without downloading full file."
            )
        content = resp.read()

    expected_len = end - start + 1
    if len(content) != expected_len:
        raise RuntimeError(
            f"Short read for Range bytes={start}-{end}: "
            f"expected {expected_len} bytes, got {len(content)} bytes."
        )
    return content


def _find_eocd_offset(tail_bytes: bytes) -> int:
    """Locate the End of Central Directory record at the end of tail_bytes."""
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


def _parse_zip64_eocd_record(record: bytes, offset: int = 0) -> CentralDirectoryInfo:
    """Parse a 56-byte Zip64 EOCD record (0x06064b50)."""
    if offset + ZIP64_EOCD_MIN_SIZE > len(record):
        raise ValueError("Truncated Zip64 EOCD record.")

    (
        sig,
        size_of_record,
        _ver_made,
        _ver_needed,
        _disk_num,
        _cd_disk,
        _entries_on_disk,
        total_entries,
        cd_size,
        cd_offset,
    ) = struct.unpack_from("<IQHHIIQQQQ", record, offset)

    if sig != ZIP64_EOCD_SIG:
        raise ValueError(f"Invalid Zip64 EOCD signature: 0x{sig:08x}")
    if size_of_record < 44:
        raise ValueError(f"Invalid Zip64 EOCD record size: {size_of_record}")

    return CentralDirectoryInfo(
        cd_offset=cd_offset,
        cd_size=cd_size,
        total_entries=total_entries,
        is_zip64=True,
    )


def parse_eocd(
    tail_bytes: bytes,
    tail_start: int,
    fetch_zip64_eocd: Any | None = None,
) -> tuple[CentralDirectoryInfo, int]:
    """Parse EOCD and optional Zip64 EOCD Locator + Zip64 EOCD record.

    Returns (CentralDirectoryInfo, extra_zip64_bytes_downloaded).
    """
    eocd_pos = _find_eocd_offset(tail_bytes)
    (
        sig,
        _disk_num,
        _cd_disk,
        _entries_on_disk,
        total_entries,
        cd_size,
        cd_offset,
        _comment_len,
    ) = struct.unpack_from("<IHHHHIIH", tail_bytes, eocd_pos)

    if sig != EOCD_SIG:
        raise ValueError(f"Invalid EOCD signature: 0x{sig:08x}")

    needs_zip64 = (
        total_entries == SENTINEL_U16
        or cd_size == SENTINEL_U32
        or cd_offset == SENTINEL_U32
    )

    locator_pos = eocd_pos - ZIP64_LOCATOR_SIZE
    has_locator = False
    zip64_eocd_offset = 0
    if locator_pos >= 0:
        loc_sig, _loc_disk, loc_offset, _total_disks = struct.unpack_from(
            "<IIQI", tail_bytes, locator_pos
        )
        if loc_sig == ZIP64_LOCATOR_SIG:
            has_locator = True
            zip64_eocd_offset = loc_offset

    if has_locator:
        local_pos = zip64_eocd_offset - tail_start
        if local_pos >= 0 and local_pos + ZIP64_EOCD_MIN_SIZE <= len(tail_bytes):
            return _parse_zip64_eocd_record(tail_bytes, local_pos), 0
        if fetch_zip64_eocd is None:
            raise ValueError(
                f"Zip64 EOCD at offset {zip64_eocd_offset} is outside tail window "
                f"starting at {tail_start} and no fetcher was provided."
            )
        record_bytes = fetch_zip64_eocd(
            zip64_eocd_offset,
            zip64_eocd_offset + ZIP64_EOCD_MIN_SIZE - 1,
        )
        return _parse_zip64_eocd_record(record_bytes, 0), len(record_bytes)

    if needs_zip64:
        raise ValueError(
            "EOCD contains Zip64 sentinel values, but no Zip64 EOCD Locator "
            "(0x07064b50) was found."
        )

    return (
        CentralDirectoryInfo(
            cd_offset=cd_offset,
            cd_size=cd_size,
            total_entries=total_entries,
            is_zip64=False,
        ),
        0,
    )


def format_dos_timestamp(dos_date: int, dos_time: int) -> str:
    """Decode MS-DOS date/time bitfields into YYYY-MM-DD HH:MM:SS."""
    year = ((dos_date >> 9) & 0x7F) + 1980
    month = (dos_date >> 5) & 0x0F
    day = dos_date & 0x1F
    hour = (dos_time >> 11) & 0x1F
    minute = (dos_time >> 5) & 0x3F
    second = (dos_time & 0x1F) * 2
    return f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{second:02d}"


def _apply_zip64_extra(
    extra: bytes,
    uncompressed_size: int,
    compressed_size: int,
    local_header_offset: int,
    disk_start: int,
) -> int:
    """Resolve 64-bit uncompressed_size from Zip64 extra field (0x0001) if needed."""
    pos = 0
    end = len(extra)
    while pos + 4 <= end:
        header_id, data_size = struct.unpack_from("<HH", extra, pos)
        pos += 4
        if pos + data_size > end:
            break
        if header_id == ZIP64_EXTRA_HEADER_ID:
            field_pos = pos
            field_end = pos + data_size
            if uncompressed_size == SENTINEL_U32 and field_pos + 8 <= field_end:
                uncompressed_size = struct.unpack_from("<Q", extra, field_pos)[0]
                field_pos += 8
            if compressed_size == SENTINEL_U32 and field_pos + 8 <= field_end:
                field_pos += 8
            if local_header_offset == SENTINEL_U32 and field_pos + 8 <= field_end:
                field_pos += 8
            if disk_start == SENTINEL_U16 and field_pos + 4 <= field_end:
                field_pos += 4
            break
        pos += data_size
    return uncompressed_size


def parse_central_directory(cd_bytes: bytes) -> list[ZipEntry]:
    """Parse all Central Directory File Headers (0x02014b50) from bytes in RAM."""
    entries: list[ZipEntry] = []
    pos = 0
    total_len = len(cd_bytes)

    while pos < total_len:
        if pos + CDH_FIXED_SIZE > total_len:
            raise ValueError(f"Truncated Central Directory header at offset {pos}.")

        (
            sig,
            _ver_made,
            _ver_needed,
            flags,
            _method,
            mod_time,
            mod_date,
            crc32,
            compressed_size,
            uncompressed_size,
            filename_len,
            extra_len,
            comment_len,
            disk_start,
            _internal_attrs,
            _external_attrs,
            local_header_offset,
        ) = struct.unpack_from("<IHHHHHHIIIHHHHHII", cd_bytes, pos)

        if sig != CDH_SIG:
            raise ValueError(
                f"Invalid Central Directory signature 0x{sig:08x} at offset {pos}."
            )

        record_end = pos + CDH_FIXED_SIZE + filename_len + extra_len + comment_len
        if record_end > total_len:
            raise ValueError(f"Truncated Central Directory entry at offset {pos}.")

        name_start = pos + CDH_FIXED_SIZE
        name_end = name_start + filename_len
        extra_end = name_end + extra_len

        raw_name = cd_bytes[name_start:name_end]
        encoding = "utf-8" if (flags & UTF8_FLAG_BIT) else "cp437"
        filename = raw_name.decode(encoding, errors="replace")

        extra = cd_bytes[name_end:extra_end]
        if uncompressed_size == SENTINEL_U32 and extra:
            uncompressed_size = _apply_zip64_extra(
                extra=extra,
                uncompressed_size=uncompressed_size,
                compressed_size=compressed_size,
                local_header_offset=local_header_offset,
                disk_start=disk_start,
            )

        entries.append(
            ZipEntry(
                filename=filename,
                uncompressed_size=uncompressed_size,
                crc32=f"{crc32:08x}",
                dos_timestamp=format_dos_timestamp(mod_date, mod_time),
            )
        )
        pos = record_end

    return entries


def probe_takeout_zip(client: httpx.Client, file_id: str) -> ProbeResult:
    """Inspect a remote Drive ZIP archive via HTTP 206 Range requests only."""
    file_name, zip_total_size, metadata_bytes = fetch_zip_metadata(client, file_id)

    tail_size = min(TAIL_WINDOW_BYTES, zip_total_size)
    tail_start = zip_total_size - tail_size
    tail_end = zip_total_size - 1
    tail_bytes = fetch_range(client, file_id, tail_start, tail_end)

    cd_info, zip64_eocd_bytes = parse_eocd(
        tail_bytes=tail_bytes,
        tail_start=tail_start,
        fetch_zip64_eocd=lambda s, e: fetch_range(client, file_id, s, e),
    )

    if cd_info.cd_size == 0:
        cd_bytes = b""
        entries: list[ZipEntry] = []
    else:
        if cd_info.cd_offset < 0 or cd_info.cd_offset + cd_info.cd_size > zip_total_size:
            raise ValueError(
                f"Central Directory range [{cd_info.cd_offset}, "
                f"{cd_info.cd_offset + cd_info.cd_size - 1}] exceeds ZIP size "
                f"{zip_total_size}."
            )
        cd_bytes = fetch_range(
            client,
            file_id,
            cd_info.cd_offset,
            cd_info.cd_offset + cd_info.cd_size - 1,
        )
        entries = parse_central_directory(cd_bytes)

    return ProbeResult(
        file_id=file_id,
        file_name=file_name,
        zip_total_size=zip_total_size,
        cd_info=cd_info,
        entries=entries,
        metadata_bytes=metadata_bytes,
        tail_bytes_downloaded=len(tail_bytes),
        zip64_eocd_bytes_downloaded=zip64_eocd_bytes,
        cd_bytes_downloaded=len(cd_bytes),
    )


def format_report(result: ProbeResult, sample_count: int = SAMPLE_COUNT) -> str:
    """Format the Milestone 0.2 probe summary output."""
    pct = (
        (result.total_bytes_downloaded / result.zip_total_size) * 100.0
        if result.zip_total_size > 0
        else 0.0
    )
    lines = [
        f"File: {result.file_name} ({result.file_id})",
        f"Format: {'Zip64' if result.cd_info.is_zip64 else 'Standard ZIP'}",
        f"Total entries: {len(result.entries)} (EOCD declared: {result.cd_info.total_entries})",
        f"Central Directory: offset={result.cd_info.cd_offset}, size={result.cd_info.cd_size}",
        (
            f"total_bytes_downloaded: {result.total_bytes_downloaded} "
            f"vs zip_total_size: {result.zip_total_size} ({pct:.4f}%)"
        ),
        (
            f"  Breakdown: metadata={result.metadata_bytes}, "
            f"tail={result.tail_bytes_downloaded}, "
            f"zip64_eocd={result.zip64_eocd_bytes_downloaded}, "
            f"central_dir={result.cd_bytes_downloaded}"
        ),
        f"First {sample_count} entries:",
    ]

    samples = result.entries[:sample_count]
    if not samples:
        lines.append("  (none)")
    else:
        for idx, entry in enumerate(samples, start=1):
            lines.append(
                f"  {idx}. {entry.filename} | size={entry.uncompressed_size} "
                f"| crc32={entry.crc32} | mtime={entry.dos_timestamp}"
            )

    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only Google Photos Takeout ZIP Range probe (Milestone 0.2)."
    )
    parser.add_argument(
        "--token",
        required=True,
        type=Path,
        help="Path to the OAuth authorized user token JSON file.",
    )
    parser.add_argument(
        "--file-id",
        required=True,
        help="Google Drive file ID of the .zip archive.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        creds = load_token_credentials(args.token)
        with httpx.Client(
            headers={"Authorization": f"Bearer {creds.token}"},
            timeout=60.0,
            follow_redirects=True,
        ) as client:
            result = probe_takeout_zip(client, args.file_id)
        print(format_report(result))
        return 0
    except Exception as exc:  # pragma: no cover - CLI error boundary
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
