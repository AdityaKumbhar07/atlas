"""Abstract base connector contract for Project Atlas spokes."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any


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

    @abstractmethod
    def check_readiness(self) -> dict[str, Any]:
        """Return a structured readiness dict without mutating remote or local files.

        Standard keys:
          - ``node_id``: str
          - ``ready``: bool
          - ``status``: ``'ready' | 'offline' | 'snapshot' | 'error'``
          - ``message``: str
          - ``link_speed``: str | None
          - ``roots``: list[dict] (optional per-root free_bytes / reachable / volume_id)
        """

    @abstractmethod
    def scan_to_snapshot(self, out_path: str | Path) -> Path:
        """Scan this node's whitelisted roots and write a ``.jsonl.gz`` snapshot."""
