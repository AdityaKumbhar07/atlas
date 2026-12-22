"""Project Atlas multi-silo connectors package."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from master_py.connectors.android_adb import AndroidAdbConnector
from master_py.connectors.base import BaseConnector, validate_root_for_connector
from master_py.connectors.gdrive import GDriveConnector
from master_py.connectors.gphotos_takeout import (
    GPhotosTakeoutConnector,
    get_indexed_takeout_years,
)
from master_py.connectors.lan_agent import LanAgentConnector
from master_py.connectors.local_fs import LocalFsConnector
from master_py.db.repository import list_scan_roots, update_scan_root


def build_connector(
    conn: sqlite3.Connection, node: dict[str, Any]
) -> BaseConnector:
    """Instantiate the appropriate connector for a registered DB node row."""
    roots = list_scan_roots(conn, node_id=node["node_id"])
    raw_cfg = node.get("config_json")
    cfg: dict[str, Any] = json.loads(raw_cfg) if raw_cfg else {}
    ctype = node["connector_type"]

    if ctype == "LOCAL_FS":
        return LocalFsConnector(node, roots, config=cfg)
    if ctype == "LAN_AGENT":
        return LanAgentConnector(node, roots, config=cfg)
    if ctype == "ANDROID_ADB":
        return AndroidAdbConnector(node, roots, config=cfg)
    if ctype == "GDRIVE":
        return GDriveConnector(
            node,
            roots,
            config=cfg,
            on_cursor_update=lambda rid, cursor: update_scan_root(
                conn, rid, sync_cursor=cursor
            ),
        )
    if ctype == "GPHOTOS_TAKEOUT":
        prev_years = get_indexed_takeout_years(conn, node["node_id"])
        return GPhotosTakeoutConnector(
            node, roots, config=cfg, previous_years=prev_years
        )
    raise ValueError(f"Unsupported connector_type: {ctype!r}")


__all__ = [
    "AndroidAdbConnector",
    "BaseConnector",
    "GDriveConnector",
    "GPhotosTakeoutConnector",
    "LanAgentConnector",
    "LocalFsConnector",
    "build_connector",
    "validate_root_for_connector",
]
