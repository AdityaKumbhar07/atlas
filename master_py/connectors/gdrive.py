"""Multi-account Google Drive API v3 read-only connector (Milestone 1.5B).

Hardening:
- Strictly uses https://www.googleapis.com/auth/drive.readonly.
- Anchors ``canonical_origin_id`` on ``drive.about.get(fields="user(permissionId,emailAddress)")``.
- Tags Drive shortcuts (``application/vnd.google-apps.shortcut``) as ``kind = 'SHORTCUT'``
  (excluded from binary duplicates).
- Supports both fast incremental sync (``changes.list``) and explicit full-reconcile sync
  (``full_reconcile=True``).
- Supports per-root targeted sync via ``target_root_id``.
"""

from __future__ import annotations

import gzip
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import google_auth_httplib2
import httplib2
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from master_py.connectors.base import BaseConnector, validate_root_for_connector

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
SHORTCUT_MIME_TYPE = "application/vnd.google-apps.shortcut"
GOOGLE_NATIVE_PREFIX = "application/vnd.google-apps."
DRIVE_QUERY = "'me' in owners and trashed = false"
DRIVE_FILE_FIELDS = (
    "id, name, parents, mimeType, size, md5Checksum, sha256Checksum, "
    "modifiedTime, webViewLink, thumbnailLink, trashed, "
    "shortcutDetails(targetId, targetMimeType)"
)
DRIVE_FIELDS = f"nextPageToken, files({DRIVE_FILE_FIELDS})"
CHANGES_FIELDS = (
    f"nextPageToken, newStartPageToken, "
    f"changes(fileId, removed, file({DRIVE_FILE_FIELDS}))"
)
PAGE_SIZE = 1000
MAX_RETRIES = 5

REPO_ROOT = Path(__file__).resolve().parents[2]
TOKENS_DIR = REPO_ROOT / "data" / "tokens"

_TIER1_EXTS = frozenset(
    {
        ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff",
        ".heic", ".heif", ".raw", ".cr2", ".nef", ".arw", ".dng", ".svg",
        ".avif", ".mp4", ".mov", ".mkv", ".avi", ".wmv", ".flv", ".webm",
        ".m4v", ".3gp", ".mts", ".m2ts", ".pdf",
    }
)
_TIER2_EXTS = frozenset({".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt", ".csv"})


def _classify_tier(ext_lower: str, is_native: bool = False) -> int:
    if is_native:
        return 2
    if ext_lower in _TIER1_EXTS:
        return 1
    if ext_lower in _TIER2_EXTS:
        return 2
    return 3


def _ext_lower(name: str) -> str:
    idx = name.rfind(".")
    if idx <= 0 or idx + 1 == len(name):
        return ""
    return name[idx:].lower()


def _assert_readonly_scopes(creds: Credentials) -> None:
    granted = set(creds.scopes or ())
    if granted and granted != set(SCOPES):
        raise RuntimeError(
            f"Refusing non-readonly Drive scopes: expected {SCOPES}, got {sorted(granted)}"
        )


def _retry_api(fn: Callable[[], Any]) -> Any:
    """Retry transient HTTP 429 / 5xx Drive errors with 2s..32s exponential backoff."""
    for attempt in range(MAX_RETRIES):
        try:
            return fn()
        except HttpError as exc:
            status = getattr(exc.resp, "status", None)
            if status in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES - 1:
                time.sleep(min(2 ** (attempt + 1), 32))
                continue
            raise


def reconstruct_parent_dirs(
    files: list[dict[str, Any]], root_id: str | None = None
) -> dict[str, str]:
    """Return ``file_id -> parent_dir`` (POSIX relative path without leading slash)."""
    by_id: dict[str, dict[str, Any]] = {f["id"]: f for f in files if f.get("id")}
    dir_cache: dict[str, str] = {}

    def resolve_full(fid: str, stack: set[str]) -> str:
        if fid in dir_cache:
            return dir_cache[fid]
        if fid in stack:
            return "<cycle>"
        entry = by_id.get(fid)
        if entry is None:
            return f"<external:{fid}>"
        name = entry.get("name") or f"<unnamed:{fid}>"
        parents = entry.get("parents") or []
        if not parents or (root_id and parents[0] == root_id):
            path = name
        else:
            parent_full = resolve_full(parents[0], stack | {fid})
            path = f"{parent_full}/{name}" if parent_full else name
        dir_cache[fid] = path
        return path

    out: dict[str, str] = {}
    for fid, entry in by_id.items():
        parents = entry.get("parents") or []
        if not parents or (root_id and parents[0] == root_id):
            out[fid] = ""
        else:
            out[fid] = resolve_full(parents[0], {fid})
    return out


def _build_drive_entry(
    f: dict[str, Any],
    *,
    root_id: str,
    parent_dir: str,
    captured_utc: str,
) -> dict[str, Any] | None:
    mime = f.get("mimeType") or ""
    if mime == FOLDER_MIME_TYPE:
        return None
    fid = str(f.get("id") or "")
    name = str(f.get("name") or "")
    is_shortcut = mime == SHORTCUT_MIME_TYPE
    is_native = (not is_shortcut) and mime.startswith(GOOGLE_NATIVE_PREFIX)

    if is_shortcut:
        size = 0
        kind = "SHORTCUT"
        ext = ""
    elif is_native:
        size = 0
        kind = "CLOUD_NATIVE"
        ext = ""
    else:
        size = int(f.get("size") or 0)
        kind = "EMPTY" if size == 0 else "BINARY"
        ext = _ext_lower(name)

    meta: dict[str, Any] = {"mime_type": mime}
    if f.get("webViewLink"):
        meta["web_view_link"] = f["webViewLink"]
    if f.get("thumbnailLink"):
        meta["thumbnail_link"] = f["thumbnailLink"]
    if is_shortcut and f.get("shortcutDetails"):
        meta["shortcut_details"] = dict(f["shortcutDetails"])

    entry: dict[str, Any] = {
        "type": "entry",
        "root_id": root_id,
        "remote_id": fid,
        "parent_dir": parent_dir,
        "filename": name,
        "ext": ext,
        "kind": kind,
        "tier": _classify_tier(ext, is_native=is_native),
        "byte_size": size,
        "sha256": None if (is_native or is_shortcut) else (f.get("sha256Checksum") or None),
        "md5": None if (is_native or is_shortcut) else (f.get("md5Checksum") or None),
        "crc32": None,
        "mtime_utc": f.get("modifiedTime") or captured_utc,
        "captured_utc": captured_utc,
        "is_trashed": bool(f.get("trashed", False)),
        "mime_type": mime,
        "meta_json": meta,
    }
    if is_shortcut:
        entry["native_ref"] = f"gdrive_shortcut:{fid}"
    elif is_native:
        entry["native_ref"] = f"gdrive:{fid}"
    return entry


class GDriveConnector(BaseConnector):
    """Multi-account Google Drive v3 connector (strictly read-only)."""

    def __init__(
        self,
        node: dict[str, Any],
        roots: list[dict[str, Any]],
        *,
        config: dict[str, Any] | None = None,
        service: Any = None,
        on_cursor_update: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(node, roots, config=config)
        self._injected_service = service
        self._on_cursor_update = on_cursor_update
        self.last_sync_cursor: str | None = None
        self.last_sync_mode: str | None = None
        self.origin_id: str | None = node.get("canonical_origin_id") or None

    def _token_path(self) -> Path:
        raw = self.config.get("token_path")
        if raw:
            return Path(raw)
        label = self.config.get("account_label") or self.node_id
        return TOKENS_DIR / f"probe_{label}.json"

    def _build_service(self) -> Any:
        if self._injected_service is not None:
            return self._injected_service
        token_path = self._token_path()
        secret_path = Path(self.config.get("secret_path") or (TOKENS_DIR / "client_secret.json"))

        creds: Credentials | None = None
        if token_path.exists():
            creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
            _assert_readonly_scopes(creds)

        if creds is None or not creds.valid:
            if creds is not None and creds.expired and creds.refresh_token:
                creds.refresh(Request())
                _assert_readonly_scopes(creds)
            else:
                if not secret_path.is_file():
                    raise FileNotFoundError(
                        f"OAuth token missing ({token_path}) and secret missing ({secret_path})"
                    )
                flow = InstalledAppFlow.from_client_secrets_file(str(secret_path), SCOPES)
                creds = flow.run_local_server(port=0)
                _assert_readonly_scopes(creds)
            token_path.parent.mkdir(parents=True, exist_ok=True)
            token_path.write_text(creds.to_json(), encoding="utf-8")

        http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=60))
        return build("drive", "v3", http=http, cache_discovery=False)

    def _fetch_account_origin(self, service: Any) -> tuple[str | None, str, dict[str, Any]]:
        about = _retry_api(
            lambda: service.about()
            .get(fields="storageQuota,user(permissionId,emailAddress)")
            .execute()
        )
        if not isinstance(about, dict):
            return self.origin_id, "", {}
        user = about.get("user") or {}
        perm_id = str(user.get("permissionId") or "").strip() or None
        email = str(user.get("emailAddress") or "").strip()
        quota = about.get("storageQuota") or {}
        return perm_id, email, quota

    def check_readiness(self) -> dict[str, Any]:
        token_path = self._token_path()
        if self._injected_service is None and not token_path.is_file():
            return {
                "node_id": self.node_id,
                "origin_id": self.origin_id,
                "ready": False,
                "status": "offline",
                "message": f"OAuth token missing: {token_path}",
                "link_speed": None,
                "roots": [],
            }
        try:
            service = self._build_service()
            perm_id, email, quota = self._fetch_account_origin(service)
            if perm_id:
                self.origin_id = perm_id
            limit = int(quota.get("limit") or 0)
            usage = int(quota.get("usage") or 0)
            free_b = max(limit - usage, 0) if limit else 0
            vol_fp = f"gdrive:{perm_id or self.node_id}"
            return {
                "node_id": self.node_id,
                "origin_id": perm_id,
                "ready": True,
                "status": "ready",
                "message": f"Google Drive ready ({email})" if email else "Google Drive ready",
                "link_speed": "HTTPS API",
                "roots": [
                    {
                        "root_id": r["root_id"],
                        "path": r["root_path"],
                        "volume_id": r.get("volume_id") or vol_fp,
                        "volume_fingerprint": vol_fp,
                        "reachable": True,
                        "free_bytes": free_b,
                        "total_bytes": limit,
                    }
                    for r in self.select_enabled_roots()
                ],
            }
        except Exception as exc:
            return {
                "node_id": self.node_id,
                "origin_id": self.origin_id,
                "ready": False,
                "status": "error",
                "message": str(exc),
                "link_speed": None,
                "roots": [],
            }

    def scan_to_snapshot(
        self,
        out_path: str | Path,
        *,
        target_root_id: str | None = None,
        full_reconcile: bool = False,
        progress_cb: Callable[[str], None] | None = None,
    ) -> Path:
        enabled_roots = self.select_enabled_roots(target_root_id)
        if not enabled_roots:
            raise ValueError(f"No enabled scan roots for Drive node {self.display_name!r}")
        for r in enabled_roots:
            err = validate_root_for_connector("GDRIVE", r["root_path"])
            if err:
                raise ValueError(f"Invalid GDRIVE root {r['root_path']!r}: {err}")
        primary_root = enabled_roots[0]
        root_id = primary_root["root_id"]
        base_cursor = None if full_reconcile else (primary_root.get("sync_cursor") or None)

        service = self._build_service()
        perm_id, _email, _quota = self._fetch_account_origin(service)
        if perm_id:
            self.origin_id = perm_id
        expected_origin = self.node.get("canonical_origin_id")
        if expected_origin and perm_id and perm_id != expected_origin:
            raise PermissionError(
                f"Drive account permissionId {perm_id!r} does not match node "
                f"canonical_origin_id {expected_origin!r}."
            )

        vol_fp = f"gdrive:{perm_id or self.node_id}"
        vol_id = primary_root.get("volume_id") or vol_fp

        root_info = _retry_api(lambda: service.files().get(fileId="root", fields="id").execute())
        drive_root_id = root_info.get("id") if isinstance(root_info, dict) else None

        captured_utc = datetime.now(timezone.utc).isoformat()
        snapshot_uuid = str(uuid.uuid4())
        entry_lines: list[str] = []
        removed_remote_ids: list[str] = []
        new_cursor: str | None = None

        if base_cursor:
            # Fast incremental sync via changes.list
            sync_mode = "incremental"
            page_token: str | None = str(base_cursor)
            changed_files: list[dict[str, Any]] = []
            removed_set: set[str] = set()
            page_num = 0
            while page_token:
                params: dict[str, Any] = {
                    "pageToken": page_token,
                    "fields": CHANGES_FIELDS,
                    "pageSize": PAGE_SIZE,
                    "spaces": "drive",
                    "includeRemoved": True,
                }
                resp = _retry_api(lambda p=params: service.changes().list(**p).execute())
                for ch in resp.get("changes") or []:
                    fid = str(ch.get("fileId") or "")
                    fobj = ch.get("file") or {}
                    if ch.get("removed") or fobj.get("trashed"):
                        if fid:
                            removed_set.add(fid)
                    elif fobj and fobj.get("mimeType") != FOLDER_MIME_TYPE:
                        changed_files.append(fobj)
                page_num += 1
                if progress_cb is not None:
                    progress_cb(f"{len(changed_files):,} changed • p{page_num}")
                if resp.get("newStartPageToken"):
                    new_cursor = str(resp["newStartPageToken"])
                page_token = resp.get("nextPageToken")

            removed_remote_ids = sorted(removed_set)
            parent_dirs = reconstruct_parent_dirs(changed_files, root_id=drive_root_id)
            for f in changed_files:
                fid = str(f.get("id") or "")
                ent = _build_drive_entry(
                    f,
                    root_id=root_id,
                    parent_dir=parent_dirs.get(fid, ""),
                    captured_utc=captured_utc,
                )
                if ent is not None:
                    entry_lines.append(json.dumps(ent))
        else:
            # Explicit or initial full-reconcile sync via files.list
            sync_mode = "full"
            files: list[dict[str, Any]] = []
            page_token = None
            page_num = 0
            while True:
                params = {
                    "q": DRIVE_QUERY,
                    "fields": DRIVE_FIELDS,
                    "pageSize": PAGE_SIZE,
                    "spaces": "drive",
                }
                if page_token:
                    params["pageToken"] = page_token
                resp = _retry_api(lambda p=params: service.files().list(**p).execute())
                files.extend(resp.get("files") or [])
                page_num += 1
                if progress_cb is not None:
                    progress_cb(f"{len(files):,} fetched • p{page_num}")
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break

            start_tok_resp = _retry_api(
                lambda: service.changes().getStartPageToken().execute()
            )
            new_cursor = str(start_tok_resp.get("startPageToken") or "") or None

            parent_dirs = reconstruct_parent_dirs(files, root_id=drive_root_id)
            for f in files:
                fid = str(f.get("id") or "")
                ent = _build_drive_entry(
                    f,
                    root_id=root_id,
                    parent_dir=parent_dirs.get(fid, ""),
                    captured_utc=captured_utc,
                )
                if ent is not None:
                    entry_lines.append(json.dumps(ent))

        self.last_sync_mode = sync_mode
        self.last_sync_cursor = new_cursor
        if new_cursor and self._on_cursor_update is not None:
            self._on_cursor_update(root_id, new_cursor)

        header: dict[str, Any] = {
            "type": "header",
            "schema_version": 1,
            "node_id": self.node_id,
            "snapshot_uuid": snapshot_uuid,
            "snapshot_utc": captured_utc,
            "sync_mode": sync_mode,
            "roots_checked": [
                {
                    "root_id": root_id,
                    "path": primary_root["root_path"],
                    "volume_id": vol_id,
                    "volume_fingerprint": vol_fp,
                    "mount_point": primary_root["root_path"],
                    "scope_rel_dir": "",
                    "reachable": True,
                    "free_bytes": 0,
                }
            ],
        }
        if perm_id:
            header["origin_id"] = perm_id
        if base_cursor:
            header["base_cursor"] = str(base_cursor)
        if new_cursor:
            header["new_cursor"] = new_cursor
        if removed_remote_ids:
            header["removed_remote_ids"] = removed_remote_ids

        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(
            gzip.compress(("\n".join([json.dumps(header)] + entry_lines) + "\n").encode("utf-8"))
        )
        return dest
