"""Contract tests for Milestone 0.1 — probes/probe_drive.py."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PROBE_PATH = Path(__file__).resolve().parent / "probe_drive.py"


def _load_probe_module():
    spec = importlib.util.spec_from_file_location("probe_drive", PROBE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = _load_probe_module()


def test_readonly_scope_and_no_forbidden_calls() -> None:
    assert probe.SCOPES == ["https://www.googleapis.com/auth/drive.readonly"]

    source = PROBE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)

    forbidden_attrs = {"remove", "rmtree", "send2trash", "unlink", "get_media", "export_media"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in forbidden_attrs:
            pytest.fail(f"Forbidden attribute call found in probe_drive.py: {node.attr}")
        if isinstance(node, ast.Name) and node.id in forbidden_attrs:
            pytest.fail(f"Forbidden symbol found in probe_drive.py: {node.id}")


def test_account_label_validation_and_token_path(tmp_path: Path) -> None:
    assert probe.token_path_for_account("main", tokens_dir=tmp_path) == (
        tmp_path / "probe_main.json"
    )
    assert probe.token_path_for_account("acct-1_test.2", tokens_dir=tmp_path) == (
        tmp_path / "probe_acct-1_test.2.json"
    )

    for bad in ("", ".", "..", "../evil", "a/b", "a\\b", "foo bar"):
        with pytest.raises(ValueError):
            probe.token_path_for_account(bad, tokens_dir=tmp_path)


def test_assert_readonly_scopes_rejects_write_scope() -> None:
    creds = MagicMock()
    creds.scopes = ["https://www.googleapis.com/auth/drive"]
    with pytest.raises(RuntimeError, match="non-readonly"):
        probe._assert_readonly_scopes(creds)

    creds.scopes = ["https://www.googleapis.com/auth/drive.readonly"]
    probe._assert_readonly_scopes(creds)


def test_fetch_all_owned_metadata_paginates_with_exact_contract() -> None:
    calls: list[dict] = []

    page1 = {
        "nextPageToken": "tok-2",
        "files": [{"id": "f1", "name": "a.jpg", "mimeType": "image/jpeg"}],
    }
    page2 = {
        "files": [{"id": "f2", "name": "doc", "mimeType": "application/vnd.google-apps.document"}],
    }

    def fake_list(**kwargs):
        calls.append(kwargs)
        req = MagicMock()
        req.execute.return_value = page1 if "pageToken" not in kwargs else page2
        return req

    fake_get = MagicMock()
    fake_get.execute.return_value = {"id": "ROOT_ID"}

    files_resource = MagicMock()
    files_resource.list.side_effect = fake_list
    files_resource.get.return_value = fake_get

    service = MagicMock()
    service.files.return_value = files_resource

    files, root_id = probe.fetch_all_owned_metadata(service)

    assert root_id == "ROOT_ID"
    assert [f["id"] for f in files] == ["f1", "f2"]
    assert len(calls) == 2
    for call in calls:
        assert call["q"] == "'me' in owners and trashed = false"
        assert call["fields"] == (
            "nextPageToken, "
            "files(id, name, parents, mimeType, size, md5Checksum, sha256Checksum, "
            "modifiedTime, webViewLink)"
        )
    assert "pageToken" not in calls[0]
    assert calls[1]["pageToken"] == "tok-2"
    files_resource.get.assert_called_once_with(fileId="root", fields="id")
    files_resource.get_media.assert_not_called()


def test_reconstruct_paths_handles_nesting_root_external_and_cycles() -> None:
    files = [
        {
            "id": "dir1",
            "name": "Photos",
            "mimeType": "application/vnd.google-apps.folder",
            "parents": ["ROOT"],
        },
        {
            "id": "dir2",
            "name": "2026",
            "mimeType": "application/vnd.google-apps.folder",
            "parents": ["dir1"],
        },
        {
            "id": "img1",
            "name": "sunset.jpg",
            "mimeType": "image/jpeg",
            "parents": ["dir2"],
        },
        {
            "id": "orphan1",
            "name": "shared_parent_file.pdf",
            "mimeType": "application/pdf",
            "parents": ["EXT_PARENT"],
        },
        {
            "id": "root_noparent",
            "name": "notes.txt",
            "mimeType": "text/plain",
        },
        {
            "id": "cycA",
            "name": "A",
            "mimeType": "application/vnd.google-apps.folder",
            "parents": ["cycB"],
        },
        {
            "id": "cycB",
            "name": "B",
            "mimeType": "application/vnd.google-apps.folder",
            "parents": ["cycA"],
        },
    ]

    paths = probe.reconstruct_paths(files, root_id="ROOT")

    assert paths["dir1"] == "/Photos"
    assert paths["dir2"] == "/Photos/2026"
    assert paths["img1"] == "/Photos/2026/sunset.jpg"
    assert paths["orphan1"] == "/<external:EXT_PARENT>/shared_parent_file.pdf"
    assert paths["root_noparent"] == "/notes.txt"
    assert "<cycle>" in paths["cycA"]
    assert "<cycle>" in paths["cycB"]


def test_classify_and_format_report_samples_and_bytes() -> None:
    files = [
        {"id": "folder1", "name": "Docs", "mimeType": "application/vnd.google-apps.folder"},
        {"id": "n1", "name": "Sheet", "mimeType": "application/vnd.google-apps.spreadsheet"},
        {"id": "n2", "name": "Doc", "mimeType": "application/vnd.google-apps.document"},
    ]
    for i in range(7):
        files.append(
            {
                "id": f"b{i}",
                "name": f"file{i}.bin",
                "mimeType": "application/octet-stream",
                "parents": ["folder1"],
                "sha256Checksum": f"sha256_{i}" if i != 1 else None,
                "md5Checksum": f"md5_{i}",
            }
        )

    paths = probe.reconstruct_paths(files)
    report = probe.format_report(
        account="main",
        files=files,
        paths=paths,
        metadata_bytes=4096,
        request_count=2,
    )

    assert "Total binary files: 7" in report
    assert "Total Google native files: 2" in report
    assert "Total folders: 1" in report
    assert "Total HTTP metadata bytes downloaded: 4096" in report
    assert "/Docs/file0.bin" in report
    assert "sha256Checksum: sha256_0" in report
    assert "md5Checksum:    md5_0" in report
    assert "sha256Checksum: <none>" in report
    assert "/Docs/file4.bin" in report
    assert "/Docs/file5.bin" not in report


def test_byte_counting_http_accumulates_response_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    http = probe.ByteCountingHttp()

    def fake_super_request(self, uri, **kwargs):
        return {"status": "200"}, b'{"files":[]}'

    monkeypatch.setattr(probe.httplib2.Http, "request", fake_super_request)
    http.request("https://www.googleapis.com/drive/v3/files")
    http.request("https://www.googleapis.com/drive/v3/files?pageToken=abc")

    assert http.request_count == 2
    assert http.total_bytes == 24
