"""CLI tool to register nodes/roots, check readiness, sync, and import snapshots."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from master_py.connectors import (
    GDriveConnector,
    GPhotosTakeoutConnector,
    build_connector,
)
from master_py.db import (
    create_node,
    create_scan_root,
    get_node,
    get_or_create_storage_volume,
    init_db,
    list_nodes,
    list_scan_roots,
    normalize_rel_dir,
)
from master_py.engine import ingest_snapshot

DEFAULT_SNAPSHOTS_DIR = REPO_ROOT / "data" / "snapshots"


def _resolve_node(conn: sqlite3.Connection, ref: str) -> dict[str, Any]:
    by_id = get_node(conn, ref)
    if by_id is not None:
        return by_id
    matches = [n for n in list_nodes(conn) if n["display_name"].lower() == ref.lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous node name {ref!r}; pass node_id instead.")
    raise ValueError(f"Node not found: {ref!r}")


def cmd_add_node(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    cfg_json = args.config
    if cfg_json is not None:
        json.loads(cfg_json)  # validate JSON early
    node = create_node(
        conn,
        args.name,
        args.node_class,
        args.connector,
        config_json=cfg_json,
    )
    print(json.dumps(node, indent=2))
    return 0


def cmd_add_root(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    node = _resolve_node(conn, args.node)
    vol_id = args.volume_id
    if vol_id:
        vol = get_or_create_storage_volume(
            conn, vol_id, volume_id=vol_id, last_host_node_id=node["node_id"]
        )
        vol_id = vol["volume_id"]
    root = create_scan_root(
        conn,
        node["node_id"],
        args.path,
        volume_id=vol_id,
    )
    print(json.dumps(root, indent=2))
    return 0


def cmd_list_nodes(conn: sqlite3.Connection, _args: argparse.Namespace) -> int:
    rows = []
    for n in list_nodes(conn):
        roots = list_scan_roots(conn, node_id=n["node_id"])
        rows.append({**n, "roots": roots})
    print(json.dumps(rows, indent=2))
    return 0


def cmd_ready(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    nodes = [_resolve_node(conn, args.node)] if args.node else list_nodes(conn)
    reports = []
    for n in nodes:
        connector = build_connector(conn, n)
        rep = connector.check_readiness()
        rep["display_name"] = n["display_name"]
        rep["connector_type"] = n["connector_type"]
        reports.append(rep)
    print(json.dumps(reports, indent=2))
    return 0


def _resolve_root(
    conn: sqlite3.Connection, node_id: str, ref: str
) -> dict[str, Any]:
    roots = list_scan_roots(conn, node_id=node_id)
    for r in roots:
        if r["root_id"] == ref:
            return r
    ref_norm_path = ref.replace("\\", "/").rstrip("/").lower()
    ref_rel = normalize_rel_dir(ref).lower()
    matches = [
        r
        for r in roots
        if r["root_path"].replace("\\", "/").rstrip("/").lower() == ref_norm_path
        or (ref_rel and normalize_rel_dir(r.get("scope_rel_dir")).lower() == ref_rel)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous root reference {ref!r}; pass root_id instead.")
    raise ValueError(f"Scan root not found on node {node_id!r}: {ref!r}")


def cmd_sync(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    node = _resolve_node(conn, args.node_name)
    connector = build_connector(conn, node)
    target_root_id: str | None = None
    if getattr(args, "root", None):
        target_root = _resolve_root(conn, node["node_id"], args.root)
        target_root_id = target_root["root_id"]

    suffix = f".{target_root_id}" if target_root_id else ""
    out_path = (
        Path(args.out)
        if args.out
        else DEFAULT_SNAPSHOTS_DIR / f"{node['node_id']}{suffix}.latest.jsonl.gz"
    )

    if isinstance(connector, GDriveConnector):
        snap_path = connector.scan_to_snapshot(
            out_path,
            target_root_id=target_root_id,
            full_reconcile=bool(getattr(args, "full_reconcile", False)),
        )
    elif isinstance(connector, GPhotosTakeoutConnector):
        snap_path = connector.scan_to_snapshot(
            out_path,
            target_root_id=target_root_id,
            confirm_partial_year=bool(getattr(args, "confirm_partial_year", False)),
        )
    else:
        snap_path = connector.scan_to_snapshot(
            out_path, target_root_id=target_root_id
        )

    result = ingest_snapshot(conn, snap_path, node_id=node["node_id"])
    print(
        json.dumps(
            {
                "node_id": result.node_id,
                "display_name": node["display_name"],
                "target_root_id": target_root_id,
                "snapshot_path": str(snap_path),
                "run_id": result.run_id,
                "status": result.status,
                "files_seen": result.files_seen,
                "bytes_scanned": result.bytes_scanned,
                "seen_events": result.seen_events,
                "gone_events": result.gone_events,
                "zero_copies_events": result.zero_copies_events,
                "takeout_upgrades": result.takeout_upgrades,
                "entries_collapsed": result.entries_collapsed,
            },
            indent=2,
        )
    )
    return 0


def cmd_import(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    node = _resolve_node(conn, args.node_name)
    snap_path = Path(args.file)
    if not snap_path.is_file():
        raise FileNotFoundError(f"Snapshot file not found: {snap_path}")
    result = ingest_snapshot(conn, snap_path, node_id=node["node_id"])
    print(
        json.dumps(
            {
                "node_id": result.node_id,
                "display_name": node["display_name"],
                "snapshot_path": str(snap_path),
                "run_id": result.run_id,
                "status": result.status,
                "files_seen": result.files_seen,
                "bytes_scanned": result.bytes_scanned,
                "seen_events": result.seen_events,
                "gone_events": result.gone_events,
                "zero_copies_events": result.zero_copies_events,
                "takeout_upgrades": result.takeout_upgrades,
                "entries_collapsed": result.entries_collapsed,
            },
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Project Atlas multi-silo sync & registration CLI."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Optional override path to atlas.db.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add-node", help="Register a new node.")
    p_add.add_argument("--name", required=True)
    p_add.add_argument(
        "--class",
        dest="node_class",
        required=True,
        choices=["CONTROLLABLE", "SNAPSHOT_ONLY"],
    )
    p_add.add_argument(
        "--connector",
        required=True,
        choices=["LOCAL_FS", "LAN_AGENT", "ANDROID_ADB", "GDRIVE", "GPHOTOS_TAKEOUT"],
    )
    p_add.add_argument("--config", default=None, help="JSON config string.")

    p_root = sub.add_parser("add-root", help="Register a whitelisted scan root.")
    p_root.add_argument("--node", required=True, help="Node display_name or node_id.")
    p_root.add_argument("--path", required=True)
    p_root.add_argument("--volume-id", default=None)

    sub.add_parser("list-nodes", help="List registered nodes and roots.")

    p_ready = sub.add_parser("ready", help="Check readiness of all or one node.")
    p_ready.add_argument("--node", default=None)

    p_sync = sub.add_parser("sync", help="Scan a node (or one root) and ingest its snapshot.")
    p_sync.add_argument("node_name")
    p_sync.add_argument(
        "--root",
        default=None,
        help="Optional root_id, root_path, or scope_rel_dir for targeted per-root sync.",
    )
    p_sync.add_argument(
        "--full-reconcile",
        action="store_true",
        help="Force full Google Drive reconcile instead of incremental changes.list.",
    )
    p_sync.add_argument(
        "--confirm-partial-year",
        action="store_true",
        help="Allow importing a partial-year Google Photos Takeout export.",
    )
    p_sync.add_argument("--out", default=None)

    p_imp = sub.add_parser(
        "import", help="Import an offline .jsonl.gz snapshot into atlas.db."
    )
    p_imp.add_argument("node_name")
    p_imp.add_argument("file")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    conn = init_db(args.db)
    try:
        dispatch = {
            "add-node": cmd_add_node,
            "add-root": cmd_add_root,
            "list-nodes": cmd_list_nodes,
            "ready": cmd_ready,
            "sync": cmd_sync,
            "import": cmd_import,
        }
        return dispatch[args.command](conn, args)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
