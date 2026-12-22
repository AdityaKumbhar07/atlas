"""Local filesystem connector wrapping ``bin/atlas_win11.exe``."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from master_py.connectors.base import BaseConnector, validate_root_for_connector

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SCANNER_BIN = REPO_ROOT / "bin" / "atlas_win11.exe"
DEFAULT_PROFILES_DIR = REPO_ROOT / "data" / "profiles"


class LocalFsConnector(BaseConnector):
    """Runs the multi-threaded C++20 local scanner (``atlas_win11.exe``)."""

    def __init__(
        self,
        node: dict[str, Any],
        roots: list[dict[str, Any]],
        *,
        config: dict[str, Any] | None = None,
        binary_path: Path | None = None,
        profiles_dir: Path | None = None,
    ) -> None:
        super().__init__(node, roots, config=config)
        cfg_bin = self.config.get("binary_path")
        self.binary_path = (
            Path(binary_path)
            if binary_path is not None
            else (Path(cfg_bin) if cfg_bin else DEFAULT_SCANNER_BIN)
        )
        self.profiles_dir = profiles_dir or DEFAULT_PROFILES_DIR

    def _build_profile_payload(
        self, *, target_root_id: str | None = None
    ) -> dict[str, Any]:
        cache_path = self.config.get("cache_path") or str(
            self.profiles_dir / f"{self.node_id}.cache.jsonl"
        )
        selected = self.select_enabled_roots(target_root_id)
        return {
            "node_id": self.node_id,
            "origin_id": self.node.get("canonical_origin_id") or "",
            "cache_path": cache_path,
            "roots": [
                {
                    "root_id": r["root_id"],
                    "path": r["root_path"],
                    "volume_id": r.get("volume_id") or "",
                    "scope_rel_dir": r.get("scope_rel_dir") or "",
                }
                for r in selected
            ],
            "exclude_dirs": self.config.get("exclude_dirs", []),
            "exclude_files": self.config.get("exclude_files", []),
            "exclude_exts": self.config.get("exclude_exts", []),
        }

    def write_profile(
        self,
        profile_path: Path | None = None,
        *,
        target_root_id: str | None = None,
    ) -> Path:
        target = profile_path or (self.profiles_dir / f"{self.node_id}.profile.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                self._build_profile_payload(target_root_id=target_root_id), indent=2
            ),
            encoding="utf-8",
        )
        return target

    def check_readiness(self) -> dict[str, Any]:
        bin_ok = self.binary_path.is_file()
        root_reports: list[dict[str, Any]] = []
        any_reachable = False
        for r in self.roots:
            if not r.get("is_enabled", 1):
                continue
            rp = Path(r["root_path"])
            reachable = rp.is_dir()
            free_bytes = 0
            total_bytes = 0
            if reachable:
                any_reachable = True
                try:
                    usage = shutil.disk_usage(rp)
                    free_bytes = usage.free
                    total_bytes = usage.total
                except OSError:
                    pass
            root_reports.append(
                {
                    "root_id": r["root_id"],
                    "path": r["root_path"],
                    "volume_id": r.get("volume_id"),
                    "reachable": reachable,
                    "free_bytes": free_bytes,
                    "total_bytes": total_bytes,
                }
            )

        if not bin_ok:
            return {
                "node_id": self.node_id,
                "ready": False,
                "status": "error",
                "message": f"Scanner binary missing: {self.binary_path}",
                "link_speed": "Local NVMe",
                "roots": root_reports,
            }

        if not root_reports:
            return {
                "node_id": self.node_id,
                "ready": False,
                "status": "offline",
                "message": "No scan roots configured — add a folder in Nodes & Settings",
                "link_speed": "Local NVMe",
                "roots": [],
            }

        return {
            "node_id": self.node_id,
            "ready": any_reachable,
            "status": "ready" if any_reachable else "offline",
            "message": "Ready" if any_reachable else "No reachable scan roots",
            "link_speed": "Local NVMe",
            "roots": root_reports,
        }

    def scan_to_snapshot(
        self,
        out_path: str | Path,
        *,
        target_root_id: str | None = None,
    ) -> Path:
        if not self.binary_path.is_file():
            raise FileNotFoundError(f"atlas_win11.exe not found at {self.binary_path}")
        enabled = self.select_enabled_roots(target_root_id)
        if not enabled:
            raise ValueError(
                f"No scan roots configured for {self.display_name!r} — add a folder in Nodes & Settings."
            )
        for r in enabled:
            err = validate_root_for_connector("LOCAL_FS", r["root_path"])
            if err:
                raise ValueError(f"Invalid LOCAL_FS root {r['root_path']!r}: {err}")

        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        profile_path = self.write_profile(target_root_id=target_root_id)

        cmd = [
            str(self.binary_path),
            "--config",
            str(profile_path),
            "--out",
            str(dest),
        ]
        threads = self.config.get("threads")
        if threads:
            cmd.extend(["--threads", str(int(threads))])

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"atlas_win11 failed (exit {proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        if not dest.is_file():
            raise RuntimeError(f"Scanner exited cleanly but snapshot missing: {dest}")
        return dest
