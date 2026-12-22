"""Contract tests for Milestone 0.2 — probes/probe_takeout_zip.py."""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import struct
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PROBE_PATH = Path(__file__).resolve().parent / "probe_takeout_zip.py"


def _load_probe_module():
    spec = importlib.util.spec_from_file_location("probe_takeout_zip", PROBE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = _load_probe_module()


def _make_standard_zip(num_files: int = 12) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for i in range(num_files):
            info = zipfile.ZipInfo(f"Takeout/Google Photos/item_{i:02d}.jpg")
            info.date_time = (2025, 6, 15, 10, 20, 30)
            zf.writestr(info, f"payload-{i}".encode("utf-8"))
    return buf.getvalue()


def _make_zip64_blob_with_huge_entry(
    *,
    fake_uncompressed_size: int = 5_000_000_000,
    fake_cd_offset: int = 6_000_000_000,
    zip64_eocd_offset: int | None = None,
    crc: int = 0x0A0B0C0D,
    dos_date: int = ((2026 - 1980) << 9) | (3 << 5) | 14,
    dos_time: int = (9 << 11) | (30 << 5) | 12,
    filename: bytes = b"Takeout/Google Photos/big_video.mp4",
) -> tuple[bytes, bytes, int]:
    """Build synthetic Central Directory + Zip64 EOCD/Locator/EOCD."""
    extra = struct.pack("<HHQ", 0x0001, 8, fake_uncompressed_size)
    cdh = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        probe.CDH_SIG,
        45,
        45,
        probe.UTF8_FLAG_BIT,
        0,
        dos_time,
        dos_date,
        crc,
        1234,
        probe.SENTINEL_U32,
        len(filename),
        len(extra),
        0,
        0,
        0,
        0,
        0,
    ) + filename + extra

    z64_eocd = struct.pack(
        "<IQHHIIQQQQ",
        probe.ZIP64_EOCD_SIG,
        44,
        45,
        45,
        0,
        0,
        1,
        1,
        len(cdh),
        fake_cd_offset,
    )

    if zip64_eocd_offset is None:
        zip64_eocd_offset = fake_cd_offset + len(cdh)

    locator = struct.pack(
        "<IIQI",
        probe.ZIP64_LOCATOR_SIG,
        0,
        zip64_eocd_offset,
        1,
    )
    eocd = struct.pack(
        "<IHHHHIIH",
        probe.EOCD_SIG,
        0,
        0,
        probe.SENTINEL_U16,
        probe.SENTINEL_U16,
        probe.SENTINEL_U32,
        probe.SENTINEL_U32,
        0,
    )
    return cdh, z64_eocd, zip64_eocd_offset, locator + eocd


def test_readonly_scope_and_no_forbidden_calls() -> None:
    assert probe.SCOPES == ["https://www.googleapis.com/auth/drive.readonly"]

    source = PROBE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {"remove", "rmtree", "send2trash", "unlink"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in forbidden:
            pytest.fail(f"Forbidden attribute found: {node.attr}")
        if isinstance(node, ast.Name) and node.id in forbidden:
            pytest.fail(f"Forbidden symbol found: {node.id}")


def test_assert_readonly_scopes_rejects_write_scope() -> None:
    creds = MagicMock()
    creds.scopes = ["https://www.googleapis.com/auth/drive"]
    with pytest.raises(RuntimeError, match="non-readonly"):
        probe._assert_readonly_scopes(creds)

    creds.scopes = ["https://www.googleapis.com/auth/drive.readonly"]
    probe._assert_readonly_scopes(creds)


def test_probe_standard_zip_end_to_end_with_mock_transport() -> None:
    import httpx

    zip_bytes = _make_standard_zip(12)
    requests_seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        if request.url.params.get("alt") == "media":
            range_hdr = request.headers["Range"]
            assert range_hdr.startswith("bytes=")
            start_s, end_s = range_hdr[6:].split("-")
            start, end = int(start_s), int(end_s)
            chunk = zip_bytes[start : end + 1]
            return httpx.Response(
                206,
                content=chunk,
                headers={"Content-Range": f"bytes {start}-{end}/{len(zip_bytes)}"},
            )
        payload = json.dumps(
            {
                "id": "ZIP_ID",
                "name": "takeout-001.zip",
                "size": str(len(zip_bytes)),
                "mimeType": "application/zip",
            }
        ).encode("utf-8")
        return httpx.Response(200, content=payload, headers={"Content-Type": "application/json"})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        result = probe.probe_takeout_zip(client, "ZIP_ID")

    assert len(requests_seen) == 3  # metadata + tail + CD
    assert result.cd_info.is_zip64 is False
    assert len(result.entries) == 12
    assert result.entries[0].filename == "Takeout/Google Photos/item_00.jpg"
    assert result.entries[0].uncompressed_size == len(b"payload-0")
    assert len(result.entries[0].crc32) == 8
    assert result.entries[0].dos_timestamp == "2025-06-15 10:20:30"

    report = probe.format_report(result)
    assert "Total entries: 12" in report
    assert "total_bytes_downloaded:" in report
    assert f"vs zip_total_size: {len(zip_bytes)}" in report
    assert "item_09.jpg" in report
    assert "item_10.jpg" not in report


def test_zip64_in_tail_and_extra_field_size() -> None:
    cdh, z64_eocd, _z64_off, tail_suffix = _make_zip64_blob_with_huge_entry()
    tail_bytes = z64_eocd + tail_suffix
    tail_start = 6_000_000_000 + len(cdh)

    cd_info, extra_bytes = probe.parse_eocd(tail_bytes, tail_start=tail_start)
    assert cd_info.is_zip64 is True
    assert cd_info.cd_offset == 6_000_000_000
    assert cd_info.cd_size == len(cdh)
    assert cd_info.total_entries == 1
    assert extra_bytes == 0

    entries = probe.parse_central_directory(cdh)
    assert len(entries) == 1
    assert entries[0].filename == "Takeout/Google Photos/big_video.mp4"
    assert entries[0].uncompressed_size == 5_000_000_000
    assert entries[0].crc32 == "0a0b0c0d"
    assert entries[0].dos_timestamp == "2026-03-14 09:30:24"


def test_zip64_eocd_outside_tail_triggers_targeted_fetch() -> None:
    cdh, z64_eocd, z64_off, tail_suffix = _make_zip64_blob_with_huge_entry(
        fake_cd_offset=6_000_000_000,
        zip64_eocd_offset=5_999_000_000,
    )
    fetched: list[tuple[int, int]] = []

    def fake_fetch(start: int, end: int) -> bytes:
        fetched.append((start, end))
        return z64_eocd

    cd_info, extra_bytes = probe.parse_eocd(
        tail_bytes=tail_suffix,
        tail_start=6_000_000_000 + len(cdh),
        fetch_zip64_eocd=fake_fetch,
    )
    assert fetched == [(z64_off, z64_off + 55)]
    assert extra_bytes == len(z64_eocd)
    assert cd_info.is_zip64 is True
    assert cd_info.cd_offset == 6_000_000_000


def test_fetch_range_aborts_on_http_200_instead_of_206() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"WHOLE FILE SHOULD NOT BE ACCEPTED")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RuntimeError, match="Expected HTTP 206"):
            probe.fetch_range(client, "ZIP_ID", 0, 10)
