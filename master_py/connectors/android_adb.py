"""Android USB ADB connector wrapping ``bin/atlas_android``."""

from __future__ import annotations

import gzip
import json
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from master_py.connectors.base import BaseConnector

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ANDROID_BIN = REPO_ROOT / "bin" / "atlas_android"
FALLBACK_ANDROID_BIN = REPO_ROOT / "core_cpp" / "android_scanner" / "atlas_android"
REMOTE_BIN = "/data/local/tmp/atlas_android"
REMOTE_SNAP = "/data/local/tmp/atlas_sync_snapshot.jsonl.gz"


def find_adb(explicit: Path | None = None) -> Path:
    if explicit is not None:
        if not explicit.is_file():
            raise FileNotFoundError(f"adb executable not found: {explicit}")
        return explicit
    on_path = shutil.which("adb")
    if on_path:
        return Path(on_path)
    home = Path.home()
    for cand in (
        home / "Downloads" / "platform-tools-latest-windows" / "platform-tools" / "adb.exe",
        home / "Downloads" / "platform-tools" / "adb.exe",
    ):
        if cand.is_file():
            return cand
    raise FileNotFoundError("adb.exe not found on PATH or Downloads/platform-tools.")


def parse_adb_devices(output: str) -> list[tuple[str, str]]:
    devices: list[tuple[str, str]] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            devices.append((parts[0], parts[1]))
    return devices


def parse_df_free_bytes(output: str) -> tuple[int, int]:
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise ValueError(f"Unexpected df output: {output!r}")
    parts = lines[-1].split()
    if len(parts) < 4:
        raise ValueError(f"Unexpected df row: {lines[-1]!r}")
    return int(parts[1]) * 1024, int(parts[3]) * 1024


class AndroidAdbConnector(BaseConnector):
    """Pushes ``atlas_android``, runs on-device scan over ADB, pulls snapshot."""

    def __init__(
        self,
        node: dict[str, Any],
        roots: list[dict[str, Any]],
        *,
        config: dict[str, Any] | None = None,
        adb_path: Path | None = None,
        binary_path: Path | None = None,
    ) -> None:
        super().__init__(node, roots, config=config)
        self._explicit_adb = adb_path or (
            Path(self.config["adb_path"]) if self.config.get("adb_path") else None
        )
        if binary_path is not None:
            self.binary_path = Path(binary_path)
        elif self.config.get("binary_path"):
            self.binary_path = Path(self.config["binary_path"])
        elif DEFAULT_ANDROID_BIN.is_file():
            self.binary_path = DEFAULT_ANDROID_BIN
        else:
            self.binary_path = FALLBACK_ANDROID_BIN
        self.serial: str | None = self.config.get("serial") or None

    def _run_adb(
        self, adb: Path, args: list[str], serial: str | None = None, timeout: int = 120
    ) -> subprocess.CompletedProcess[str]:
        cmd = [str(adb)]
        if serial:
            cmd.extend(["-s", serial])
        cmd.extend(args)
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )

    def _select_serial(self, adb: Path) -> str:
        proc = self._run_adb(adb, ["devices"])
        if proc.returncode != 0:
            raise RuntimeError(f"adb devices failed: {proc.stderr.strip()}")
        devices = parse_adb_devices(proc.stdout)
        if self.serial:
            for ser, st in devices:
                if ser == self.serial:
                    if st != "device":
                        raise RuntimeError(f"Device {ser} is {st!r}")
                    return ser
            raise RuntimeError(f"Device {self.serial!r} not attached")
        ready = [ser for ser, st in devices if st == "device"]
        if ready:
            return ready[0]
        raise RuntimeError("No authorized Android device connected via USB ADB.")

    def check_readiness(self) -> dict[str, Any]:
        try:
            adb = find_adb(self._explicit_adb)
            serial = self._select_serial(adb)
            df_proc = self._run_adb(adb, ["shell", "df", "-k", "/sdcard"], serial=serial)
            total_b, free_b = (0, 0)
            if df_proc.returncode == 0:
                total_b, free_b = parse_df_free_bytes(df_proc.stdout)
            enabled_roots = [r for r in self.roots if r.get("is_enabled", 1)]
            if not self.binary_path.is_file():
                status = "error"
                ready = False
                msg = f"atlas_android binary missing: {self.binary_path}"
            elif not enabled_roots:
                status = "offline"
                ready = False
                msg = f"ADB connected ({serial}) — add a phone folder (click Browse...)"
            else:
                status = "ready"
                ready = True
                msg = f"ADB connected ({serial})"
            return {
                "node_id": self.node_id,
                "ready": ready,
                "status": status,
                "message": msg,
                "link_speed": "USB ADB",
                "serial": serial,
                "roots": [
                    {
                        "root_id": r["root_id"],
                        "path": r["root_path"],
                        "volume_id": r.get("volume_id"),
                        "reachable": True,
                        "free_bytes": free_b,
                        "total_bytes": total_b,
                    }
                    for r in enabled_roots
                ],
            }
        except Exception as exc:
            return {
                "node_id": self.node_id,
                "ready": False,
                "status": "offline",
                "message": str(exc),
                "link_speed": None,
                "roots": [],
            }

    def list_remote_dirs(self, remote_path: str = "/sdcard") -> list[str]:
        """List immediate subdirectories under ``remote_path`` on the connected phone."""
        adb = find_adb(self._explicit_adb)
        serial = self._select_serial(adb)
        proc = self._run_adb(
            adb,
            ["shell", f"ls -1p {shlex.quote(remote_path)}"],
            serial=serial,
            timeout=20,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                proc.stderr.strip() or proc.stdout.strip() or f"Cannot list {remote_path}"
            )
        dirs: list[str] = []
        for raw in proc.stdout.splitlines():
            name = raw.strip()
            if name.endswith("/"):
                dirs.append(name[:-1])
        return sorted(dirs, key=str.lower)

    def scan_to_snapshot(self, out_path: str | Path) -> Path:
        adb = find_adb(self._explicit_adb)
        if not self.binary_path.is_file():
            raise FileNotFoundError(f"atlas_android binary not found: {self.binary_path}")
        serial = self._select_serial(adb)

        push_proc = self._run_adb(
            adb, ["push", str(self.binary_path), REMOTE_BIN], serial=serial
        )
        if push_proc.returncode != 0:
            raise RuntimeError(f"adb push failed: {push_proc.stderr.strip()}")
        chmod_proc = self._run_adb(
            adb, ["shell", "chmod", "+x", REMOTE_BIN], serial=serial
        )
        if chmod_proc.returncode != 0:
            raise RuntimeError(f"chmod +x failed: {chmod_proc.stderr.strip()}")

        # Detect whether on-device binary is Milestone 1.3 (supports --node-id/--root-id/--cache)
        # or Step 0 prebuilt binary (supports only --root/--out, like probes/probe_mobile_adb.py).
        help_proc = self._run_adb(
            adb, ["shell", f"{shlex.quote(REMOTE_BIN)} --help"], serial=serial, timeout=30
        )
        help_text = f"{help_proc.stdout}\n{help_proc.stderr}"
        supports_extended_flags = (
            "--node-id" in help_text and "--root-id" in help_text and "--cache" in help_text
        )

        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        enabled_roots = [r for r in self.roots if r.get("is_enabled", 1)]
        if not enabled_roots:
            raise ValueError(f"No enabled scan roots for node {self.display_name!r}")

        roots_checked: list[dict[str, Any]] = []
        collected_entries: list[str] = []

        with tempfile.TemporaryDirectory(prefix="atlas_adb_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            for idx, root in enumerate(enabled_roots):
                remote_snap = f"{REMOTE_SNAP}.{idx}"
                cmd_parts = [
                    shlex.quote(REMOTE_BIN),
                    "--root",
                    shlex.quote(root["root_path"]),
                    "--out",
                    shlex.quote(remote_snap),
                ]
                if supports_extended_flags:
                    remote_cache = f"/data/local/tmp/atlas_cache_{root['root_id']}.jsonl"
                    cmd_parts.extend(
                        [
                            "--node-id",
                            shlex.quote(self.node_id),
                            "--root-id",
                            shlex.quote(root["root_id"]),
                            "--cache",
                            shlex.quote(remote_cache),
                        ]
                    )
                scan_cmd = " ".join(cmd_parts)
                scan_proc = self._run_adb(adb, ["shell", scan_cmd], serial=serial, timeout=600)
                if scan_proc.returncode != 0:
                    roots_checked.append(
                        {
                            "root_id": root["root_id"],
                            "path": root["root_path"],
                            "volume_id": root.get("volume_id") or "",
                            "reachable": False,
                            "free_bytes": 0,
                        }
                    )
                    continue

                local_part = tmp_path / f"root{idx}.jsonl.gz"
                pull_proc = self._run_adb(
                    adb, ["pull", remote_snap, str(local_part)], serial=serial
                )
                if pull_proc.returncode != 0:
                    raise RuntimeError(f"adb pull failed: {pull_proc.stderr.strip()}")

                raw = gzip.decompress(local_part.read_bytes()).decode("utf-8")
                lines = [ln for ln in raw.splitlines() if ln.strip()]
                if lines:
                    hdr = json.loads(lines[0])
                    for rc in hdr.get("roots_checked") or []:
                        rc["root_id"] = root["root_id"]
                        roots_checked.append(rc)
                    for ln in lines[1:]:
                        entry = json.loads(ln)
                        entry["root_id"] = root["root_id"]
                        collected_entries.append(json.dumps(entry))

        header = {
            "type": "header",
            "schema_version": 1,
            "node_id": self.node_id,
            "roots_checked": roots_checked,
        }
        payload = "\n".join([json.dumps(header)] + collected_entries) + "\n"
        dest.write_bytes(gzip.compress(payload.encode("utf-8")))
        return dest
