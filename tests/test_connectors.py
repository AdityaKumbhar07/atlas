"""Tests for Milestone 1.3 binaries & Milestone 1.4 connectors + cli_sync."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import sqlite3
import struct
import subprocess
import sys
import zipfile
import zlib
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
    LanAgentConnector,
    LocalFsConnector,
)
from master_py.db import create_node, create_scan_root, get_scan_root, init_db, list_blobs, list_instances
from master_py.engine import ingest_snapshot

BIN_WIN7 = REPO_ROOT / "bin" / "atlas_win7.exe"
BIN_WIN11 = REPO_ROOT / "bin" / "atlas_win11.exe"


def _make_sample_tree(root: Path) -> dict[str, bytes]:
    root.mkdir(parents=True, exist_ok=True)
    files = {
        "photos/holiday.jpg": b"fake-jpeg-bytes-" * 20,
        "docs/notes.docx": b"fake-docx-bytes-" * 10,
        "misc/readme.txt": b"plain-text-content",
        "misc/empty.bin": b"",
    }
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    # Excluded junk files/dirs
    (root / ".git").mkdir(exist_ok=True)
    (root / ".git" / "config").write_text("x", encoding="utf-8")
    (root / "node_modules").mkdir(exist_ok=True)
    (root / "node_modules" / "pkg.js").write_text("x", encoding="utf-8")
    (root / "$RECYCLE.BIN").mkdir(exist_ok=True)
    (root / "$RECYCLE.BIN" / "junk.dat").write_text("x", encoding="utf-8")
    (root / "temp.tmp").write_text("x", encoding="utf-8")
    (root / "Thumbs.db").write_text("x", encoding="utf-8")
    return files


def _read_snap(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    raw = gzip.decompress(path.read_bytes()).decode("utf-8")
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    return json.loads(lines[0]), [json.loads(ln) for ln in lines[1:]]


@pytest.mark.skipif(not BIN_WIN7.is_file(), reason="atlas_win7.exe not built")
def test_atlas_win7_offline_scan_cache_and_exclusions(tmp_path: Path) -> None:
    scan_dir = tmp_path / "archive"
    expected = _make_sample_tree(scan_dir)
    cache_file = tmp_path / "win7.cache.jsonl"
    cfg_file = tmp_path / "profile.json"
    snap1 = tmp_path / "snap1.jsonl.gz"
    snap2 = tmp_path / "snap2.jsonl.gz"

    cfg_file.write_text(
        json.dumps(
            {
                "node_id": "11111111-1111-4111-8111-111111111111",
                "cache_path": str(cache_file),
                "roots": [{"root_id": "22222222-2222-4222-8222-222222222222", "path": str(scan_dir)}],
            }
        ),
        encoding="utf-8",
    )

    r1 = subprocess.run(
        [str(BIN_WIN7), "--offline-scan", "--config", str(cfg_file), "--out", str(snap1)],
        capture_output=True, text=True, check=True,
    )
    st1 = json.loads(r1.stdout.strip().splitlines()[-1])
    assert st1["state"] == "done"
    assert st1["files_seen"] == 4
    assert st1["files_hashed"] == 3
    assert st1["empty_files"] == 1
    assert st1["cache_hits"] == 0
    assert cache_file.is_file()

    # Run 2 must hit 100% cache for non-empty files
    r2 = subprocess.run(
        [str(BIN_WIN7), "--offline-scan", "--config", str(cfg_file), "--out", str(snap2)],
        capture_output=True, text=True, check=True,
    )
    st2 = json.loads(r2.stdout.strip().splitlines()[-1])
    assert st2["cache_hits"] == 3
    assert st2["files_hashed"] == 0

    hdr, entries = _read_snap(snap1)
    assert hdr["node_id"] == "11111111-1111-4111-8111-111111111111"
    scope = hdr["roots_checked"][0].get("scope_rel_dir", "").strip("/")
    prefix = f"{scope}/" if scope else ""
    by_rel = {}
    for e in entries:
        full_rel = f"{e['parent_dir']}/{e['filename']}".lstrip("/")
        if prefix and full_rel.startswith(prefix):
            full_rel = full_rel[len(prefix):]
        by_rel[full_rel] = e
    assert set(by_rel) == set(expected)

    jpg = by_rel["photos/holiday.jpg"]
    assert jpg["tier"] == 1
    assert jpg["sha256"] == hashlib.sha256(expected["photos/holiday.jpg"]).hexdigest()
    assert jpg["md5"] == hashlib.md5(expected["photos/holiday.jpg"]).hexdigest()
    assert jpg["crc32"] == f"{zlib.crc32(expected['photos/holiday.jpg']) & 0xFFFFFFFF:08x}"
    assert by_rel["docs/notes.docx"]["tier"] == 2
    assert by_rel["misc/readme.txt"]["tier"] == 3
    assert by_rel["misc/empty.bin"]["kind"] == "EMPTY"


@pytest.mark.skipif(not BIN_WIN11.is_file(), reason="atlas_win11.exe not built")
def test_local_fs_connector_end_to_end(tmp_path: Path) -> None:
    scan_dir = tmp_path / "local_data"
    _make_sample_tree(scan_dir)
    conn = init_db(tmp_path / "db.sqlite")
    try:
        node = create_node(conn, "Local Node", "CONTROLLABLE", "LOCAL_FS")
        root = create_scan_root(conn, node["node_id"], str(scan_dir))
        connector = LocalFsConnector(
            node, [root], binary_path=BIN_WIN11, profiles_dir=tmp_path / "profiles"
        )
        ready = connector.check_readiness()
        assert ready["ready"] is True
        snap = connector.scan_to_snapshot(tmp_path / "local.jsonl.gz")
        res = ingest_snapshot(conn, snap, node_id=node["node_id"])
        assert res.status == "COMPLETED"
        assert res.files_seen == 4
        assert len(list_blobs(conn)) == 4
    finally:
        conn.close()


def test_lan_agent_connector_mock_http(tmp_path: Path) -> None:
    snap_bytes = gzip.compress(
        (
            json.dumps({"type": "header", "schema_version": 1, "node_id": "n1", "roots_checked": []})
            + "\n"
        ).encode("utf-8")
    )
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("X-Atlas-Token") == "secret-tok"
        calls.append(f"{req.method} {req.url.path}")
        if req.url.path == "/ready":
            return httpx.Response(
                200,
                json={
                    "node_id": "n1",
                    "state": "idle",
                    "nics": [{"name": "Eth0", "type": "Ethernet", "up": True, "tx_bps": 100_000_000}],
                    "roots": [],
                },
            )
        if req.url.path == "/scan/start":
            return httpx.Response(202, json={"status": "started"})
        if req.url.path == "/scan/status":
            return httpx.Response(200, json={"state": "done", "snapshot_ready": True})
        if req.url.path == "/scan/snapshot":
            return httpx.Response(200, content=snap_bytes, headers={"Content-Type": "application/gzip"})
        return httpx.Response(404)

    node = {"node_id": "n1", "display_name": "Remote Node"}
    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        connector = LanAgentConnector(
            node,
            [],
            config={"base_url": "http://192.168.50.2:7420", "token": "secret-tok"},
            client=client,
            poll_interval_s=0.0,
        )
        ready = connector.check_readiness()
        assert ready["ready"] is True
        assert ready["link_speed"] == "100 Mbps"
        out = connector.scan_to_snapshot(tmp_path / "lan.jsonl.gz")
        assert out.read_bytes() == snap_bytes
        assert "POST /scan/start" in calls
        assert "GET /scan/snapshot" in calls
    finally:
        client.close()


def test_gdrive_connector_mocked_and_cursor_saved(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "gdrive.db")
    try:
        node = create_node(conn, "Drive Account", "CONTROLLABLE", "GDRIVE")
        root = create_scan_root(conn, node["node_id"], "My Drive")

        service = MagicMock()
        service.about().get().execute.return_value = {
            "user": {"emailAddress": "test@example.com"},
            "storageQuota": {"limit": "15000000000", "usage": "5000000000"},
        }
        service.files().get().execute.return_value = {"id": "root-id"}
        service.files().list().execute.return_value = {
            "files": [
                {"id": "folder-1", "name": "Taxes", "mimeType": "application/vnd.google-apps.folder", "parents": ["root-id"]},
                {
                    "id": "file-1",
                    "name": "2026.pdf",
                    "mimeType": "application/pdf",
                    "parents": ["folder-1"],
                    "size": "1234",
                    "sha256Checksum": "a" * 64,
                    "md5Checksum": "b" * 32,
                    "modifiedTime": "2026-12-01T00:00:00Z",
                },
                {
                    "id": "doc-1",
                    "name": "Summary",
                    "mimeType": "application/vnd.google-apps.document",
                    "parents": ["folder-1"],
                    "modifiedTime": "2026-12-02T00:00:00Z",
                },
            ]
        }
        service.changes().getStartPageToken().execute.return_value = {"startPageToken": "98765"}

        connector = GDriveConnector(
            node,
            [root],
            service=service,
            on_cursor_update=lambda rid, cur: conn.execute(
                "UPDATE scan_roots SET sync_cursor = ? WHERE root_id = ?", (cur, rid)
            ),
        )
        assert connector.check_readiness()["ready"] is True
        snap = connector.scan_to_snapshot(tmp_path / "drive.jsonl.gz")
        conn.commit()
        assert connector.last_sync_cursor == "98765"
        assert get_scan_root(conn, root["root_id"])["sync_cursor"] == "98765"

        res = ingest_snapshot(conn, snap, node_id=node["node_id"])
        assert res.files_seen == 2
        kinds = {b["kind"] for b in list_blobs(conn)}
        assert kinds == {"BINARY", "CLOUD_NATIVE"}
        insts = {i["filename"]: i for i in list_instances(conn, state="PRESENT")}
        assert insts["2026.pdf"]["parent_dir"] == "Taxes"
        assert insts["2026.pdf"]["remote_id"] == "file-1"
    finally:
        conn.close()


def test_gphotos_takeout_range_parser(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("Takeout/2025/photo.jpg", b"jpeg-data-123456")
        zf.writestr("Takeout/Album/photo.jpg", b"jpeg-data-123456")
        zf.writestr("Takeout/2025/photo.jpg.json", b'{"title":"photo.jpg"}')
    zip_bytes = buf.getvalue()

    def handler(req: httpx.Request) -> httpx.Response:
        if "alt=media" not in str(req.url):
            return httpx.Response(200, json={"id": "zip-1", "name": "takeout.zip", "size": str(len(zip_bytes))})
        rng = req.headers["Range"].removeprefix("bytes=")
        start_s, end_s = rng.split("-")
        start, end = int(start_s), int(end_s)
        return httpx.Response(206, content=zip_bytes[start : end + 1])

    conn = init_db(tmp_path / "takeout.db")
    try:
        node = create_node(conn, "Takeout Account", "SNAPSHOT_ONLY", "GPHOTOS_TAKEOUT")
        root = create_scan_root(conn, node["node_id"], "zip-1")
        client = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            connector = GPhotosTakeoutConnector(node, [root], client=client)
            snap = connector.scan_to_snapshot(tmp_path / "takeout.jsonl.gz")
        finally:
            client.close()

        res = ingest_snapshot(conn, snap, node_id=node["node_id"])
        assert res.entries_collapsed == 1
        assert res.files_seen == 1
        blobs = list_blobs(conn)
        assert len(blobs) == 1
        assert blobs[0]["sha256"] is None
        assert blobs[0]["crc32"] == f"{zlib.crc32(b'jpeg-data-123456') & 0xFFFFFFFF:08x}"
    finally:
        conn.close()


def test_android_adb_helpers_and_cli_sync(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    adb = AndroidAdbConnector({"node_id": "m1", "display_name": "Phone"}, [])
    assert adb.check_readiness()["status"] == "offline" or isinstance(adb.check_readiness()["ready"], bool)

    db_file = tmp_path / "cli_atlas.db"
    assert cli_sync.main(
        ["--db", str(db_file), "add-node", "--name", "Alpha", "--class", "CONTROLLABLE", "--connector", "LOCAL_FS"]
    ) == 0
    node_data = json.loads(capsys.readouterr().out)

    assert cli_sync.main(
        ["--db", str(db_file), "add-root", "--node", "Alpha", "--path", str(tmp_path)]
    ) == 0
    root_data = json.loads(capsys.readouterr().out)

    snap = tmp_path / "manual.jsonl.gz"
    header = {
        "type": "header",
        "schema_version": 1,
        "node_id": node_data["node_id"],
        "roots_checked": [{"root_id": root_data["root_id"], "path": str(tmp_path), "volume_id": "V1", "reachable": True}],
    }
    entry = {
        "type": "entry",
        "root_id": root_data["root_id"],
        "remote_id": "",
        "parent_dir": "",
        "filename": "hello.txt",
        "ext": ".txt",
        "kind": "BINARY",
        "tier": 3,
        "byte_size": 5,
        "sha256": "1" * 64,
        "md5": "2" * 32,
        "crc32": "33333333",
        "mtime_utc": "2026-12-21T00:00:00Z",
        "captured_utc": "2026-12-21T00:00:00Z",
        "is_trashed": False,
        "meta_json": {},
    }
    snap.write_bytes(gzip.compress((json.dumps(header) + "\n" + json.dumps(entry) + "\n").encode("utf-8")))

    assert cli_sync.main(["--db", str(db_file), "import", "Alpha", str(snap)]) == 0
    imp = json.loads(capsys.readouterr().out)
    assert imp["status"] == "COMPLETED"
    assert imp["files_seen"] == 1


def test_android_adb_step0_binary_compat_rewrites_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_adb = tmp_path / "adb.exe"
    fake_adb.write_bytes(b"")
    fake_bin = tmp_path / "atlas_android"
    fake_bin.write_bytes(b"")

    node = {"node_id": "node-db-uuid", "display_name": "Phone"}
    root = {"root_id": "root-db-uuid", "root_path": "/sdcard/Download", "volume_id": "", "is_enabled": 1}
    conn_obj = AndroidAdbConnector(node, [root], adb_path=fake_adb, binary_path=fake_bin)

    shell_cmds: list[str] = []

    def fake_run(adb, args, serial=None, timeout=120):
        cp = MagicMock()
        cp.returncode = 0
        cp.stderr = ""
        cp.stdout = ""
        if args == ["devices"]:
            cp.stdout = "List of devices attached\nSER123\tdevice\n"
        elif args[:1] == ["shell"] and "--help" in args[1]:
            # Step 0 binary usage output: only --root and --out
            cp.stdout = "Usage: atlas_android --root <dir> --out <snapshot.jsonl.gz>\n"
        elif args[:1] == ["shell"] and "--root" in args[1]:
            shell_cmds.append(args[1])
            assert "--node-id" not in args[1]
            assert "--root-id" not in args[1]
            assert "--cache" not in args[1]
        elif args[:1] == ["pull"]:
            dst = Path(args[2])
            hdr = {
                "type": "header",
                "schema_version": 1,
                "node_id": "random-step0-node",
                "roots_checked": [{"root_id": "random-step0-root", "path": "/sdcard/Download", "volume_id": "fs:1", "reachable": True, "free_bytes": 1024}],
            }
            ent = {
                "type": "entry",
                "root_id": "random-step0-root",
                "remote_id": "",
                "parent_dir": "",
                "filename": "pic.jpg",
                "ext": ".jpg",
                "kind": "BINARY",
                "tier": 1,
                "byte_size": 10,
                "sha256": "a" * 64,
                "md5": "b" * 32,
                "crc32": "12345678",
                "mtime_utc": "2026-12-21T00:00:00Z",
                "captured_utc": "2026-12-21T00:00:00Z",
                "is_trashed": False,
                "meta_json": {},
            }
            dst.write_bytes(gzip.compress((json.dumps(hdr) + "\n" + json.dumps(ent) + "\n").encode("utf-8")))
        return cp

    monkeypatch.setattr(conn_obj, "_run_adb", fake_run)
    snap_out = conn_obj.scan_to_snapshot(tmp_path / "phone.jsonl.gz")
    assert len(shell_cmds) == 1
    hdr, entries = _read_snap(snap_out)
    assert hdr["node_id"] == "node-db-uuid"
    assert hdr["roots_checked"][0]["root_id"] == "root-db-uuid"
    assert entries[0]["root_id"] == "root-db-uuid"


def test_local_fs_no_roots_reports_offline_and_refuses_sync(tmp_path: Path) -> None:
    node = {"node_id": "n-empty", "display_name": "Empty Local"}
    connector = LocalFsConnector(node, [], binary_path=BIN_WIN11)
    ready = connector.check_readiness()
    assert ready["ready"] is False
    assert ready["status"] == "offline"
    with pytest.raises(ValueError, match="No scan roots"):
        connector.scan_to_snapshot(tmp_path / "unused.jsonl.gz")

