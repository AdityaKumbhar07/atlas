"""Milestone 0.1 — Standalone Google Drive read-only metadata probe.

Read-only lock: strictly uses https://www.googleapis.com/auth/drive.readonly,
never downloads file contents, and never modifies local or remote files.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import google_auth_httplib2
import httplib2
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
GOOGLE_NATIVE_PREFIX = "application/vnd.google-apps."
DRIVE_QUERY = "'me' in owners and trashed = false"
DRIVE_FIELDS = (
    "nextPageToken, "
    "files(id, name, parents, mimeType, size, md5Checksum, sha256Checksum, "
    "modifiedTime, webViewLink)"
)
PAGE_SIZE = 1000
SAMPLE_COUNT = 5
VALID_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]+$")

REPO_ROOT = Path(__file__).resolve().parent.parent
TOKENS_DIR = REPO_ROOT / "data" / "tokens"


class ByteCountingHttp(httplib2.Http):
    """httplib2.Http subclass that totals HTTP response body bytes received."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.total_bytes = 0
        self.request_count = 0

    def request(
        self,
        uri: str,
        method: str = "GET",
        body: Any = None,
        headers: dict[str, str] | None = None,
        redirections: int = httplib2.DEFAULT_MAX_REDIRECTS,
        connection_type: Any = None,
    ) -> tuple[httplib2.Response, bytes]:
        response, content = super().request(
            uri,
            method=method,
            body=body,
            headers=headers,
            redirections=redirections,
            connection_type=connection_type,
        )
        self.request_count += 1
        if content:
            self.total_bytes += len(content)
        return response, content


def validate_account_label(label: str) -> str:
    """Ensure account label cannot traverse outside data/tokens/."""
    if not label or label in {".", ".."} or not VALID_LABEL_RE.match(label):
        raise ValueError(
            f"Invalid --account label {label!r}: use only letters, digits, '.', '_', or '-'."
        )
    return label


def token_path_for_account(label: str, tokens_dir: Path = TOKENS_DIR) -> Path:
    """Return the token file path for the given account label."""
    safe_label = validate_account_label(label)
    return tokens_dir / f"probe_{safe_label}.json"


def _assert_readonly_scopes(creds: Credentials) -> None:
    """Fail closed if loaded or granted credentials include non-readonly scopes."""
    granted = set(creds.scopes or ())
    if granted and granted != set(SCOPES):
        raise RuntimeError(
            f"Refusing non-readonly scopes: expected {SCOPES}, got {sorted(granted)}"
        )


def load_credentials(account: str, secret_path: Path, tokens_dir: Path = TOKENS_DIR) -> Credentials:
    """Load, refresh, or interactively authorize read-only Drive credentials."""
    token_path = token_path_for_account(account, tokens_dir=tokens_dir)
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
                raise FileNotFoundError(f"OAuth client secret file not found: {secret_path}")
            flow = InstalledAppFlow.from_client_secrets_file(str(secret_path), SCOPES)
            creds = flow.run_local_server(port=0)
            _assert_readonly_scopes(creds)

        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json(), encoding="utf-8")

    return creds


def fetch_all_owned_metadata(service: Any) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch metadata for all non-trashed files owned by 'me' plus My Drive root ID."""
    root_info = service.files().get(fileId="root", fields="id").execute()
    root_id: str | None = root_info.get("id") if isinstance(root_info, dict) else None

    files: list[dict[str, Any]] = []
    page_token: str | None = None

    while True:
        params: dict[str, Any] = {
            "q": DRIVE_QUERY,
            "fields": DRIVE_FIELDS,
            "pageSize": PAGE_SIZE,
            "spaces": "drive",
        }
        if page_token:
            params["pageToken"] = page_token

        response = service.files().list(**params).execute()
        files.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break

    return files, root_id


def reconstruct_paths(
    files: list[dict[str, Any]],
    root_id: str | None = None,
) -> dict[str, str]:
    """Reconstruct full POSIX-style Drive paths from parent references."""
    by_id: dict[str, dict[str, Any]] = {
        entry["id"]: entry for entry in files if entry.get("id")
    }
    cache: dict[str, str] = {}

    def resolve(file_id: str, stack: set[str]) -> str:
        if file_id in cache:
            return cache[file_id]
        if file_id in stack:
            return "/<cycle>"

        entry = by_id.get(file_id)
        if entry is None:
            return f"/<external:{file_id}>"

        name = entry.get("name") or f"<unnamed:{file_id}>"
        parents = entry.get("parents") or []

        if not parents:
            path = f"/{name}"
        else:
            parent_id = parents[0]
            if root_id and parent_id == root_id:
                path = f"/{name}"
            else:
                parent_path = resolve(parent_id, stack | {file_id})
                path = f"{parent_path.rstrip('/')}/{name}"

        cache[file_id] = path
        return path

    for file_id in by_id:
        resolve(file_id, set())

    return cache


def classify_files(files: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Split Drive entries into binary files, Google native files, and folder count."""
    binary_files: list[dict[str, Any]] = []
    native_files: list[dict[str, Any]] = []
    folder_count = 0

    for entry in files:
        mime = entry.get("mimeType") or ""
        if mime == FOLDER_MIME_TYPE:
            folder_count += 1
        elif mime.startswith(GOOGLE_NATIVE_PREFIX):
            native_files.append(entry)
        else:
            binary_files.append(entry)

    return binary_files, native_files, folder_count


def format_report(
    account: str,
    files: list[dict[str, Any]],
    paths: dict[str, str],
    metadata_bytes: int,
    request_count: int = 0,
    sample_count: int = SAMPLE_COUNT,
) -> str:
    """Format the Milestone 0.1 probe summary report."""
    binary_files, native_files, folder_count = classify_files(files)
    lines = [
        f"Account: {account}",
        f"Total binary files: {len(binary_files)}",
        f"Total Google native files: {len(native_files)}",
        f"Total folders: {folder_count}",
        f"Total HTTP metadata bytes downloaded: {metadata_bytes} ({metadata_bytes / 1024:.2f} KiB across {request_count} requests)",
        f"Sample binary files (up to {sample_count}):",
    ]

    samples = binary_files[:sample_count]
    if not samples:
        lines.append("  (none)")
    else:
        for idx, entry in enumerate(samples, start=1):
            file_id = entry.get("id", "")
            path = paths.get(file_id, f"/{entry.get('name', '<unnamed>')}")
            sha256 = entry.get("sha256Checksum") or "<none>"
            md5 = entry.get("md5Checksum") or "<none>"
            lines.append(f"  {idx}. {path}")
            lines.append(f"     sha256Checksum: {sha256}")
            lines.append(f"     md5Checksum:    {md5}")

    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only Google Drive metadata probe (Milestone 0.1)."
    )
    parser.add_argument(
        "--account",
        required=True,
        help="Account label (stores token at data/tokens/probe_<label>.json).",
    )
    parser.add_argument(
        "--secret",
        required=True,
        type=Path,
        help="Path to the OAuth client secret JSON file.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        validate_account_label(args.account)
        creds = load_credentials(args.account, args.secret)
        counting_http = ByteCountingHttp()
        authed_http = google_auth_httplib2.AuthorizedHttp(creds, http=counting_http)
        service = build("drive", "v3", http=authed_http, cache_discovery=False)

        files, root_id = fetch_all_owned_metadata(service)
        paths = reconstruct_paths(files, root_id=root_id)
        print(
            format_report(
                account=args.account,
                files=files,
                paths=paths,
                metadata_bytes=counting_http.total_bytes,
                request_count=counting_http.request_count,
            )
        )
        return 0
    except Exception as exc:  # pragma: no cover - CLI error boundary
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
