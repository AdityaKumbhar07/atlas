"""Comprehensive tests for Milestone 1.5A:
- Identity (canonical_origin_id reconnect, is_archived, wrong-node abort)
- Storage Volumes (dual-boot same-volume merge, volume_fingerprint mismatch)
- Replay Guards (duplicate snapshot_sha256 / snapshot_uuid, stale rollback block & allow_historical)
- Overlap Elimination (parent/child overlap helper + zero fake dupes)
- Per-Root Targeted Sync (scope_rel_dir subtree diff never marks siblings GONE)
- Project Bundle Auto-Detection (.uproject, .git, CMakeLists.txt, package.json, Engine/, Intermediate/, Saved/)
- Blobs v3.5 (no tier column, width/height, CLOUD_STUB & SHORTCUT kinds)
- C++20 Scanner Hardening (origin_id, volume_fingerprint, snapshot_uuid/utc, volume-relative parent_dir, DCIM/.thumbnails & .thumbdata*)
"""

from __future__ import annotations

import gzip
import json
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from master_py.db import (
    archive_node,
    create_node,
    create_scan_root,
    create_storage_volume,
    find_overlapping_scan_roots,
    get_node,
    get_storage_volume_by_fingerprint,
    init_db,
    list_blobs,
    list_imported_snapshots,
    list_instances,
    list_nodes,
    list_scan_runs,
)
from master_py.engine import (
    DuplicateSnapshotError,
    OriginMismatchError,
    StaleSnapshotError,
    ingest_snapshot,
)

BIN_WIN7 = REPO_ROOT / "bin" / "atlas_win7.exe"
BIN_WIN11 = REPO_ROOT / "bin" / "atlas_win11.exe"


def _write_snapshot(
    path: Path,
    *,
    node_id: str,
    origin_id: str | None = None,
    snapshot_uuid: str | None = None,
    snapshot_utc: str | None = None,
    roots_checked: list[dict[str, Any]],
    entries: list[dict[str, Any]],
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    header: dict[str, Any] = {
        "type": "header",
        "schema_version": 1,
        "node_id": node_id,
        "roots_checked": roots_checked,
    }
    if origin_id is not None:
        header["origin_id"] = origin_id
    if snapshot_uuid is not None:
        header["snapshot_uuid"] = snapshot_uuid
    if snapshot_utc is not None:
        header["snapshot_utc"] = snapshot_utc

    lines = [json.dumps(header)] + [json.dumps({"type": "entry", **e}) for e in entries]
    path.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode("utf-8")))
    return path


def _entry(
    root_id: str,
    parent_dir: str,
    filename: str,
    *,
    kind: str = "BINARY",
    byte_size: int = 1024,
    sha256: str | None = None,
    md5: str | None = None,
    crc32: str | None = None,
    ext: str = ".jpg",
    remote_id: str = "",
    native_ref: str | None = None,
    width: int | None = None,
    height: int | None = None,
) -> dict[str, Any]:
    d: dict[str, Any] = {
        "root_id": root_id,
        "remote_id": remote_id,
        "parent_dir": parent_dir,
        "filename": filename,
        "ext": ext,
        "kind": kind,
        "byte_size": byte_size,
        "sha256": sha256,
        "md5": md5,
        "crc32": crc32,
        "mtime_utc": "2026-12-01T10:00:00Z",
        "captured_utc": "2026-12-01T10:00:00Z",
        "is_trashed": False,
        "meta_json": {},
    }
    if native_ref is not None:
        d["native_ref"] = native_ref
    if width is not None:
        d["width"] = width
    if height is not None:
        d["height"] = height
    return d


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = init_db(tmp_path / "m15a.db")
    try:
        yield c
    finally:
        c.close()


def test_readd_node_reconnects_instead_of_cloning(conn: sqlite3.Connection) -> None:
    n1 = create_node(
        conn,
        "Laptop A",
        "CONTROLLABLE",
        "LOCAL_FS",
        canonical_origin_id="win-guid-1234",
        config_json='{"k": 1}',
    )
    assert n1["is_archived"] == 0
    archived = archive_node(conn, n1["node_id"])
    assert archived is not None and archived["is_archived"] == 1
    assert len(list_nodes(conn, include_archived=False)) == 0

    # Re-adding the same (connector_type, canonical_origin_id) reconnects & unarchives
    n2 = create_node(
        conn,
        "Laptop A Renamed",
        "CONTROLLABLE",
        "LOCAL_FS",
        canonical_origin_id="win-guid-1234",
    )
    assert n2["node_id"] == n1["node_id"]
    assert n2["is_archived"] == 0
    assert n2["display_name"] == "Laptop A Renamed"
    assert n2["config_json"] == '{"k": 1}'
    assert len(list_nodes(conn)) == 1

    # Different connector_type with the same origin string is allowed as a distinct node
    n3 = create_node(
        conn,
        "Laptop A via LAN",
        "CONTROLLABLE",
        "LAN_AGENT",
        canonical_origin_id="win-guid-1234",
    )
    assert n3["node_id"] != n1["node_id"]
    assert len(list_nodes(conn)) == 2


def test_duplicate_snapshot_rejection(conn: sqlite3.Connection, tmp_path: Path) -> None:
    node = create_node(conn, "PC", "CONTROLLABLE", "LOCAL_FS", canonical_origin_id="orig-1")
    root = create_scan_root(conn, node["node_id"], "D:\\data")

    snap = _write_snapshot(
        tmp_path / "s1.jsonl.gz",
        node_id=node["node_id"],
        origin_id="orig-1",
        snapshot_uuid="uuid-snap-1",
        snapshot_utc="2026-12-10T10:00:00Z",
        roots_checked=[
            {"root_id": root["root_id"], "path": "D:\\data", "volume_fingerprint": "fp-1", "reachable": True}
        ],
        entries=[_entry(root["root_id"], "", "a.txt", ext=".txt", sha256="1" * 64)],
    )
    res = ingest_snapshot(conn, snap)
    assert res.status == "COMPLETED"
    assert len(list_imported_snapshots(conn)) == 1
    assert len(list_scan_runs(conn)) == 1

    # Exact same file bytes -> rejected by snapshot_sha256 before writing scan_runs
    with pytest.raises(DuplicateSnapshotError):
        ingest_snapshot(conn, snap)
    assert len(list_scan_runs(conn)) == 1

    # Different file bytes but same snapshot_uuid -> rejected by snapshot_uuid
    snap_same_uuid = _write_snapshot(
        tmp_path / "s1_dup_uuid.jsonl.gz",
        node_id=node["node_id"],
        origin_id="orig-1",
        snapshot_uuid="uuid-snap-1",
        snapshot_utc="2026-12-10T11:00:00Z",
        roots_checked=[
            {"root_id": root["root_id"], "path": "D:\\data", "volume_fingerprint": "fp-1", "reachable": True}
        ],
        entries=[_entry(root["root_id"], "", "a.txt", ext=".txt", sha256="1" * 64)],
    )
    with pytest.raises(DuplicateSnapshotError):
        ingest_snapshot(conn, snap_same_uuid)
    assert len(list_scan_runs(conn)) == 1


def test_old_snapshot_rollback_rejection_and_allow_historical(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    node = create_node(conn, "PC", "CONTROLLABLE", "LOCAL_FS", canonical_origin_id="orig-rb")
    root = create_scan_root(conn, node["node_id"], "D:\\data")

    snap_new = _write_snapshot(
        tmp_path / "new.jsonl.gz",
        node_id=node["node_id"],
        origin_id="orig-rb",
        snapshot_uuid="uuid-new",
        snapshot_utc="2026-12-20T12:00:00Z",
        roots_checked=[
            {"root_id": root["root_id"], "path": "D:\\data", "volume_fingerprint": "fp-rb", "reachable": True}
        ],
        entries=[_entry(root["root_id"], "", "current.jpg", sha256="a" * 64)],
    )
    ingest_snapshot(conn, snap_new)

    snap_old = _write_snapshot(
        tmp_path / "old.jsonl.gz",
        node_id=node["node_id"],
        origin_id="orig-rb",
        snapshot_uuid="uuid-old",
        snapshot_utc="2026-12-10T12:00:00Z",
        roots_checked=[
            {"root_id": root["root_id"], "path": "D:\\data", "volume_fingerprint": "fp-rb", "reachable": True}
        ],
        entries=[_entry(root["root_id"], "", "old.jpg", sha256="b" * 64)],
    )

    with pytest.raises(StaleSnapshotError):
        ingest_snapshot(conn, snap_old)
    assert len(list_scan_runs(conn)) == 1
    assert len(list_instances(conn, state="PRESENT")) == 1

    # Explicitly allowing historical import succeeds without regressing volume.last_scanned_utc
    res_hist = ingest_snapshot(conn, snap_old, allow_historical=True)
    assert res_hist.status == "COMPLETED"
    vol = get_storage_volume_by_fingerprint(conn, "fp-rb")
    assert vol is not None
    assert vol["last_scanned_utc"] == "2026-12-20T12:00:00Z"


def test_wrong_node_import_aborts_before_writing(conn: sqlite3.Connection, tmp_path: Path) -> None:
    node_a = create_node(conn, "Node A", "CONTROLLABLE", "LAN_AGENT", canonical_origin_id="origin-a")
    root_a = create_scan_root(conn, node_a["node_id"], "C:\\a")

    snap_wrong = _write_snapshot(
        tmp_path / "wrong.jsonl.gz",
        node_id=node_a["node_id"],
        origin_id="origin-b",
        snapshot_uuid="uuid-wrong",
        snapshot_utc="2026-12-22T00:00:00Z",
        roots_checked=[
            {"root_id": root_a["root_id"], "path": "C:\\a", "volume_fingerprint": "fp-a", "reachable": True}
        ],
        entries=[_entry(root_a["root_id"], "", "bad.jpg", sha256="c" * 64)],
    )

    with pytest.raises(OriginMismatchError):
        ingest_snapshot(conn, snap_wrong, node_id=node_a["node_id"])
    assert len(list_scan_runs(conn)) == 0
    assert len(list_instances(conn)) == 0
    assert len(list_imported_snapshots(conn)) == 0

    # Missing origin_id on a node that already has canonical_origin_id also aborts
    snap_missing = _write_snapshot(
        tmp_path / "missing_origin.jsonl.gz",
        node_id=node_a["node_id"],
        origin_id=None,
        snapshot_uuid="uuid-missing",
        snapshot_utc="2026-12-22T01:00:00Z",
        roots_checked=[
            {"root_id": root_a["root_id"], "path": "C:\\a", "volume_fingerprint": "fp-a", "reachable": True}
        ],
        entries=[_entry(root_a["root_id"], "", "bad.jpg", sha256="c" * 64)],
    )
    with pytest.raises(OriginMismatchError):
        ingest_snapshot(conn, snap_missing, node_id=node_a["node_id"])
    assert len(list_scan_runs(conn)) == 0


def test_dual_boot_same_volume_merge(conn: sqlite3.Connection, tmp_path: Path) -> None:
    win_node = create_node(conn, "DualBoot Win11", "CONTROLLABLE", "LOCAL_FS", canonical_origin_id="win-guid")
    win_root = create_scan_root(conn, win_node["node_id"], "D:\\Shared")

    other_node = create_node(conn, "DualBoot Win7", "CONTROLLABLE", "LAN_AGENT", canonical_origin_id="win7-guid")
    other_root = create_scan_root(conn, other_node["node_id"], "E:\\Shared")

    shared_fp = "atlas-vol-uuid-123:AABB-CCDD"
    sha = "d" * 64

    snap_win = _write_snapshot(
        tmp_path / "win11.jsonl.gz",
        node_id=win_node["node_id"],
        origin_id="win-guid",
        snapshot_uuid="uuid-db-1",
        snapshot_utc="2026-12-22T08:00:00Z",
        roots_checked=[
            {
                "root_id": win_root["root_id"],
                "path": "D:\\Shared",
                "volume_id": "AABB-CCDD",
                "volume_fingerprint": shared_fp,
                "mount_point": "D:\\",
                "scope_rel_dir": "Shared",
                "reachable": True,
            }
        ],
        entries=[_entry(win_root["root_id"], "Shared/Photos", "family.jpg", sha256=sha, width=4000, height=3000)],
    )
    snap_other = _write_snapshot(
        tmp_path / "win7.jsonl.gz",
        node_id=other_node["node_id"],
        origin_id="win7-guid",
        snapshot_uuid="uuid-db-2",
        snapshot_utc="2026-12-22T09:00:00Z",
        roots_checked=[
            {
                "root_id": other_root["root_id"],
                "path": "E:\\Shared",
                "volume_id": "AABB-CCDD",
                "volume_fingerprint": shared_fp,
                "mount_point": "E:\\",
                "scope_rel_dir": "Shared",
                "reachable": True,
            }
        ],
        entries=[_entry(other_root["root_id"], "Shared/Photos", "family.jpg", sha256=sha)],
    )

    ingest_snapshot(conn, snap_win)
    res2 = ingest_snapshot(conn, snap_other)
    assert res2.status == "COMPLETED"
    assert res2.seen_events == 0
    assert res2.gone_events == 0

    vol = get_storage_volume_by_fingerprint(conn, shared_fp)
    assert vol is not None
    assert vol["last_host_node_id"] == other_node["node_id"]
    assert vol["last_mount_point"] == "E:\\"

    # Exactly ONE instance row on the shared physical volume (merged, zero fake dupes!)
    insts = list_instances(conn, volume_id=vol["volume_id"], state="PRESENT")
    assert len(insts) == 1
    assert insts[0]["parent_dir"] == "Shared/Photos"

    blobs = list_blobs(conn)
    assert len(blobs) == 1
    assert blobs[0]["width"] == 4000 and blobs[0]["height"] == 3000


def test_overlapping_parent_child_roots_zero_fake_dupes(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    node = create_node(conn, "Workstation", "CONTROLLABLE", "LOCAL_FS", canonical_origin_id="ws-1")
    vol = create_storage_volume(conn, "fp-ovl", volume_id="VOL-OVL", last_host_node_id=node["node_id"])
    r_parent = create_scan_root(conn, node["node_id"], "D:\\", volume_id=vol["volume_id"], scope_rel_dir="")
    r_child = create_scan_root(conn, node["node_id"], "D:\\Photos", volume_id=vol["volume_id"], scope_rel_dir="Photos")

    # Overlap detection helper catches PARENT_OF, CHILD_OF, and EXACT
    ov_for_child = find_overlapping_scan_roots(conn, vol["volume_id"], "Photos/2026")
    assert {r["overlap_type"] for r in ov_for_child} == {"PARENT_OF"}
    ov_for_root = find_overlapping_scan_roots(conn, vol["volume_id"], "", exclude_root_id=r_parent["root_id"])
    assert len(ov_for_root) == 1 and ov_for_root[0]["overlap_type"] == "CHILD_OF"
    ov_exact = find_overlapping_scan_roots(conn, vol["volume_id"], "photos")
    assert any(r["overlap_type"] == "EXACT" for r in ov_exact)

    # Disjoint sibling does NOT overlap child root (only overlaps whole-volume root r_parent)
    assert find_overlapping_scan_roots(
        conn, vol["volume_id"], "Documents/Taxes", exclude_root_id=r_parent["root_id"]
    ) == []

    # Scanning parent root first, then overlapping child root -> zero fake duplicates
    snap_parent = _write_snapshot(
        tmp_path / "ov_parent.jsonl.gz",
        node_id=node["node_id"],
        origin_id="ws-1",
        snapshot_uuid="ov-1",
        snapshot_utc="2026-12-22T10:00:00Z",
        roots_checked=[
            {
                "root_id": r_parent["root_id"],
                "path": "D:\\",
                "volume_fingerprint": "fp-ovl",
                "scope_rel_dir": "",
                "reachable": True,
            }
        ],
        entries=[
            _entry(r_parent["root_id"], "Photos", "p1.jpg", sha256="1" * 64),
            _entry(r_parent["root_id"], "Photos/2026", "p2.jpg", sha256="2" * 64),
            _entry(r_parent["root_id"], "Docs", "d1.pdf", ext=".pdf", sha256="3" * 64),
        ],
    )
    ingest_snapshot(conn, snap_parent)
    assert len(list_instances(conn, state="PRESENT")) == 3

    snap_child = _write_snapshot(
        tmp_path / "ov_child.jsonl.gz",
        node_id=node["node_id"],
        origin_id="ws-1",
        snapshot_uuid="ov-2",
        snapshot_utc="2026-12-22T10:05:00Z",
        roots_checked=[
            {
                "root_id": r_child["root_id"],
                "path": "D:\\Photos",
                "volume_fingerprint": "fp-ovl",
                "scope_rel_dir": "Photos",
                "reachable": True,
            }
        ],
        entries=[
            _entry(r_child["root_id"], "Photos", "p1.jpg", sha256="1" * 64),
            _entry(r_child["root_id"], "Photos/2026", "p2.jpg", sha256="2" * 64),
        ],
    )
    res_child = ingest_snapshot(conn, snap_child)
    assert res_child.seen_events == 0
    assert res_child.gone_events == 0
    assert len(list_instances(conn, state="PRESENT")) == 3


def test_per_root_targeted_sync_preserves_siblings(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    node = create_node(conn, "Laptop", "CONTROLLABLE", "LOCAL_FS", canonical_origin_id="lap-1")
    vol = create_storage_volume(conn, "fp-lap", volume_id="VOL-LAP", last_host_node_id=node["node_id"])
    r_all = create_scan_root(conn, node["node_id"], "D:\\", volume_id=vol["volume_id"], scope_rel_dir="")
    r_photos = create_scan_root(conn, node["node_id"], "D:\\Photos", volume_id=vol["volume_id"], scope_rel_dir="Photos")

    ingest_snapshot(
        conn,
        _write_snapshot(
            tmp_path / "full.jsonl.gz",
            node_id=node["node_id"],
            origin_id="lap-1",
            snapshot_uuid="tgt-1",
            snapshot_utc="2026-12-22T11:00:00Z",
            roots_checked=[
                {"root_id": r_all["root_id"], "path": "D:\\", "volume_fingerprint": "fp-lap", "scope_rel_dir": "", "reachable": True}
            ],
            entries=[
                _entry(r_all["root_id"], "Photos", "keep.jpg", sha256="1" * 64),
                _entry(r_all["root_id"], "Photos/Trip", "removed.jpg", sha256="2" * 64),
                _entry(r_all["root_id"], "PhotosBackup", "sibling_prefix.jpg", sha256="3" * 64),
                _entry(r_all["root_id"], "Docs", "contract.pdf", ext=".pdf", sha256="4" * 64),
            ],
        ),
    )

    # Targeted sync of ONLY scope_rel_dir="Photos" where Trip/removed.jpg is gone
    res = ingest_snapshot(
        conn,
        _write_snapshot(
            tmp_path / "photos_only.jsonl.gz",
            node_id=node["node_id"],
            origin_id="lap-1",
            snapshot_uuid="tgt-2",
            snapshot_utc="2026-12-22T11:05:00Z",
            roots_checked=[
                {"root_id": r_photos["root_id"], "path": "D:\\Photos", "volume_fingerprint": "fp-lap", "scope_rel_dir": "Photos", "reachable": True}
            ],
            entries=[
                _entry(r_photos["root_id"], "Photos", "keep.jpg", sha256="1" * 64),
            ],
        ),
    )
    assert res.gone_events == 1
    present = {(i["parent_dir"], i["filename"]) for i in list_instances(conn, state="PRESENT")}
    gone = {(i["parent_dir"], i["filename"]) for i in list_instances(conn, state="GONE")}
    assert gone == {("Photos/Trip", "removed.jpg")}
    assert present == {
        ("Photos", "keep.jpg"),
        ("PhotosBackup", "sibling_prefix.jpg"),  # prefix collision protected!
        ("Docs", "contract.pdf"),
    }


def test_project_bundle_auto_detection_and_new_kinds(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    node = create_node(conn, "Dev PC", "CONTROLLABLE", "LOCAL_FS", canonical_origin_id="dev-1")
    root = create_scan_root(conn, node["node_id"], "D:\\Work")

    snap = _write_snapshot(
        tmp_path / "proj.jsonl.gz",
        node_id=node["node_id"],
        origin_id="dev-1",
        snapshot_uuid="proj-1",
        snapshot_utc="2026-12-22T12:00:00Z",
        roots_checked=[
            {"root_id": root["root_id"], "path": "D:\\Work", "volume_fingerprint": "fp-dev", "scope_rel_dir": "", "reachable": True}
        ],
        entries=[
            # Unreal project
            _entry(root["root_id"], "Games/MyGame", "MyGame.uproject", ext=".uproject", sha256="1" * 64),
            _entry(root["root_id"], "Games/MyGame/Intermediate/Build", "cache.obj", ext=".obj", sha256="2" * 64),
            _entry(root["root_id"], "Games/MyGame/Saved/Logs", "run.log", ext=".log", sha256="3" * 64),
            # CMake project
            _entry(root["root_id"], "Tools/Atlas", "CMakeLists.txt", ext=".txt", sha256="4" * 64),
            _entry(root["root_id"], "Tools/Atlas/src", "main.cpp", ext=".cpp", sha256="5" * 64),
            # Node project
            _entry(root["root_id"], "Web/App", "package.json", ext=".json", sha256="6" * 64),
            _entry(root["root_id"], "Web/App/src", "index.ts", ext=".ts", sha256="7" * 64),
            # Engine / .git markers
            _entry(root["root_id"], "Repo/.git/objects", "ab", ext="", sha256="8" * 64),
            _entry(root["root_id"], "UE/Engine/Binaries", "editor.dll", ext=".dll", sha256="9" * 64),
            # Regular non-project file + new kinds
            _entry(root["root_id"], "Personal/Photos", "sunset.jpg", ext=".jpg", sha256="a" * 64),
            _entry(root["root_id"], "OneDrive/Docs", "placeholder.docx", ext=".docx", kind="CLOUD_STUB", byte_size=4096),
            _entry(root["root_id"], "Desktop", "app.lnk", ext=".lnk", kind="SHORTCUT", byte_size=512),
        ],
    )
    res = ingest_snapshot(conn, snap)
    assert res.status == "COMPLETED"
    assert res.project_internal_count == 9

    by_name = {i["filename"]: i for i in list_instances(conn, state="PRESENT")}
    for proj_file in ("MyGame.uproject", "cache.obj", "run.log", "CMakeLists.txt", "main.cpp", "package.json", "index.ts", "ab", "editor.dll"):
        assert by_name[proj_file]["is_project_internal"] == 1
    assert by_name["cache.obj"]["project_root"] == "Games/MyGame"
    assert by_name["main.cpp"]["project_root"] == "Tools/Atlas"
    assert by_name["index.ts"]["project_root"] == "Web/App"
    assert by_name["ab"]["project_root"] == "Repo"
    assert by_name["editor.dll"]["project_root"] == "UE"

    assert by_name["sunset.jpg"]["is_project_internal"] == 0
    assert by_name["sunset.jpg"]["project_root"] is None

    kinds = {b["kind"] for b in list_blobs(conn)}
    assert {"BINARY", "CLOUD_STUB", "SHORTCUT"}.issubset(kinds)


@pytest.mark.skipif(not BIN_WIN11.is_file(), reason="atlas_win11.exe not built")
def test_win11_scanner_v35_header_anchor_and_android_exclusions(tmp_path: Path) -> None:
    fake_vol = tmp_path / "vol_root"
    scan_sub = fake_vol / "Photos"
    (scan_sub / "DCIM" / ".thumbnails").mkdir(parents=True)
    (scan_sub / "DCIM" / ".thumbnails" / "thumb.jpg").write_bytes(b"ignore-me")
    (scan_sub / "DCIM" / ".thumbdata4-123").write_bytes(b"ignore-me-too")
    (scan_sub / "DCIM" / "real.jpg").write_bytes(b"keep-me-photo-bytes")

    vol_uuid = str(uuid.uuid4())
    (fake_vol / ".atlas_volume.json").write_text(
        json.dumps({"volume_uuid": vol_uuid}), encoding="utf-8"
    )

    snap = tmp_path / "win11_v35.jsonl.gz"
    subprocess.run(
        [
            str(BIN_WIN11),
            "--root", str(scan_sub),
            "--out", str(snap),
            "--node-id", "n-win11",
            "--root-id", "r-photos",
            "--cache", str(tmp_path / "w11.cache.jsonl"),
        ],
        capture_output=True, text=True, check=True,
    )

    lines = [ln for ln in gzip.decompress(snap.read_bytes()).decode("utf-8").splitlines() if ln.strip()]
    hdr = json.loads(lines[0])
    entries = [json.loads(ln) for ln in lines[1:]]

    assert hdr.get("origin_id")  # Windows MachineGuid
    assert hdr.get("snapshot_uuid")
    assert hdr.get("snapshot_utc")
    rc = hdr["roots_checked"][0]
    assert rc["volume_fingerprint"].startswith(vol_uuid + ":")
    assert rc["scope_rel_dir"] == "Photos"

    # Volume-relative parent_dir and DCIM/.thumbnails + .thumbdata* excluded
    assert len(entries) == 1
    assert entries[0]["filename"] == "real.jpg"
    assert entries[0]["parent_dir"] == "Photos/DCIM"
