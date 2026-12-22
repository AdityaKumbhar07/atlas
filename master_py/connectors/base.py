"""Abstract base connector contract for Project Atlas spokes."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
import re
from typing import Any

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:([\\/]|$)")
_UNC_PATH_RE = re.compile(r"^\\\\[^\\]+\\[^\\]+")


def validate_root_for_connector(connector_type: str, root_path: str) -> str | None:
    """Validate that ``root_path`` belongs exclusively to ``connector_type``.

    Returns ``None`` if valid, or a human-readable error message if rejected.
    """
    p = str(root_path or "").strip()
    if not p:
        return "Root path cannot be empty."

    low = p.lower()
    is_win = bool(_WIN_DRIVE_RE.match(p) or _UNC_PATH_RE.match(p))
    is_android = (
        low == "/sdcard"
        or low.startswith("/sdcard/")
        or low.startswith("/storage/")
        or low.startswith("/mnt/")
    )
    is_my_drive = low == "my drive"

    if connector_type == "LOCAL_FS":
        if is_android:
            return "Android paths (/sdcard, /storage) cannot be attached to a LOCAL_FS node."
        if is_my_drive:
            return "'My Drive' cannot be attached to a LOCAL_FS node. Choose a local folder path (e.g. D:\\Photos)."
        if not is_win:
            return "LOCAL_FS roots must be a local folder path (e.g. D:\\Photos or \\\\server\\share)."
        return None

    if connector_type == "LAN_AGENT":
        if is_my_drive:
            return "'My Drive' cannot be attached to a LAN_AGENT node."
        if is_android:
            return "Android paths (/sdcard, /storage) cannot be attached to a LAN_AGENT node."
        if not (is_win or p.startswith("/")):
            return "LAN_AGENT roots must be a remote folder path (e.g. D:\\Archive)."
        return None

    if connector_type == "ANDROID_ADB":
        if is_win:
            return "Windows drive paths (e.g. D:\\...) cannot be attached to an ANDROID_ADB node."
        if is_my_drive:
            return "'My Drive' cannot be attached to an ANDROID_ADB node."
        if not is_android:
            return "ANDROID_ADB roots must start with /sdcard, /storage/, or /mnt/."
        return None

    if connector_type == "GDRIVE":
        if is_win:
            return "Local Windows folder paths (e.g. D:\\...) cannot be attached to a GDRIVE node. Use 'My Drive' on GDRIVE and add local folders to a LOCAL_FS node."
        if is_android or p.startswith("/"):
            return "Filesystem paths cannot be attached to a GDRIVE node. Use 'My Drive'."
        return None

    if connector_type == "GPHOTOS_TAKEOUT":
        if is_win or is_android or "/" in p or "\\" in p or ":" in p:
            return "GPHOTOS_TAKEOUT roots must be a Google Drive ZIP fileId (no paths or slashes)."
        if is_my_drive:
            return "Paste the Takeout ZIP's Google Drive fileId, not 'My Drive'."
        return None

    return None


class BaseConnector(ABC):
    """Unified interface for all local, LAN, mobile, and cloud connectors."""

    def __init__(
        self,
        node: dict[str, Any],
        roots: list[dict[str, Any]],
        *,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.node = node
        self.roots = roots
        self.config: dict[str, Any] = config or {}

    @property
    def node_id(self) -> str:
        return str(self.node["node_id"])

    @property
    def display_name(self) -> str:
        return str(self.node["display_name"])

    def select_enabled_roots(
        self, target_root_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return enabled scan roots, optionally narrowed to a single ``root_id``."""
        enabled = [r for r in self.roots if r.get("is_enabled", 1)]
        if target_root_id is None:
            return enabled
        matches = [r for r in enabled if r["root_id"] == target_root_id]
        if matches:
            return matches
        # Distinguish disabled root from missing root for clearer diagnostics
        if any(r["root_id"] == target_root_id for r in self.roots):
            raise ValueError(
                f"Scan root {target_root_id!r} on node {self.display_name!r} is disabled."
            )
        raise ValueError(
            f"Scan root {target_root_id!r} not found on node {self.display_name!r}."
        )

    def sync_root(self, root_id: str, out_path: str | Path) -> Path:
        """Convenience helper to scan a single whitelisted root into a snapshot."""
        return self.scan_to_snapshot(out_path, target_root_id=root_id)

    @abstractmethod
    def check_readiness(self) -> dict[str, Any]:
        """Return a structured readiness dict without mutating remote or local files.

        Standard keys:
          - ``node_id``: str
          - ``ready``: bool
          - ``status``: ``'ready' | 'offline' | 'partial' | 'PARTIAL' | 'snapshot' | 'error'``
          - ``message``: str
          - ``link_speed``: str | None
          - ``roots``: list[dict] (optional per-root free_bytes / reachable / volume_id / error_code)
        """

    @abstractmethod
    def scan_to_snapshot(
        self,
        out_path: str | Path,
        *,
        target_root_id: str | None = None,
    ) -> Path:
        """Scan this node's whitelisted roots (or one ``target_root_id``) into a ``.jsonl.gz`` snapshot."""
