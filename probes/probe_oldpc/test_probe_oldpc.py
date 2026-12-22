"""Contract tests for Milestone 0.3 — probes/probe_oldpc/probe_oldpc.exe."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import subprocess
import zlib
from pathlib import Path

import pytest

PROBE_DIR = Path(__file__).resolve().parent
EXE_PATH = PROBE_DIR / "probe_oldpc.exe"
SRC_PATH = PROBE_DIR / "main.cpp"

UUID_V4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def test_source_read_only_and_single_threaded_lock() -> None:
    src = SRC_PATH.read_text(encoding="utf-8")
    for forbidden in (
        "DeleteFileW",
        "DeleteFileA",
        "RemoveDirectoryW",
        "MoveFileW",
        "std::thread",
        "_beginthread",
        "CreateThread",
        "<chrono>",
        "std::chrono",
    ):
        assert forbidden not in src, f"Forbidden symbol in main.cpp: {forbidden}"

    for required in (
        "FindFirstFileExW",
        "CreateFileW",
        "GetDiskFreeSpaceExW",
        "GetVolumeInformationW",
        "GetAdaptersAddresses",
        "crc32(",
        "\\\\?\\",
    ):
        assert required in src, f"Missing required Win32/API usage in main.cpp: {required}"


@pytest.mark.skipif(not EXE_PATH.is_file(), reason="probe_oldpc.exe not built yet")
def test_cli_help() -> None:
    proc = subprocess.run([str(EXE_PATH), "--help"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0
    assert "--root" in proc.stdout
    assert "--out" in proc.stdout


@pytest.mark.skipif(not EXE_PATH.is_file(), reason="probe_oldpc.exe not built yet")
def test_scan_snapshot_wire_format_and_hashes(tmp_path: Path) -> None:
    root = tmp_path / "scan_root"
    root.mkdir()

    expected_files: dict[tuple[str, str], tuple[bytes, str, int]] = {}

    # Empty file
    empty_p = root / "empty.txt"
    empty_p.write_bytes(b"")
    expected_files[("", "empty.txt")] = (b"", "EMPTY", 3)

    # Small PDF (Tier 1)
    pdf_data = b"%PDF-1.4\nhello atlas\n"
    (root / "hello.pdf").write_bytes(pdf_data)
    expected_files[("", "hello.pdf")] = (pdf_data, "BINARY", 1)

    # Nested Office file (Tier 2) with spaces in directory name
    sub = root / "Sub Dir"
    sub.mkdir()
    docx_data = b"PK\x03\x04fake-docx-content"
    (sub / "report.docx").write_bytes(docx_data)
    expected_files[("Sub Dir", "report.docx")] = (docx_data, "BINARY", 2)

    # Multi-block file (> 128 KB, spans multiple 64 KB buffer reads)
    big_data = (bytes(range(256)) * 550) + b"TAIL-CHECK-12345"
    (sub / "big_video.mp4").write_bytes(big_data)
    expected_files[("Sub Dir", "big_video.mp4")] = (big_data, "BINARY", 1)

    # Unicode filename (tests Win32 Wide APIs + UTF-8 JSON output)
    uni_name = "café_日本語.jpg"
    uni_data = b"\xff\xd8\xff\xe0unicode-jpg-payload"
    (root / uni_name).write_bytes(uni_data)
    expected_files[("", uni_name)] = (uni_data, "BINARY", 1)

    # Junk directories and files (must be skipped)
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "index.js").write_text("module.exports = {};\n", encoding="utf-8")
    (root / "scratch.tmp").write_bytes(b"temp")
    (root / "Thumbs.db").write_bytes(b"thumbs")

    out_gz = tmp_path / "snapshot.jsonl.gz"

    proc = subprocess.run(
        [str(EXE_PATH), "--root", str(root), "--out", str(out_gz)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}"

    # Verify Readiness Report output
    assert "Volume serial:" in proc.stdout
    assert "Free space:" in proc.stdout
    assert "GiB" in proc.stdout
    assert "Network adapters:" in proc.stdout
    assert "Reachable:     true" in proc.stdout

    assert out_gz.is_file()
    raw_lines = gzip.decompress(out_gz.read_bytes()).decode("utf-8").splitlines()
    assert len(raw_lines) == 1 + len(expected_files)

    # Validate header line (docs/02_HLD.md)
    header = json.loads(raw_lines[0])
    assert header["type"] == "header"
    assert header["schema_version"] == 1
    assert UUID_V4_RE.match(header["node_id"])
    assert len(header["roots_checked"]) == 1
    rc = header["roots_checked"][0]
    assert set(rc.keys()) == {"root_id", "path", "volume_id", "reachable", "free_bytes"}
    assert UUID_V4_RE.match(rc["root_id"])
    assert rc["reachable"] is True
    assert rc["free_bytes"] > 0

    # Validate every entry line against Python hashlib / zlib
    seen: dict[tuple[str, str], dict] = {}
    required_entry_keys = {
        "type",
        "root_id",
        "remote_id",
        "parent_dir",
        "filename",
        "ext",
        "kind",
        "tier",
        "byte_size",
        "sha256",
        "md5",
        "crc32",
        "mtime_utc",
        "captured_utc",
        "is_trashed",
        "meta_json",
    }

    for line in raw_lines[1:]:
        entry = json.loads(line)
        assert set(entry.keys()) == required_entry_keys
        assert entry["type"] == "entry"
        assert entry["root_id"] == rc["root_id"]
        assert entry["remote_id"] == ""
        assert entry["is_trashed"] is False
        assert ISO_UTC_RE.match(entry["mtime_utc"])
        assert ISO_UTC_RE.match(entry["captured_utc"])
        assert isinstance(entry["meta_json"], dict)
        seen[(entry["parent_dir"], entry["filename"])] = entry

    assert set(seen.keys()) == set(expected_files.keys())

    for key, (data, exp_kind, exp_tier) in expected_files.items():
        entry = seen[key]
        assert entry["kind"] == exp_kind
        assert entry["tier"] == exp_tier
        assert entry["byte_size"] == len(data)
        assert entry["sha256"] == hashlib.sha256(data).hexdigest()
        assert entry["md5"] == hashlib.md5(data).hexdigest()
        assert entry["crc32"] == f"{zlib.crc32(data) & 0xFFFFFFFF:08x}"
        assert entry["ext"] == Path(key[1]).suffix.lower()
