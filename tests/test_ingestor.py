"""Tests for Milestone 1.2 — Pure Set-Difference Ingestion Pipeline."""

from __future__ import annotations

import gzip
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from master_py.db import (
    create_node,
    create_scan_root,
    create_storage_volume,
    get_scan_run,
    init_db,
    list_blobs,
    list_history_events,
    list_instances,
)
from master_py.engine import ingest_snapshot


def _write_snapshot(
    path: Path,
    node_id: str,
    roots_checked: list[dict[str, Any]],
    entries: list[dict[str, Any]],
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = {
        "type": "header",
        "schema_version": 1,
        "node_id": node_id,
        "roots_checked": roots_checked,
    }
    lines = [json.dumps(header)] + [json.dumps({"type": "entry", **e}) for e in entries]
    path.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode("utf-8")))
    return path


def _entry(
    root_id: str,
    parent_dir: str,
    filename: str,
    *,
    remote_id: str = "",
    kind: str = "BINARY",
    tier: int = 1,
    byte_size: int = 1024,
    sha256: str | None = None,
    md5: str | None = None,
    crc32: str | None = None,
    ext: str = ".jpg",
    mtime_utc: str = "2026-12-01T10:00:00Z",
    captured_utc: str = "2026-12-01T10:00:00Z",
    is_trashed: bool = False,
    meta_json: dict[str, Any] | None = None,
    native_ref: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "root_id": root_id,
        "remote_id": remote_id,
        "parent_dir": parent_dir,
        "filename": filename,
        "ext": ext,
        "kind": kind,
        "tier": tier,
        "byte_size": byte_size,
        "sha256": sha256,
        "md5": md5,
        "crc32": crc32,
        "mtime_utc": mtime_utc,
        "captured_utc": captured_utc,
        "is_trashed": is_trashed,
        "meta_json": meta_json or {},
    }
    if native_ref is not None:
        out["native_ref"] = native_ref
    return out


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = init_db(tmp_path / "ingest_test.db")
    try:
        yield c
    finally:
        c.close()


def test_a_exact_cross_node_duplicate(conn: sqlite3.Connection, tmp_path: Path) -> None:
    node_a = create_node(conn, "Node A", "CONTROLLABLE", "LOCAL_FS")
    root_a = create_scan_root(conn, node_a["node_id"], "C:\\data")
    node_b = create_node(conn, "Node B", "CONTROLLABLE", "LAN_AGENT")
    root_b = create_scan_root(conn, node_b["node_id"], "D:\\backup")

    sha = "a" * 64
    snap_a = _write_snapshot(
        tmp_path / "a.jsonl.gz",
        node_a["node_id"],
        [{"root_id": root_a["root_id"], "path": "C:\\data", "volume_id": "VOL-A", "reachable": True}],
        [_entry(root_a["root_id"], "photos", "img.jpg", byte_size=2048, sha256=sha, md5="1" * 32, crc32="aabbccdd")],
    )
    snap_b = _write_snapshot(
        tmp_path / "b.jsonl.gz",
        node_b["node_id"],
        [{"root_id": root_b["root_id"], "path": "D:\\backup", "volume_id": "VOL-B", "reachable": True}],
        [_entry(root_b["root_id"], "archive", "img_copy.jpg", byte_size=2048, sha256=sha, md5="1" * 32, crc32="aabbccdd")],
    )

    res_a = ingest_snapshot(conn, snap_a)
    res_b = ingest_snapshot(conn, snap_b)

    assert res_a.status == "COMPLETED"
    assert res_b.status == "COMPLETED"
    blobs = list_blobs(conn)
    assert len(blobs) == 1
    instances = list_instances(conn, blob_id=blobs[0]["blob_id"], state="PRESENT")
    assert len(instances) == 2
    assert {i["node_id"] for i in instances} == {node_a["node_id"], node_b["node_id"]}

    # First-time volume_id bind persisted
    vol_a = conn.execute("SELECT volume_id FROM scan_roots WHERE root_id = ?", (root_a["root_id"],)).fetchone()[0]
    assert vol_a == "VOL-A"


def test_b_takeout_crc32_upgrade_on_local_match(conn: sqlite3.Connection, tmp_path: Path) -> None:
    snap_node = create_node(conn, "Photo Snapshot", "SNAPSHOT_ONLY", "GPHOTOS_TAKEOUT")
    v_zip = create_storage_volume(conn, "ZIP-1", volume_id="ZIP-1", last_host_node_id=snap_node["node_id"])
    snap_root = create_scan_root(conn, snap_node["node_id"], "takeout-001.zip", volume_id=v_zip["volume_id"])
    local_node = create_node(conn, "Local Node", "CONTROLLABLE", "LOCAL_FS")
    v_loc = create_storage_volume(conn, "VOL-L", volume_id="VOL-L", last_host_node_id=local_node["node_id"])
    local_root = create_scan_root(conn, local_node["node_id"], "D:\\photos", volume_id=v_loc["volume_id"])

    takeout_snap = _write_snapshot(
        tmp_path / "takeout.jsonl.gz",
        snap_node["node_id"],
        [{"root_id": snap_root["root_id"], "path": "takeout-001.zip", "volume_id": "ZIP-1", "reachable": True}],
        [_entry(snap_root["root_id"], "Takeout/2025", "trip.jpg", byte_size=4096, sha256=None, crc32="DEADBEEF")],
    )
    local_snap = _write_snapshot(
        tmp_path / "local.jsonl.gz",
        local_node["node_id"],
        [{"root_id": local_root["root_id"], "path": "D:\\photos", "volume_id": "VOL-L", "reachable": True}],
        [_entry(local_root["root_id"], "2025", "trip.jpg", byte_size=4096, sha256="f" * 64, md5="e" * 32, crc32="deadbeef")],
    )

    ingest_snapshot(conn, takeout_snap)
    assert len(list_blobs(conn)) == 1
    assert list_blobs(conn)[0]["sha256"] is None

    res_local = ingest_snapshot(conn, local_snap)
    assert res_local.takeout_upgrades == 1
    blobs = list_blobs(conn)
    assert len(blobs) == 1
    assert blobs[0]["sha256"] == "f" * 64
    assert blobs[0]["md5"] == "e" * 32
    assert len(list_instances(conn, blob_id=blobs[0]["blob_id"], state="PRESENT")) == 2


def test_c_takeout_album_double_export_collapse(conn: sqlite3.Connection, tmp_path: Path) -> None:
    snap_node = create_node(conn, "Takeout Node", "SNAPSHOT_ONLY", "GPHOTOS_TAKEOUT")
    v_zip = create_storage_volume(conn, "ZIP-2", volume_id="ZIP-2", last_host_node_id=snap_node["node_id"])
    snap_root = create_scan_root(conn, snap_node["node_id"], "takeout.zip", volume_id=v_zip["volume_id"])

    snap = _write_snapshot(
        tmp_path / "albums.jsonl.gz",
        snap_node["node_id"],
        [{"root_id": snap_root["root_id"], "path": "takeout.zip", "volume_id": "ZIP-2", "reachable": True}],
        [
            _entry(snap_root["root_id"], "Takeout/Photos from 2024", "IMG_001.jpg", byte_size=5000, crc32="12345678"),
            _entry(snap_root["root_id"], "Takeout/Summer Trip", "IMG_001.jpg", byte_size=5000, crc32="12345678"),
            _entry(snap_root["root_id"], "Takeout/Favorites", "IMG_001.jpg", byte_size=5000, crc32="12345678"),
        ],
    )

    res = ingest_snapshot(conn, snap)
    assert res.entries_collapsed == 2
    assert res.files_seen == 1
    instances = list_instances(conn, state="PRESENT")
    assert len(instances) == 1
    meta = json.loads(instances[0]["meta_json"])
    assert meta["albums"] == [
        "Takeout/Photos from 2024",
        "Takeout/Summer Trip",
        "Takeout/Favorites",
    ]


def test_d_offline_root_and_volume_mismatch_produce_zero_gone(conn: sqlite3.Connection, tmp_path: Path) -> None:
    node = create_node(conn, "Multi Root Node", "CONTROLLABLE", "LOCAL_FS")
    v1 = create_storage_volume(conn, "VOL-1", volume_id="VOL-1", last_host_node_id=node["node_id"])
    vu = create_storage_volume(conn, "VOL-USB", volume_id="VOL-USB", last_host_node_id=node["node_id"])
    r_online = create_scan_root(conn, node["node_id"], "C:\\docs", volume_id=v1["volume_id"])
    r_offline = create_scan_root(conn, node["node_id"], "E:\\usb", volume_id=vu["volume_id"])

    snap1 = _write_snapshot(
        tmp_path / "run1.jsonl.gz",
        node["node_id"],
        [
            {"root_id": r_online["root_id"], "path": "C:\\docs", "volume_id": "VOL-1", "reachable": True},
            {"root_id": r_offline["root_id"], "path": "E:\\usb", "volume_id": "VOL-USB", "reachable": True},
        ],
        [
            _entry(r_online["root_id"], "", "a.pdf", ext=".pdf", byte_size=100, sha256="1" * 64),
            _entry(r_offline["root_id"], "", "b.pdf", ext=".pdf", byte_size=200, sha256="2" * 64),
        ],
    )
    res1 = ingest_snapshot(conn, snap1)
    assert res1.status == "COMPLETED"

    # Run 2: USB root is offline
    snap2 = _write_snapshot(
        tmp_path / "run2.jsonl.gz",
        node["node_id"],
        [
            {"root_id": r_online["root_id"], "path": "C:\\docs", "volume_id": "VOL-1", "reachable": True},
            {"root_id": r_offline["root_id"], "path": "E:\\usb", "volume_id": "VOL-USB", "reachable": False},
        ],
        [_entry(r_online["root_id"], "", "a.pdf", ext=".pdf", byte_size=100, sha256="1" * 64)],
    )
    res2 = ingest_snapshot(conn, snap2)
    assert res2.status == "PARTIAL"
    assert res2.gone_events == 0
    assert res2.roots_skipped_offline == 1
    assert get_scan_run(conn, res2.run_id)["status"] == "PARTIAL"
    assert len(list_instances(conn, root_id=r_offline["root_id"], state="PRESENT")) == 1

    # Run 3: USB root reports wrong volume_id -> still skipped, zero GONE
    snap3 = _write_snapshot(
        tmp_path / "run3.jsonl.gz",
        node["node_id"],
        [
            {"root_id": r_online["root_id"], "path": "C:\\docs", "volume_id": "VOL-1", "reachable": True},
            {"root_id": r_offline["root_id"], "path": "E:\\usb", "volume_id": "WRONG-VOL", "reachable": True},
        ],
        [_entry(r_online["root_id"], "", "a.pdf", ext=".pdf", byte_size=100, sha256="1" * 64)],
    )
    res3 = ingest_snapshot(conn, snap3)
    assert res3.status == "PARTIAL"
    assert res3.gone_events == 0
    assert len(list_instances(conn, root_id=r_offline["root_id"], state="PRESENT")) == 1


def test_e_file_replaced_at_same_path_logs_gone_and_seen(conn: sqlite3.Connection, tmp_path: Path) -> None:
    node = create_node(conn, "Node X", "CONTROLLABLE", "LOCAL_FS")
    vw = create_storage_volume(conn, "VOL-W", volume_id="VOL-W", last_host_node_id=node["node_id"])
    root = create_scan_root(conn, node["node_id"], "C:\\work", volume_id=vw["volume_id"])

    snap1 = _write_snapshot(
        tmp_path / "r1.jsonl.gz",
        node["node_id"],
        [{"root_id": root["root_id"], "path": "C:\\work", "volume_id": "VOL-W", "reachable": True}],
        [_entry(root["root_id"], "docs", "report.pdf", ext=".pdf", byte_size=500, sha256="1" * 64)],
    )
    snap2 = _write_snapshot(
        tmp_path / "r2.jsonl.gz",
        node["node_id"],
        [{"root_id": root["root_id"], "path": "C:\\work", "volume_id": "VOL-W", "reachable": True}],
        [_entry(root["root_id"], "docs", "report.pdf", ext=".pdf", byte_size=600, sha256="2" * 64)],
    )

    ingest_snapshot(conn, snap1)
    res2 = ingest_snapshot(conn, snap2)

    assert res2.gone_events == 1
    assert res2.seen_events == 1
    events_r2 = list_history_events(conn, run_id=res2.run_id)
    types = {e["event_type"] for e in events_r2}
    assert "GONE" in types
    assert "SEEN" in types
    assert "ZERO_COPIES" in types
    assert "MODIFIED" not in types

    blobs = {b["sha256"]: b for b in list_blobs(conn)}
    assert blobs["1" * 64]["status"] == "ZERO_COPIES"
    assert blobs["2" * 64]["status"] == "ACTIVE"


def test_f_file_removed_from_all_nodes_triggers_zero_copies(conn: sqlite3.Connection, tmp_path: Path) -> None:
    node_a = create_node(conn, "Node A", "CONTROLLABLE", "LOCAL_FS")
    va = create_storage_volume(conn, "V-A", volume_id="V-A", last_host_node_id=node_a["node_id"])
    root_a = create_scan_root(conn, node_a["node_id"], "C:\\a", volume_id=va["volume_id"])
    node_b = create_node(conn, "Node B", "CONTROLLABLE", "LOCAL_FS")
    vb = create_storage_volume(conn, "V-B", volume_id="V-B", last_host_node_id=node_b["node_id"])
    root_b = create_scan_root(conn, node_b["node_id"], "D:\\b", volume_id=vb["volume_id"])
    sha = "c" * 64

    ingest_snapshot(
        conn,
        _write_snapshot(
            tmp_path / "a1.jsonl.gz",
            node_a["node_id"],
            [{"root_id": root_a["root_id"], "path": "C:\\a", "volume_id": "V-A", "reachable": True}],
            [_entry(root_a["root_id"], "", "keep.jpg", sha256=sha)],
        ),
    )
    ingest_snapshot(
        conn,
        _write_snapshot(
            tmp_path / "b1.jsonl.gz",
            node_b["node_id"],
            [{"root_id": root_b["root_id"], "path": "D:\\b", "volume_id": "V-B", "reachable": True}],
            [_entry(root_b["root_id"], "", "keep.jpg", sha256=sha)],
        ),
    )

    # Removed from Node A only -> still ACTIVE because Node B has a PRESENT copy
    res_a2 = ingest_snapshot(
        conn,
        _write_snapshot(
            tmp_path / "a2.jsonl.gz",
            node_a["node_id"],
            [{"root_id": root_a["root_id"], "path": "C:\\a", "volume_id": "V-A", "reachable": True}],
            [],
        ),
    )
    assert res_a2.zero_copies_events == 0
    assert list_blobs(conn)[0]["status"] == "ACTIVE"

    # Removed from Node B -> now 0 copies -> ZERO_COPIES
    res_b2 = ingest_snapshot(
        conn,
        _write_snapshot(
            tmp_path / "b2.jsonl.gz",
            node_b["node_id"],
            [{"root_id": root_b["root_id"], "path": "D:\\b", "volume_id": "V-B", "reachable": True}],
            [],
        ),
    )
    assert res_b2.zero_copies_events == 1
    assert list_blobs(conn)[0]["status"] == "ZERO_COPIES"

    # Reappears on Node A in a new snapshot -> flips back to ACTIVE
    ingest_snapshot(
        conn,
        _write_snapshot(
            tmp_path / "a3.jsonl.gz",
            node_a["node_id"],
            [{"root_id": root_a["root_id"], "path": "C:\\a", "volume_id": "V-A", "reachable": True, "seq": 3}],
            [_entry(root_a["root_id"], "", "keep.jpg", sha256=sha)],
        ),
    )
    assert list_blobs(conn)[0]["status"] == "ACTIVE"


def test_g_zero_byte_files_excluded_from_duplicate_grouping(conn: sqlite3.Connection, tmp_path: Path) -> None:
    node = create_node(conn, "Node Z", "CONTROLLABLE", "LOCAL_FS")
    vz = create_storage_volume(conn, "V-Z", volume_id="V-Z", last_host_node_id=node["node_id"])
    root = create_scan_root(conn, node["node_id"], "C:\\z", volume_id=vz["volume_id"])
    empty_sha = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    entries = [
        _entry(root["root_id"], "", "empty1.txt", ext=".txt", tier=3, byte_size=0, sha256=empty_sha),
        _entry(root["root_id"], "", "empty2.txt", ext=".txt", tier=3, byte_size=0, sha256=empty_sha),
    ]
    snap1 = _write_snapshot(
        tmp_path / "z1.jsonl.gz",
        node["node_id"],
        [{"root_id": root["root_id"], "path": "C:\\z", "volume_id": "V-Z", "reachable": True}],
        entries,
    )
    ingest_snapshot(conn, snap1)
    blobs = list_blobs(conn)
    assert len(blobs) == 2
    assert all(b["kind"] == "EMPTY" and b["sha256"] is None for b in blobs)

    # Fresh second snapshot with identical unchanged 0-byte files must not emit GONE/SEEN churn
    snap2 = _write_snapshot(
        tmp_path / "z2.jsonl.gz",
        node["node_id"],
        [{"root_id": root["root_id"], "path": "C:\\z", "volume_id": "V-Z", "reachable": True, "marker": "run2"}],
        entries,
    )
    res2 = ingest_snapshot(conn, snap2)
    assert res2.seen_events == 0
    assert res2.gone_events == 0
    assert len(list_blobs(conn)) == 2


def test_cloud_native_and_trashed_copy_sweep(conn: sqlite3.Connection, tmp_path: Path) -> None:
    node = create_node(conn, "Drive Node", "CONTROLLABLE", "GDRIVE")
    vd = create_storage_volume(conn, "DRV-1", volume_id="DRV-1", last_host_node_id=node["node_id"])
    root = create_scan_root(conn, node["node_id"], "My Drive", volume_id=vd["volume_id"])
    sha = "d" * 64

    snap1 = _write_snapshot(
        tmp_path / "d1.jsonl.gz",
        node["node_id"],
        [{"root_id": root["root_id"], "path": "My Drive", "volume_id": "DRV-1", "reachable": True}],
        [
            _entry(
                root["root_id"],
                "Docs",
                "Notes",
                remote_id="gdoc-1",
                kind="CLOUD_NATIVE",
                tier=2,
                byte_size=0,
                ext="",
                native_ref="gdrive:gdoc-1",
            ),
            _entry(
                root["root_id"],
                "Photos",
                "old.jpg",
                remote_id="file-2",
                byte_size=512,
                sha256=sha,
                is_trashed=True,
            ),
        ],
    )
    res = ingest_snapshot(conn, snap1)
    assert res.status == "COMPLETED"
    assert res.zero_copies_events == 1

    blobs = {b["kind"]: b for b in list_blobs(conn)}
    assert blobs["CLOUD_NATIVE"]["status"] == "ACTIVE"
    assert blobs["BINARY"]["status"] == "ZERO_COPIES"
