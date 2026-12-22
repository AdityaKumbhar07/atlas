"""Contract tests for Milestone 0.4 — probes/probe_mobile_adb.py + atlas_android."""

from __future__ import annotations

import ast
import gzip
import importlib.util
import json
from pathlib import Path

import pytest

PROBE_PATH = Path(__file__).resolve().parent / "probe_mobile_adb.py"
ANDROID_SRC = Path(__file__).resolve().parent.parent / "core_cpp" / "android_scanner" / "main.cpp"
ANDROID_BIN = Path(__file__).resolve().parent.parent / "core_cpp" / "android_scanner" / "atlas_android"


def _load_probe_module():
    spec = importlib.util.spec_from_file_location("probe_mobile_adb", PROBE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = _load_probe_module()


def test_readonly_lock_python_and_cpp() -> None:
    source = PROBE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {"remove", "rmtree", "send2trash", "unlink"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in forbidden:
            pytest.fail(f"Forbidden attribute in probe_mobile_adb.py: {node.attr}")
        if isinstance(node, ast.Name) and node.id in forbidden:
            pytest.fail(f"Forbidden symbol in probe_mobile_adb.py: {node.id}")

    cpp = ANDROID_SRC.read_text(encoding="utf-8")
    for bad in ("unlink(", "remove(", "rmdir(", "rename("):
        assert bad not in cpp, f"Forbidden POSIX call in android_scanner/main.cpp: {bad}"
    for req in ("opendir(", "stat(", "gzopen(", ".trashed-", "SinglePassHasher"):
        assert req in cpp, f"Missing required call in android_scanner/main.cpp: {req}"


def test_android_binary_is_arm64_elf() -> None:
    assert ANDROID_BIN.is_file(), "atlas_android not cross-compiled yet"
    header = ANDROID_BIN.read_bytes()[:20]
    assert header[:4] == b"\x7fELF", "Not an ELF binary"
    assert header[4] == 2, "Not 64-bit ELFCLASS64"
    e_machine = int.from_bytes(header[18:20], "little")
    assert e_machine == 183, f"Expected EM_AARCH64 (183), got {e_machine}"


def test_parse_adb_devices_and_select_device() -> None:
    out = (
        "* daemon started successfully\n"
        "List of devices attached\n"
        "10BE8H2APZ00285\tunauthorized\n"
    )
    devices = probe.parse_adb_devices(out)
    assert devices == [("10BE8H2APZ00285", "unauthorized")]
    with pytest.raises(RuntimeError, match="unauthorized"):
        probe.select_device(devices)

    ok_out = "List of devices attached\n10BE8H2APZ00285\tdevice\n"
    assert probe.select_device(probe.parse_adb_devices(ok_out)) == "10BE8H2APZ00285"


def test_parse_df_free_bytes() -> None:
    df = (
        "Filesystem       1K-blocks     Used Available Use% Mounted on\n"
        "/data/media      115343360 45000000  70343360  40% /storage/emulated\n"
    )
    total, free = probe.parse_df_free_bytes(df)
    assert total == 115343360 * 1024
    assert free == 70343360 * 1024


def test_load_snapshot_and_format_report(tmp_path: Path) -> None:
    snap = tmp_path / "mobile.jsonl.gz"
    lines = [
        json.dumps(
            {
                "type": "header",
                "schema_version": 1,
                "node_id": "11111111-1111-4111-8111-111111111111",
                "roots_checked": [],
            }
        )
    ]
    for i in range(7):
        lines.append(
            json.dumps(
                {
                    "type": "entry",
                    "parent_dir": "",
                    "filename": ".trashed-123-img.jpg" if i == 0 else f"IMG_{i}.jpg",
                    "kind": "BINARY",
                    "tier": 1,
                    "byte_size": 1024 + i,
                    "sha256": "a" * 64,
                    "md5": "b" * 32,
                    "crc32": "deadbeef",
                    "is_trashed": i == 0,
                }
            )
        )
    snap.write_bytes(gzip.compress("\n".join(lines).encode("utf-8")))

    _hdr, entries = probe.load_snapshot(snap)
    report = probe.format_report(
        serial="10BE8H2APZ00285",
        remote_dir="/sdcard/DCIM",
        local_out=snap,
        total_bytes=100 * 1024**3,
        free_bytes=50 * 1024**3,
        entries=entries,
    )
    assert "Total entries: 7 (trashed: 1)" in report
    assert ".trashed-123-img.jpg" in report
    assert "IMG_4.jpg" in report
    assert "IMG_5.jpg" not in report
