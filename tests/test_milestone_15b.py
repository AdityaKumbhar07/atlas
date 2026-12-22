"""Comprehensive tests for Milestone 1.5B (Connector Hardening & Per-Root Sync)."""

from __future__ import annotations

import gzip
import io
import json
import sqlite3
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from master_py import cli_sync
from master_py.connectors import (
    AndroidAdbConnector,
    GDriveConnector,
    GPhotosTakeoutConnector,
    LocalFsConnector,
)
from master_py.connectors.android_adb import (
    normalize_android_path,
    parse_sm_list_volumes,
    resolve_volume_identity,
)
from master_py.connectors.gphotos_takeout import (
    PartialYearExportError,
    group_takeout_export_sets,
)
from master_py.db import (
    create_node,
    create_scan_root,
    init_db,
    list_blobs,
    list_instances,
)
from master_py.engine import ingest_snapshot


def _read_snap(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    raw = gzip.decompress(path.read_bytes()).decode("utf-8")
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    return json.loads(lines[0]), [json.loads(ln) for ln in lines[1:]]


def _build_zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_takeout_transport(
    zips: dict[str, tuple[str, bytes, str]],
    *,
    account_perm: str = "perm-owner-1",
) -> httpx.MockTransport:
    """``zips`` maps file_id -> (zip_filename, zip_bytes, owner_perm_id)."""

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/drive/v3/about" in url:
            return httpx.Response(
                200,
                json={"user": {"permissionId": account_perm, "emailAddress": "me@example.com"}},
            )
        for fid, (fname, zbytes, owner_perm) in zips.items():
            if f"/drive/v3/files/{fid}" in url:
                if "alt=media" not in url:
                    return httpx.Response(
                        200,
                        json={
                            "id": fid,
                            "name": fname,
                            "size": str(len(zbytes)),
                            "owners": [{"permissionId": owner_perm, "emailAddress": "me@example.com"}],
                        },
                    )
                rng = req.headers["Range"].removeprefix("bytes=")
                start_s, end_s = rng.split("-")
                start, end = int(start_s), int(end_s)
                return httpx.Response(206, content=zbytes[start : end + 1])
        return httpx.Response(404)

    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# Google Photos Takeout Tests
# ---------------------------------------------------------------------------


def test_takeout_split_zip_sidecar_matching_trash_edited_and_exclusions(
    tmp_path: Path,
) -> None:
    long_media = "a_very_long_camera_photo_filename_20250601_123456.jpg"
    # 46-char truncation of "<long_media>.supplemental-metadata" + ".json"
    truncated_sidecar = f"{long_media}.supplemental-metadata"[:46] + ".json"
    assert len(truncated_sidecar) == 51  # 46 chars + ".json"

    sc_std = json.dumps(
        {
            "photoTakenTime": {"timestamp": "1700000000"},
            "geoData": {"latitude": 12.9716, "longitude": 77.5946, "altitude": 920.0},
        }
    ).encode("utf-8")
    sc_long = json.dumps(
        {
            "photoTakenTime": {"timestamp": "1710000000"},
            "geoData": {"latitude": 0.0, "longitude": 0.0, "altitude": 0.0},
            "geoDataExif": {"latitude": 28.6139, "longitude": 77.2090, "altitude": 216.0},
        }
    ).encode("utf-8")
    sc_dup = json.dumps({"photoTakenTime": {"timestamp": "1720000000"}}).encode("utf-8")

    # Part 1 contains media + archive_browser.html + Trash item + -edited copy
    part1 = _build_zip_bytes(
        {
            "Takeout/archive_browser.html": b"<html>index</html>",
            "Takeout/Google Photos/Photos from 2024/trip.jpg": b"trip-bytes-123",
            f"Takeout/Google Photos/Photos from 2024/{long_media}": b"long-photo-bytes",
            "Takeout/Google Photos/Photos from 2024/IMG_001-edited.jpg": b"edited-bytes",
            "Takeout/Google Photos/Trash/deleted.jpg": b"trashed-bytes",
            "Takeout/Google Photos/Photos from 2024/dup(1).jpg": b"dup-bytes",
        }
    )
    # Part 2 contains ALL the sidecars (cross-part matching!)
    part2 = _build_zip_bytes(
        {
            "Takeout/Google Photos/Photos from 2024/trip.jpg.supplemental-metadata.json": sc_std,
            f"Takeout/Google Photos/Photos from 2024/{truncated_sidecar}": sc_long,
            "Takeout/Google Photos/Photos from 2024/dup.jpg.supplemental-metadata(1).json": sc_dup,
        }
    )

    transport = _make_takeout_transport(
        {
            "z1": ("takeout-20261201T120000Z-001.zip", part1, "perm-owner-1"),
            "z2": ("takeout-20261201T120000Z-002.zip", part2, "perm-owner-1"),
        },
        account_perm="perm-owner-1",
    )

    node = {
        "node_id": "photos-node",
        "display_name": "Photos",
        "canonical_origin_id": "perm-owner-1",
    }
    roots = [
        {"root_id": "r1", "root_path": "z1", "is_enabled": 1},
        {"root_id": "r2", "root_path": "z2", "is_enabled": 1},
    ]

    with httpx.Client(transport=transport) as client:
        conn_obj = GPhotosTakeoutConnector(node, roots, client=client)
        snap = conn_obj.scan_to_snapshot(tmp_path / "split.jsonl.gz")

    hdr, entries = _read_snap(snap)
    assert hdr["origin_id"] == "perm-owner-1"
    names = {e["filename"] for e in entries}
    assert "archive_browser.html" not in names
    assert all(not n.endswith(".json") for n in names)
    assert names == {"trip.jpg", long_media, "IMG_001-edited.jpg", "deleted.jpg", "dup(1).jpg"}

    by_name = {e["filename"]: e for e in entries}
    assert by_name["trip.jpg"]["captured_utc"] == "2023-11-14T22:13:20Z"
    assert by_name["trip.jpg"]["meta_json"]["geo_data"]["latitude"] == pytest.approx(12.9716)

    # 46-char truncated supplemental-metadata sidecar matched across ZIP parts
    assert by_name[long_media]["captured_utc"] == "2024-03-09T16:00:00Z"
    assert by_name[long_media]["meta_json"]["geo_data"]["latitude"] == pytest.approx(28.6139)

    # Numbered duplicate sidecar matched
    assert by_name["dup(1).jpg"]["captured_utc"] == "2024-07-03T09:46:40Z"

    # Trash & -edited tagging
    assert by_name["deleted.jpg"]["is_trashed"] is True
    assert by_name["trip.jpg"]["is_trashed"] is False
    assert by_name["IMG_001-edited.jpg"]["meta_json"]["is_edited"] is True


def test_takeout_missing_zip_part_aborts_and_ownership_check(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="missing part"):
        group_takeout_export_sets(
            [
                {"id": "a", "name": "takeout-20261201T120000Z-001.zip"},
                {"id": "c", "name": "takeout-20261201T120000Z-003.zip"},
            ]
        )
    with pytest.raises(ValueError, match="missing part"):
        group_takeout_export_sets(
            [{"id": "b", "name": "takeout-20261201T120000Z-002.zip"}]
        )
    # Duplicate part number still aborts
    with pytest.raises(ValueError, match="Duplicate part"):
        group_takeout_export_sets(
            [
                {"id": "a1", "name": "takeout-20261201T120000Z-001.zip"},
                {"id": "a2", "name": "takeout-20261201T120000Z-001.zip"},
            ]
        )

    # Multi-batch Google Takeout naming (-1-001.zip, -1-002.zip) groups into one Export Set
    sets = group_takeout_export_sets(
        [
            {"id": "p2", "name": "takeout-20261222T020000Z-1-002.zip"},
            {"id": "p1", "name": "takeout-20261222T020000Z-1-001.zip"},
        ]
    )
    assert list(sets.keys()) == ["takeout-20261222t020000z-1"]
    assert [m["id"] for m in sets["takeout-20261222t020000z-1"]] == ["p1", "p2"]

    # Ownership mismatch aborts before reading Central Directory
    zbytes = _build_zip_bytes({"Takeout/Photos from 2024/a.jpg": b"abc"})
    transport = _make_takeout_transport(
        {"z1": ("takeout-20261201T120000Z-001.zip", zbytes, "perm-OTHER")},
        account_perm="perm-EXPECTED",
    )
    node = {
        "node_id": "photos-node",
        "display_name": "Photos",
        "canonical_origin_id": "perm-EXPECTED",
    }
    with httpx.Client(transport=transport) as client:
        conn_obj = GPhotosTakeoutConnector(
            node, [{"root_id": "r1", "root_path": "z1", "is_enabled": 1}], client=client
        )
        with pytest.raises(PermissionError, match="owners"):
            conn_obj.scan_to_snapshot(tmp_path / "bad_owner.jsonl.gz")


def test_takeout_partial_year_guard(tmp_path: Path) -> None:
    zbytes = _build_zip_bytes(
        {"Takeout/Google Photos/Photos from 2025/new.jpg": b"photo-2025"}
    )
    transport = _make_takeout_transport(
        {"z1": ("takeout-20261201T120000Z-001.zip", zbytes, "perm-1")},
        account_perm="perm-1",
    )
    node = {
        "node_id": "photos-node",
        "display_name": "Photos",
        "canonical_origin_id": "perm-1",
    }
    roots = [{"root_id": "r1", "root_path": "z1", "is_enabled": 1}]

    with httpx.Client(transport=transport) as client:
        conn_obj = GPhotosTakeoutConnector(
            node, roots, client=client, previous_years={2023, 2024, 2025}
        )
        with pytest.raises(PartialYearExportError) as exc_info:
            conn_obj.scan_to_snapshot(tmp_path / "partial.jsonl.gz")
        assert exc_info.value.missing_years == [2023, 2024]

        # Confirmed import proceeds cleanly
        snap = conn_obj.scan_to_snapshot(
            tmp_path / "partial_ok.jsonl.gz", confirm_partial_year=True
        )
        hdr, entries = _read_snap(snap)
        assert hdr["partial_year_confirmed"] is True
        assert len(entries) == 1


# ---------------------------------------------------------------------------
# Android ADB Hardening Tests
# ---------------------------------------------------------------------------


def test_android_sdcard_alias_normalization_and_volume_identity() -> None:
    assert normalize_android_path("/sdcard") == "/storage/emulated/0"
    assert normalize_android_path("/sdcard/DCIM/Camera/") == "/storage/emulated/0/DCIM/Camera"
    assert normalize_android_path("/storage/self/primary/Download") == "/storage/emulated/0/Download"
    assert normalize_android_path("/mnt/sdcard/Pictures") == "/storage/emulated/0/Pictures"

    sm_out = (
        "private mounted null\n"
        "emulated;0 mounted null\n"
        "public:179,65 mounted 1A2B-3C4D\n"
    )
    vols = parse_sm_list_volumes(sm_out)
    assert len(vols) == 3

    vid, vfp, mnt, scope = resolve_volume_identity("/sdcard/DCIM/Camera", "ABC123SERIAL", vols)
    assert vid == "emulated;0"
    assert vfp == "emulated;0:ABC123SERIAL"
    assert mnt == "/storage/emulated/0"
    assert scope == "DCIM/Camera"

    sd_vid, sd_vfp, sd_mnt, sd_scope = resolve_volume_identity(
        "/storage/1A2B-3C4D/Backups", "ABC123SERIAL", vols
    )
    assert sd_vid == "public:1A2B-3C4D"
    assert sd_vfp == "public:1A2B-3C4D"
    assert sd_mnt == "/storage/1A2B-3C4D"
    assert sd_scope == "Backups"


def test_android_readiness_eacces_vs_enoent_and_cache_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_adb = tmp_path / "adb.exe"
    fake_adb.write_bytes(b"")
    fake_bin = tmp_path / "atlas_android"
    fake_bin.write_bytes(b"")
    caches_dir = tmp_path / "caches"

    node = {"node_id": "n-mob", "display_name": "Phone"}
    roots = [
        {"root_id": "r-dcim", "root_path": "/sdcard/DCIM", "is_enabled": 1},
        {"root_id": "r-priv", "root_path": "/sdcard/Restricted", "is_enabled": 1},
        {"root_id": "r-miss", "root_path": "/sdcard/Missing", "is_enabled": 1},
    ]
    conn_obj = AndroidAdbConnector(
        node, roots, adb_path=fake_adb, binary_path=fake_bin, caches_dir=caches_dir
    )

    calls: list[list[str]] = []

    def fake_run(adb, args, serial=None, timeout=120):
        calls.append(args)
        cp = MagicMock()
        cp.returncode = 0
        cp.stdout = ""
        cp.stderr = ""
        if args == ["devices"]:
            cp.stdout = "List of devices attached\n192.168.1.50:5555\tdevice\n"
        elif args == ["shell", "getprop", "ro.serialno"]:
            cp.stdout = "R5CT12345XY\n"
        elif args == ["shell", "sm", "list-volumes"]:
            cp.stdout = "emulated;0 mounted null\n"
        elif args == ["shell", "dumpsys", "window", "policy"]:
            cp.stdout = "isStatusBarKeyguard=false\n"
        elif args[:2] == ["shell", "df"]:
            cp.stdout = "Filesystem 1K-blocks Used Available Use% Mounted on\n/dev/fuse 1000 400 600 40% /storage/emulated/0\n"
        elif args[:1] == ["shell"] and args[1].startswith("realpath "):
            raw_p = args[1].split(" ", 1)[1].strip("'\"")
            cp.stdout = normalize_android_path(raw_p) + "\n"
        elif args[:1] == ["shell"] and args[1].startswith("ls -1 "):
            if "Restricted" in args[1]:
                cp.returncode = 1
                cp.stderr = "ls: /storage/emulated/0/Restricted: Permission denied"
            elif "Missing" in args[1]:
                cp.returncode = 1
                cp.stderr = "ls: /storage/emulated/0/Missing: No such file or directory"
            else:
                cp.stdout = "Camera\n"
        elif args[:1] == ["shell"] and "--help" in args[1]:
            cp.stdout = "Usage: atlas_android --root <dir> --out <snap> --node-id <id> --root-id <id> --origin-id <id> --cache <path>\n"
        elif args[:1] == ["pull"] and args[1].endswith(".jsonl"):
            Path(args[2]).write_text('{"k":"r-dcim|DCIM/a.jpg","s":10,"m":1,"h256":"a","md5":"b","crc":"c"}\n', encoding="utf-8")
        elif args[:1] == ["pull"] and args[1].endswith(".0"):
            hdr = {
                "type": "header",
                "schema_version": 1,
                "node_id": "n-mob",
                "roots_checked": [{"root_id": "r-dcim", "path": "/storage/emulated/0/DCIM", "volume_id": "fs:1", "reachable": True}],
            }
            ent = {
                "type": "entry",
                "root_id": "r-dcim",
                "remote_id": "",
                "parent_dir": "Camera",  # deliberately root-relative to test normalization
                "filename": "a.jpg",
                "ext": ".jpg",
                "kind": "BINARY",
                "byte_size": 10,
                "sha256": "a" * 64,
                "md5": "b" * 32,
                "crc32": "12345678",
                "mtime_utc": "2026-12-22T00:00:00Z",
                "captured_utc": "2026-12-22T00:00:00Z",
                "is_trashed": False,
                "meta_json": {},
            }
            Path(args[2]).write_bytes(
                gzip.compress((json.dumps(hdr) + "\n" + json.dumps(ent) + "\n").encode("utf-8"))
            )
        return cp

    monkeypatch.setattr(conn_obj, "_run_adb", fake_run)

    rep = conn_obj.check_readiness()
    assert rep["origin_id"] == "R5CT12345XY"
    assert rep["status"] == "PARTIAL"
    by_rid = {r["root_id"]: r for r in rep["roots"]}
    assert by_rid["r-dcim"]["reachable"] is True
    assert by_rid["r-dcim"]["volume_fingerprint"] == "emulated;0:R5CT12345XY"
    assert by_rid["r-priv"]["error_code"] == "EACCES"
    assert by_rid["r-miss"]["error_code"] == "ENOENT"

    # Seed existing laptop cache so push before scan is verified
    caches_dir.mkdir(parents=True, exist_ok=True)
    cached_file = caches_dir / "emulated_0.jsonl"
    cached_file.write_text('{"k":"old"}\n', encoding="utf-8")

    snap = conn_obj.scan_to_snapshot(tmp_path / "mob.jsonl.gz", target_root_id="r-dcim")
    assert any(a[:2] == ["push", str(cached_file)] for a in calls)
    assert cached_file.read_text(encoding="utf-8").startswith('{"k":"r-dcim|')
    hdr, entries = _read_snap(snap)
    assert hdr["origin_id"] == "R5CT12345XY"
    assert len(hdr["roots_checked"]) == 1
    assert hdr["roots_checked"][0]["volume_fingerprint"] == "emulated;0:R5CT12345XY"
    assert entries[0]["parent_dir"] == "DCIM/Camera"


# ---------------------------------------------------------------------------
# Google Drive Hardening Tests (permissionId, SHORTCUT, incremental vs full)
# ---------------------------------------------------------------------------


def test_gdrive_permission_id_shortcut_and_incremental_sync(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "gd.db")
    try:
        node = create_node(
            conn,
            "My Drive",
            "CONTROLLABLE",
            "GDRIVE",
            canonical_origin_id="drive-perm-999",
        )
        root = create_scan_root(conn, node["node_id"], "My Drive")

        service = MagicMock()
        service.about().get().execute.return_value = {
            "user": {"permissionId": "drive-perm-999", "emailAddress": "me@example.com"},
            "storageQuota": {"limit": "1000", "usage": "200"},
        }
        service.files().get().execute.return_value = {"id": "root-id"}
        service.files().list().execute.return_value = {
            "files": [
                {
                    "id": "f1",
                    "name": "keep.pdf",
                    "mimeType": "application/pdf",
                    "parents": ["root-id"],
                    "size": "500",
                    "sha256Checksum": "1" * 64,
                },
                {
                    "id": "f2",
                    "name": "delete_me.pdf",
                    "mimeType": "application/pdf",
                    "parents": ["root-id"],
                    "size": "600",
                    "sha256Checksum": "2" * 64,
                },
                {
                    "id": "sc1",
                    "name": "Shortcut to keep",
                    "mimeType": "application/vnd.google-apps.shortcut",
                    "parents": ["root-id"],
                    "shortcutDetails": {"targetId": "f1", "targetMimeType": "application/pdf"},
                },
            ]
        }
        service.changes().getStartPageToken().execute.return_value = {"startPageToken": "100"}

        gd = GDriveConnector(
            node,
            [root],
            service=service,
            on_cursor_update=lambda rid, cur: conn.execute(
                "UPDATE scan_roots SET sync_cursor = ? WHERE root_id = ?", (cur, rid)
            ),
        )
        snap_full = gd.scan_to_snapshot(tmp_path / "gd_full.jsonl.gz", full_reconcile=True)
        conn.commit()
        hdr_full, entries_full = _read_snap(snap_full)
        assert hdr_full["origin_id"] == "drive-perm-999"
        assert hdr_full["sync_mode"] == "full"
        by_name = {e["filename"]: e for e in entries_full}
        assert by_name["Shortcut to keep"]["kind"] == "SHORTCUT"

        ingest_snapshot(conn, snap_full, node_id=node["node_id"])
        assert len(list_instances(conn, state="PRESENT")) == 3
        assert {b["kind"] for b in list_blobs(conn)} == {"BINARY", "SHORTCUT"}

        # Incremental sync: f2 removed, f3 added, f1 & sc1 untouched
        updated_root = conn.execute("SELECT * FROM scan_roots WHERE root_id = ?", (root["root_id"],)).fetchone()
        gd_inc = GDriveConnector(
            node,
            [dict(updated_root)],
            service=service,
            on_cursor_update=lambda rid, cur: conn.execute(
                "UPDATE scan_roots SET sync_cursor = ? WHERE root_id = ?", (cur, rid)
            ),
        )
        service.changes().list().execute.return_value = {
            "newStartPageToken": "105",
            "changes": [
                {"fileId": "f2", "removed": True},
                {
                    "fileId": "f3",
                    "removed": False,
                    "file": {
                        "id": "f3",
                        "name": "added.pdf",
                        "mimeType": "application/pdf",
                        "parents": ["root-id"],
                        "size": "700",
                        "sha256Checksum": "3" * 64,
                    },
                },
            ],
        }
        snap_inc = gd_inc.scan_to_snapshot(tmp_path / "gd_inc.jsonl.gz")
        conn.commit()
        hdr_inc, _ = _read_snap(snap_inc)
        assert hdr_inc["sync_mode"] == "incremental"
        assert hdr_inc["new_cursor"] == "105"

        res_inc = ingest_snapshot(conn, snap_inc, node_id=node["node_id"])
        assert res_inc.seen_events == 1
        assert res_inc.gone_events == 1
        present_names = {i["filename"] for i in list_instances(conn, state="PRESENT")}
        gone_names = {i["filename"] for i in list_instances(conn, state="GONE")}
        assert present_names == {"keep.pdf", "Shortcut to keep", "added.pdf"}
        assert gone_names == {"delete_me.pdf"}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Per-Root Sync API & CLI Test
# ---------------------------------------------------------------------------


def test_per_root_sync_cli_and_connector(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dir_a = tmp_path / "vol" / "Photos"
    dir_b = tmp_path / "vol" / "Docs"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    (dir_a / "p.jpg").write_bytes(b"photo-bytes")
    (dir_b / "d.txt").write_bytes(b"doc-bytes")
    (tmp_path / "vol" / ".atlas_volume.json").write_text(
        json.dumps({"volume_uuid": "cli-vol-uuid"}), encoding="utf-8"
    )

    db_file = tmp_path / "cli.db"
    assert cli_sync.main(
        ["--db", str(db_file), "add-node", "--name", "PC", "--class", "CONTROLLABLE", "--connector", "LOCAL_FS"]
    ) == 0
    capsys.readouterr()

    assert cli_sync.main(["--db", str(db_file), "add-root", "--node", "PC", "--path", str(dir_a)]) == 0
    root_a = json.loads(capsys.readouterr().out)
    assert cli_sync.main(["--db", str(db_file), "add-root", "--node", "PC", "--path", str(dir_b)]) == 0
    root_b = json.loads(capsys.readouterr().out)

    # Full node sync indexes both roots
    assert cli_sync.main(["--db", str(db_file), "sync", "PC", "--out", str(tmp_path / "all.jsonl.gz")]) == 0
    res_all = json.loads(capsys.readouterr().out)
    assert res_all["target_root_id"] is None
    assert res_all["files_seen"] == 2

    # Targeted per-root sync by path updates only Photos and leaves Docs PRESENT
    assert cli_sync.main(
        ["--db", str(db_file), "sync", "PC", "--root", str(dir_a), "--out", str(tmp_path / "only_a.jsonl.gz")]
    ) == 0
    res_a = json.loads(capsys.readouterr().out)
    assert res_a["target_root_id"] == root_a["root_id"]
    assert res_a["files_seen"] == 1
    assert res_a["gone_events"] == 0

    conn = init_db(db_file)
    try:
        present = {i["filename"] for i in list_instances(conn, state="PRESENT")}
        assert present == {"p.jpg", "d.txt"}
    finally:
        conn.close()

    # LocalFsConnector raises ValueError for unknown root_id
    lc = LocalFsConnector({"node_id": "x", "display_name": "X"}, [root_a, root_b])
    with pytest.raises(ValueError, match="not found"):
        lc.select_enabled_roots("nonexistent-root-id")
