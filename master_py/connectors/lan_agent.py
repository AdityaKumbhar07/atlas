"""LAN Agent HTTP connector (``atlas_win7.exe``) + offline snapshot importer."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any

import httpx

from master_py.connectors.base import BaseConnector


def _format_bps(bps: int) -> str:
    if not bps or bps >= (1 << 63):
        return "unknown"
    mbps = bps / 1_000_000.0
    if mbps >= 1000.0:
        return f"{mbps / 1000.0:.2f} Gbps"
    return f"{mbps:.0f} Mbps"


class LanAgentConnector(BaseConnector):
    """Communicates with ``atlas_win7.exe --serve`` over HTTP with ``X-Atlas-Token``.

    Also supports importing an offline ``.jsonl.gz`` snapshot generated via
    ``atlas_win7.exe --offline-scan``.
    """

    def __init__(
        self,
        node: dict[str, Any],
        roots: list[dict[str, Any]],
        *,
        config: dict[str, Any] | None = None,
        client: httpx.Client | None = None,
        poll_interval_s: float = 0.5,
        timeout_s: float = 3600.0,
    ) -> None:
        super().__init__(node, roots, config=config)
        self.base_url = str(self.config.get("base_url") or "").rstrip("/")
        self.token = str(self.config.get("token") or "")
        self.poll_interval_s = poll_interval_s
        self.timeout_s = timeout_s
        self._injected_client = client

    def _headers(self) -> dict[str, str]:
        return {"X-Atlas-Token": self.token} if self.token else {}

    def _open_client(self, timeout: float = 30.0) -> tuple[httpx.Client, bool]:
        if self._injected_client is not None:
            return self._injected_client, False
        return httpx.Client(timeout=timeout, headers=self._headers()), True

    def check_readiness(self) -> dict[str, Any]:
        if not self.base_url:
            return {
                "node_id": self.node_id,
                "ready": False,
                "status": "snapshot",
                "message": "Offline mode (no LAN base_url configured)",
                "link_speed": None,
                "roots": [],
            }
        client, owns = self._open_client(timeout=5.0)
        try:
            resp = client.get(f"{self.base_url}/ready", headers=self._headers())
            if resp.status_code == 401:
                return {
                    "node_id": self.node_id,
                    "ready": False,
                    "status": "error",
                    "message": "Unauthorized (check X-Atlas-Token)",
                    "link_speed": None,
                    "roots": [],
                }
            resp.raise_for_status()
            data = resp.json()
            nics = data.get("nics") or []
            up_nics = [n for n in nics if n.get("up")]
            link_speed = (
                _format_bps(int(up_nics[0].get("tx_bps") or 0))
                if up_nics
                else None
            )
            return {
                "node_id": self.node_id,
                "ready": True,
                "status": "ready",
                "message": f"Agent state: {data.get('state', 'idle')}",
                "link_speed": link_speed,
                "roots": data.get("roots") or [],
            }
        except Exception as exc:
            return {
                "node_id": self.node_id,
                "ready": False,
                "status": "offline",
                "message": f"LAN agent unreachable: {exc}",
                "link_speed": None,
                "roots": [],
            }
        finally:
            if owns:
                client.close()

    def scan_to_snapshot(
        self,
        out_path: str | Path,
        *,
        target_root_id: str | None = None,
    ) -> Path:
        if not self.base_url:
            raise RuntimeError(
                f"Node {self.display_name!r} has no LAN base_url configured; "
                "use import_offline_snapshot() instead."
            )
        if target_root_id is not None:
            self.select_enabled_roots(target_root_id)
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_suffix(dest.suffix + ".part")

        client, owns = self._open_client(timeout=60.0)
        try:
            start_kwargs: dict[str, Any] = {"headers": self._headers()}
            if target_root_id is not None:
                start_kwargs["params"] = {"root_id": target_root_id}
            start = client.post(f"{self.base_url}/scan/start", **start_kwargs)
            if start.status_code not in (200, 202, 409):
                start.raise_for_status()

            deadline = time.monotonic() + self.timeout_s
            while True:
                st_resp = client.get(
                    f"{self.base_url}/scan/status", headers=self._headers()
                )
                st_resp.raise_for_status()
                status = st_resp.json()
                state = status.get("state")
                if state == "done" and status.get("snapshot_ready"):
                    break
                if state == "error":
                    raise RuntimeError(
                        f"Remote scan error: {status.get('error', 'unknown')}"
                    )
                if time.monotonic() > deadline:
                    raise TimeoutError("Timed out waiting for remote LAN agent scan.")
                time.sleep(self.poll_interval_s)

            with client.stream(
                "GET", f"{self.base_url}/scan/snapshot", headers=self._headers()
            ) as resp:
                resp.raise_for_status()
                with part.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=65_536):
                        fh.write(chunk)
            part.replace(dest)
            return dest
        finally:
            if owns:
                client.close()

    def import_offline_snapshot(
        self, src_path: str | Path, out_path: str | Path | None = None
    ) -> Path:
        """Validate/copy an offline ``.jsonl.gz`` snapshot for ingestion."""
        src = Path(src_path)
        if not src.is_file():
            raise FileNotFoundError(f"Offline snapshot not found: {src}")
        if out_path is None:
            return src
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.resolve() != dest.resolve():
            shutil.copy2(src, dest)
        return dest
