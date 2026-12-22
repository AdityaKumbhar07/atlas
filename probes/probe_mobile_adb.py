"""Milestone 0.4 — Standalone Android Mobile ADB probe.

Read-only lock: never modifies or deletes user files on the device or locally.
Checks `adb devices`, checks `/sdcard` free space, pushes `atlas_android` to
`/data/local/tmp/`, runs a read-only scan (flagging `.trashed-*` entries as
`is_trashed: true`), pulls the `.jsonl.gz` snapshot, and prints the count plus
up to 5 sample entries.
"""

from __future__ import annotations

import argparse
import gzip
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BINARY = REPO_ROOT / "core_cpp" / "android_scanner" / "atlas_android"
DEFAULT_OUT = REPO_ROOT / "data" / "mobile_probe.jsonl.gz"
REMOTE_BINARY = "/data/local/tmp/atlas_android"
REMOTE_SNAPSHOT = "/data/local/tmp/atlas_probe_snapshot.jsonl.gz"
SAMPLE_COUNT = 5


def find_adb(explicit: Path | None = None) -> Path:
    """Resolve adb.exe from --adb, PATH, or Downloads/platform-tools."""
    if explicit is not None:
        if not explicit.is_file():
            raise FileNotFoundError(f"adb executable not found: {explicit}")
        return explicit

    on_path = shutil.which("adb")
    if on_path:
        return Path(on_path)

    home = Path.home()
    candidates = [
        home / "Downloads" / "platform-tools-latest-windows" / "platform-tools" / "adb.exe",
        home / "Downloads" / "platform-tools" / "adb.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand

    raise FileNotFoundError(
        "Could not locate adb.exe. Pass --adb <path> or add platform-tools to PATH."
    )


def run_adb(
    adb_path: Path,
    args: list[str],
    serial: str | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    cmd = [str(adb_path)]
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


def parse_adb_devices(output: str) -> list[tuple[str, str]]:
    """Parse `adb devices` stdout into (serial, state) tuples."""
    devices: list[tuple[str, str]] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            devices.append((parts[0], parts[1]))
    return devices


def select_device(devices: list[tuple[str, str]], requested: str | None = None) -> str:
    """Select an authorized device serial or raise a clear actionable error."""
    if requested:
        for serial, state in devices:
            if serial == requested:
                if state != "device":
                    raise RuntimeError(
                        f"Device {serial} is in state {state!r}. "
                        "Unlock the phone and allow USB debugging if unauthorized."
                    )
                return serial
        raise RuntimeError(f"Requested device {requested!r} not found in `adb devices`.")

    ready = [serial for serial, state in devices if state == "device"]
    if ready:
        return ready[0]

    unauth = [serial for serial, state in devices if state == "unauthorized"]
    if unauth:
        raise RuntimeError(
            f"Device(s) {unauth} are unauthorized. "
            "Check your phone screen and tap 'Allow USB debugging'."
        )

    raise RuntimeError("No authorized Android devices found via `adb devices`.")


def parse_df_free_bytes(df_output: str) -> tuple[int, int]:
    """Parse `df -k /sdcard` output into (total_bytes, free_bytes)."""
    lines = [ln.strip() for ln in df_output.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise ValueError(f"Unexpected `df` output: {df_output!r}")
    parts = lines[-1].split()
    if len(parts) < 4:
        raise ValueError(f"Unexpected `df` row: {lines[-1]!r}")
    total_kib = int(parts[1])
    avail_kib = int(parts[3])
    return total_kib * 1024, avail_kib * 1024


def load_snapshot(snapshot_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Load and validate a gzipped NDJSON snapshot matching docs/02."""
    raw = gzip.decompress(snapshot_path.read_bytes()).decode("utf-8")
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    if not lines:
        raise ValueError(f"Empty snapshot: {snapshot_path}")
    header = json.loads(lines[0])
    if header.get("type") != "header":
        raise ValueError("Snapshot line 1 is not a header object.")
    entries = [json.loads(ln) for ln in lines[1:]]
    return header, entries


def format_report(
    serial: str,
    remote_dir: str,
    local_out: Path,
    total_bytes: int,
    free_bytes: int,
    entries: list[dict[str, Any]],
    sample_count: int = SAMPLE_COUNT,
) -> str:
    free_gib = free_bytes / (1024.0 ** 3)
    total_gib = total_bytes / (1024.0 ** 3)
    trashed = sum(1 for e in entries if e.get("is_trashed") is True)
    lines = [
        f"Device: {serial}",
        f"/sdcard space: {free_gib:.2f} GiB free / {total_gib:.2f} GiB total ({free_bytes} bytes free)",
        f"Scanned folder: {remote_dir}",
        f"Local snapshot: {local_out}",
        f"Total entries: {len(entries)} (trashed: {trashed})",
        f"Sample entries (up to {sample_count}):",
    ]

    samples = entries[:sample_count]
    if not samples:
        lines.append("  (none)")
    else:
        for idx, e in enumerate(samples, start=1):
            parent = e.get("parent_dir") or ""
            fname = e.get("filename") or ""
            rel = f"{parent}/{fname}" if parent else fname
            lines.append(
                f"  {idx}. {rel} | kind={e.get('kind')} tier={e.get('tier')} "
                f"size={e.get('byte_size')} trashed={e.get('is_trashed')}"
            )
            lines.append(
                f"     sha256={e.get('sha256')} md5={e.get('md5')} crc32={e.get('crc32')}"
            )

    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only Android Mobile ADB probe (Milestone 0.4)."
    )
    parser.add_argument(
        "--adb",
        type=Path,
        default=None,
        help="Path to adb.exe (auto-discovered if omitted).",
    )
    parser.add_argument(
        "--serial",
        default=None,
        help="Optional ADB device serial when multiple devices are connected.",
    )
    parser.add_argument(
        "--binary",
        type=Path,
        default=DEFAULT_BINARY,
        help="Path to compiled ARM64 atlas_android binary.",
    )
    parser.add_argument(
        "--remote-dir",
        required=True,
        help="Folder on Android device to scan (e.g. /sdcard/DCIM/Camera).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help="Local destination path for pulled .jsonl.gz snapshot.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        adb_path = find_adb(args.adb)
        if not args.binary.is_file():
            raise FileNotFoundError(f"atlas_android binary not found: {args.binary}")

        # 1. Check adb devices
        dev_proc = run_adb(adb_path, ["devices"])
        if dev_proc.returncode != 0:
            raise RuntimeError(f"`adb devices` failed: {dev_proc.stderr.strip()}")
        devices = parse_adb_devices(dev_proc.stdout)
        serial = select_device(devices, requested=args.serial)

        # 2. Check /sdcard free space
        df_proc = run_adb(adb_path, ["shell", "df", "-k", "/sdcard"], serial=serial)
        if df_proc.returncode != 0:
            raise RuntimeError(f"`df /sdcard` failed: {df_proc.stderr.strip()}")
        total_bytes, free_bytes = parse_df_free_bytes(df_proc.stdout)

        # 3. Push atlas_android and chmod +x
        push_proc = run_adb(
            adb_path, ["push", str(args.binary), REMOTE_BINARY], serial=serial
        )
        if push_proc.returncode != 0:
            raise RuntimeError(
                f"`adb push` failed: {push_proc.stderr.strip() or push_proc.stdout.strip()}"
            )
        chmod_proc = run_adb(
            adb_path, ["shell", "chmod", "+x", REMOTE_BINARY], serial=serial
        )
        if chmod_proc.returncode != 0:
            raise RuntimeError(f"`chmod +x` failed: {chmod_proc.stderr.strip()}")

        # 4. Run scan directly on phone storage
        scan_cmd = (
            f"{shlex.quote(REMOTE_BINARY)} "
            f"--root {shlex.quote(args.remote_dir)} "
            f"--out {shlex.quote(REMOTE_SNAPSHOT)}"
        )
        scan_proc = run_adb(adb_path, ["shell", scan_cmd], serial=serial, timeout=600)
        if scan_proc.returncode != 0:
            raise RuntimeError(
                f"On-device scan failed (exit {scan_proc.returncode}): "
                f"{scan_proc.stderr.strip() or scan_proc.stdout.strip()}"
            )

        # 5. Pull compressed .jsonl.gz snapshot
        args.out.parent.mkdir(parents=True, exist_ok=True)
        pull_proc = run_adb(
            adb_path, ["pull", REMOTE_SNAPSHOT, str(args.out)], serial=serial
        )
        if pull_proc.returncode != 0:
            raise RuntimeError(
                f"`adb pull` failed: {pull_proc.stderr.strip() or pull_proc.stdout.strip()}"
            )

        # 6. Load & print count + 5 sample entries
        _header, entries = load_snapshot(args.out)
        print(
            format_report(
                serial=serial,
                remote_dir=args.remote_dir,
                local_out=args.out,
                total_bytes=total_bytes,
                free_bytes=free_bytes,
                entries=entries,
            )
        )
        return 0
    except Exception as exc:  # pragma: no cover - CLI error boundary
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
