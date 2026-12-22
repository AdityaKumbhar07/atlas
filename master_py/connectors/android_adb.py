"""Android ADB connector wrapping ``bin/atlas_android`` (Milestone 1.5B).

Hardening:
- Canonical origin identity resolved via ``adb shell getprop ro.serialno``
  (works identically over USB and Wireless ADB).
- Path normalization via ``realpath`` (``/sdcard`` -> ``/storage/emulated/0``)
  plus ``adb shell sm list-volumes`` to bind canonical ``volume_fingerprint``
  (``emulated;0:<serial>`` vs ``public:<sd_uuid>``).
- Readiness check verifies authorized/unlocked state and folder readability,
  distinguishing ``EACCES`` (marked ``PARTIAL``) from ``ENOENT``.
- Mirrors the device hash cache locally at ``data/caches/<volume_id>.jsonl``
  so phone reboots do not trigger full re-hashes.
- Supports per-root targeted sync via ``target_root_id``.
"""

from __future__ import annotations

import gzip
import json
import re
import shlex
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from master_py.connectors.base import BaseConnector, validate_root_for_connector

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ANDROID_BIN = REPO_ROOT / "bin" / "atlas_android"
FALLBACK_ANDROID_BIN = REPO_ROOT / "core_cpp" / "android_scanner" / "atlas_android"
DEFAULT_CACHES_DIR = REPO_ROOT / "data" / "caches"
REMOTE_BIN = "/data/local/tmp/atlas_android"
REMOTE_SNAP = "/data/local/tmp/atlas_sync_snapshot.jsonl.gz"

_EMULATED_RE = re.compile(r"^/storage/emulated/(\d+)(?:/(.*))?$")
_PUBLIC_SD_RE = re.compile(r"^/storage/([^/]+)(?:/(.*))?$")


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


def normalize_android_path(path: str) -> str:
    """Normalize Android storage aliases (e.g., ``/sdcard`` -> ``/storage/emulated/0``)."""
    p = str(path or "").replace("\\", "/").strip()
    if not p:
        return ""
    while "//" in p:
        p = p.replace("//", "/")
    if len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    if p == "/sdcard":
        return "/storage/emulated/0"
    if p.startswith("/sdcard/"):
        return "/storage/emulated/0" + p[len("/sdcard") :]
    if p == "/storage/self/primary":
        return "/storage/emulated/0"
    if p.startswith("/storage/self/primary/"):
        return "/storage/emulated/0" + p[len("/storage/self/primary") :]
    if p == "/mnt/sdcard":
        return "/storage/emulated/0"
    if p.startswith("/mnt/sdcard/"):
        return "/storage/emulated/0" + p[len("/mnt/sdcard") :]
    return p


def parse_sm_list_volumes(output: str) -> list[dict[str, str]]:
    """Parse ``adb shell sm list-volumes`` output into structured entries."""
    volumes: list[dict[str, str]] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        vol_id = parts[0]
        state = parts[1].lower()
        vol_uuid = "" if (len(parts) < 3 or parts[2].lower() == "null") else parts[2]
        volumes.append({"id": vol_id, "state": state, "uuid": vol_uuid})
    return volumes


def resolve_volume_identity(
    normalized_path: str,
    origin_id: str,
    volumes: list[dict[str, str]] | None = None,
) -> tuple[str, str, str, str]:
    """Return ``(volume_id, volume_fingerprint, mount_point, scope_rel_dir)``."""
    path = normalize_android_path(normalized_path)
    vols = volumes or []

    m_emu = _EMULATED_RE.match(path)
    if m_emu:
        user_id = m_emu.group(1)
        scope = (m_emu.group(2) or "").strip("/")
        vol_id = f"emulated;{user_id}"
        mount_point = f"/storage/emulated/{user_id}"
        vol_fp = f"{vol_id}:{origin_id}" if origin_id else vol_id
        return vol_id, vol_fp, mount_point, scope

    m_pub = _PUBLIC_SD_RE.match(path)
    if m_pub and m_pub.group(1) not in ("emulated", "self"):
        sd_uuid = m_pub.group(1)
        scope = (m_pub.group(2) or "").strip("/")
        matched_uuid = sd_uuid
        for v in vols:
            if v["id"].startswith("public:") and v.get("uuid", "").lower() == sd_uuid.lower():
                matched_uuid = v["uuid"]
                break
        vol_id = f"public:{matched_uuid}"
        vol_fp = f"public:{matched_uuid}"
        mount_point = f"/storage/{sd_uuid}"
        return vol_id, vol_fp, mount_point, scope

    vol_id = "android:root"
    vol_fp = f"android:{origin_id}" if origin_id else vol_id
    return vol_id, vol_fp, path, ""


def _safe_cache_filename(volume_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", volume_id.strip())
    return f"{safe or 'android'}.jsonl"


def _is_keyguard_locked(dumpsys_output: str) -> bool:
    low = dumpsys_output.lower()
    if (
        "isstatusbarkeyguard=true" in low
        or "mshowinglockscreen=true" in low
        or "mdreaminglockscreen=true" in low
    ):
        return True
    return False


def _classify_access_error(text: str) -> str | None:
    low = text.lower()
    if "permission denied" in low or "eacces" in low or "operation not permitted" in low:
        return "EACCES"
    if "no such file or directory" in low or "enoent" in low:
        return "ENOENT"
    return None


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
        caches_dir: Path | None = None,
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
        self.caches_dir = Path(
            caches_dir
            if caches_dir is not None
            else (self.config.get("caches_dir") or DEFAULT_CACHES_DIR)
        )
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
        unauthorized = [ser for ser, st in devices if st == "unauthorized"]
        if unauthorized:
            raise RuntimeError(
                f"Android device {unauthorized[0]} is unauthorized — approve USB/Wireless debugging prompt."
            )
        raise RuntimeError("No authorized Android device connected via USB or Wireless ADB.")

    def _get_origin_id(self, adb: Path, serial: str) -> str:
        proc = self._run_adb(adb, ["shell", "getprop", "ro.serialno"], serial=serial, timeout=15)
        if proc.returncode == 0:
            val = proc.stdout.strip()
            if val:
                return val
        return str(self.node.get("canonical_origin_id") or "")

    def _get_volumes(self, adb: Path, serial: str) -> list[dict[str, str]]:
        proc = self._run_adb(adb, ["shell", "sm", "list-volumes"], serial=serial, timeout=15)
        if proc.returncode == 0 and proc.stdout.strip():
            return parse_sm_list_volumes(proc.stdout)
        return []

    def _resolve_realpath(self, adb: Path, serial: str, path: str) -> str:
        alias_norm = normalize_android_path(path)
        proc = self._run_adb(
            adb, ["shell", f"realpath {shlex.quote(path)}"], serial=serial, timeout=15
        )
        if proc.returncode == 0:
            resolved = proc.stdout.strip().splitlines()
            if resolved and resolved[0].startswith("/"):
                return normalize_android_path(resolved[0].strip())
        return alias_norm

    def _probe_root_readability(
        self, adb: Path, serial: str, path: str
    ) -> tuple[bool, str | None, str]:
        proc = self._run_adb(
            adb, ["shell", f"ls -1 {shlex.quote(path)}"], serial=serial, timeout=20
        )
        if proc.returncode == 0:
            return True, None, ""
        combined = f"{proc.stderr}\n{proc.stdout}".strip()
        err_code = _classify_access_error(combined) or "EACCES"
        return False, err_code, combined

    def _local_cache_path(self, volume_id: str) -> Path:
        return self.caches_dir / _safe_cache_filename(volume_id)

    def check_readiness(self) -> dict[str, Any]:
        try:
            adb = find_adb(self._explicit_adb)
            serial = self._select_serial(adb)
            origin_id = self._get_origin_id(adb, serial)
            volumes = self._get_volumes(adb, serial)

            # Check lockscreen state
            locked = False
            pol_proc = self._run_adb(
                adb, ["shell", "dumpsys", "window", "policy"], serial=serial, timeout=15
            )
            if pol_proc.returncode == 0 and _is_keyguard_locked(pol_proc.stdout):
                locked = True

            df_proc = self._run_adb(adb, ["shell", "df", "-k", "/storage/emulated/0"], serial=serial)
            total_b, free_b = (0, 0)
            if df_proc.returncode == 0 and df_proc.stdout.strip():
                try:
                    total_b, free_b = parse_df_free_bytes(df_proc.stdout)
                except ValueError:
                    pass

            enabled_roots = self.select_enabled_roots()
            root_reports: list[dict[str, Any]] = []
            any_eacces = False
            any_reachable = False

            for r in enabled_roots:
                norm_path = self._resolve_realpath(adb, serial, r["root_path"])
                vol_id, vol_fp, mount_pt, scope = resolve_volume_identity(
                    norm_path, origin_id, volumes
                )
                reachable, err_code, detail = self._probe_root_readability(
                    adb, serial, norm_path
                )
                if err_code == "EACCES":
                    any_eacces = True
                if reachable:
                    any_reachable = True
                root_reports.append(
                    {
                        "root_id": r["root_id"],
                        "path": r["root_path"],
                        "canonical_path": norm_path,
                        "volume_id": vol_id,
                        "volume_fingerprint": vol_fp,
                        "mount_point": mount_pt,
                        "scope_rel_dir": scope,
                        "reachable": reachable,
                        "error_code": err_code,
                        "error": detail or None,
                        "free_bytes": free_b,
                        "total_bytes": total_b,
                    }
                )

            if not self.binary_path.is_file():
                status = "error"
                ready = False
                msg = f"atlas_android binary missing: {self.binary_path}"
            elif locked:
                status = "PARTIAL"
                ready = False
                msg = f"ADB connected ({origin_id or serial}) — device screen is locked"
            elif not enabled_roots:
                status = "offline"
                ready = False
                msg = f"ADB connected ({origin_id or serial}) — add a phone folder (click Browse...)"
            elif any_eacces:
                status = "PARTIAL"
                ready = any_reachable
                msg = f"ADB connected ({origin_id or serial}) — one or more folders returned EACCES"
            elif not any_reachable:
                status = "offline"
                ready = False
                msg = f"ADB connected ({origin_id or serial}) — no readable folders found (ENOENT)"
            else:
                status = "ready"
                ready = True
                msg = f"ADB connected ({origin_id or serial})"

            return {
                "node_id": self.node_id,
                "origin_id": origin_id or None,
                "ready": ready,
                "status": status,
                "message": msg,
                "link_speed": "ADB",
                "serial": serial,
                "locked": locked,
                "roots": root_reports,
            }
        except Exception as exc:
            return {
                "node_id": self.node_id,
                "origin_id": None,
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
        norm = normalize_android_path(remote_path)
        proc = self._run_adb(
            adb,
            ["shell", f"ls -1p {shlex.quote(norm)}"],
            serial=serial,
            timeout=20,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                proc.stderr.strip() or proc.stdout.strip() or f"Cannot list {norm}"
            )
        dirs: list[str] = []
        for raw in proc.stdout.splitlines():
            name = raw.strip()
            if name.endswith("/"):
                dirs.append(name[:-1])
        return sorted(dirs, key=str.lower)

    def scan_to_snapshot(
        self,
        out_path: str | Path,
        *,
        target_root_id: str | None = None,
    ) -> Path:
        adb = find_adb(self._explicit_adb)
        if not self.binary_path.is_file():
            raise FileNotFoundError(f"atlas_android binary not found: {self.binary_path}")
        serial = self._select_serial(adb)
        origin_id = self._get_origin_id(adb, serial)
        volumes = self._get_volumes(adb, serial)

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

        help_proc = self._run_adb(
            adb, ["shell", f"{shlex.quote(REMOTE_BIN)} --help"], serial=serial, timeout=30
        )
        help_text = f"{help_proc.stdout}\n{help_proc.stderr}"
        supports_extended_flags = (
            "--node-id" in help_text and "--root-id" in help_text and "--cache" in help_text
        )
        supports_origin_flag = "--origin-id" in help_text

        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        enabled_roots = self.select_enabled_roots(target_root_id)
        if not enabled_roots:
            raise ValueError(f"No enabled scan roots for node {self.display_name!r}")
        for r in enabled_roots:
            err = validate_root_for_connector("ANDROID_ADB", r["root_path"])
            if err:
                raise ValueError(f"Invalid ANDROID_ADB root {r['root_path']!r}: {err}")

        roots_checked: list[dict[str, Any]] = []
        collected_entries: list[str] = []
        snapshot_uuid = str(uuid.uuid4())
        snapshot_utc = datetime.now(timezone.utc).isoformat()

        with tempfile.TemporaryDirectory(prefix="atlas_adb_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            for idx, root in enumerate(enabled_roots):
                norm_root = self._resolve_realpath(adb, serial, root["root_path"])
                vol_id, vol_fp, mount_pt, scope_rel = resolve_volume_identity(
                    norm_root, origin_id, volumes
                )
                remote_snap = f"{REMOTE_SNAP}.{idx}"
                safe_vol = _safe_cache_filename(vol_id)
                remote_cache = f"/data/local/tmp/atlas_cache_{safe_vol}"
                local_cache = self._local_cache_path(vol_id)

                # Mirror persistent Laptop cache -> device before scanning (survives phone reboots)
                if supports_extended_flags and local_cache.is_file():
                    self._run_adb(
                        adb, ["push", str(local_cache), remote_cache], serial=serial, timeout=60
                    )

                cmd_parts = [
                    shlex.quote(REMOTE_BIN),
                    "--root",
                    shlex.quote(norm_root),
                    "--out",
                    shlex.quote(remote_snap),
                ]
                if supports_extended_flags:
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
                if supports_origin_flag and origin_id:
                    cmd_parts.extend(["--origin-id", shlex.quote(origin_id)])

                scan_proc = self._run_adb(
                    adb, ["shell", " ".join(cmd_parts)], serial=serial, timeout=600
                )
                if scan_proc.returncode != 0:
                    err_text = f"{scan_proc.stderr}\n{scan_proc.stdout}".strip()
                    roots_checked.append(
                        {
                            "root_id": root["root_id"],
                            "path": root["root_path"],
                            "canonical_path": norm_root,
                            "volume_id": vol_id,
                            "volume_fingerprint": vol_fp,
                            "mount_point": mount_pt,
                            "scope_rel_dir": scope_rel,
                            "reachable": False,
                            "error_code": _classify_access_error(err_text) or "EACCES",
                            "free_bytes": 0,
                        }
                    )
                    continue

                # Mirror updated device cache -> Laptop atomically
                if supports_extended_flags:
                    self.caches_dir.mkdir(parents=True, exist_ok=True)
                    tmp_cache = local_cache.with_suffix(".jsonl.part")
                    pull_cache = self._run_adb(
                        adb, ["pull", remote_cache, str(tmp_cache)], serial=serial, timeout=60
                    )
                    if pull_cache.returncode == 0 and tmp_cache.is_file():
                        tmp_cache.replace(local_cache)
                    elif tmp_cache.exists():
                        tmp_cache.unlink()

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
                        rc["volume_id"] = vol_id
                        rc["volume_fingerprint"] = vol_fp
                        rc["mount_point"] = mount_pt
                        rc["scope_rel_dir"] = scope_rel
                        roots_checked.append(rc)
                    for ln in lines[1:]:
                        entry = json.loads(ln)
                        entry["root_id"] = root["root_id"]
                        # Guarantee volume-relative parent_dir even if older Step 0 binary ran
                        raw_parent = str(entry.get("parent_dir") or "").replace("\\", "/").strip("/")
                        if scope_rel and not (
                            raw_parent == scope_rel or raw_parent.startswith(scope_rel + "/")
                        ):
                            entry["parent_dir"] = (
                                f"{scope_rel}/{raw_parent}" if raw_parent else scope_rel
                            )
                        collected_entries.append(json.dumps(entry))

        header: dict[str, Any] = {
            "type": "header",
            "schema_version": 1,
            "node_id": self.node_id,
            "snapshot_uuid": snapshot_uuid,
            "snapshot_utc": snapshot_utc,
            "roots_checked": roots_checked,
        }
        if origin_id:
            header["origin_id"] = origin_id
        payload = "\n".join([json.dumps(header)] + collected_entries) + "\n"
        dest.write_bytes(gzip.compress(payload.encode("utf-8")))
        return dest
