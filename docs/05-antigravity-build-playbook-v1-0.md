# Project Atlas — Antigravity (Helium/Hydrogen) Build Playbook (v1.0)

**Workspace Root:** `D:\work\atlas`

## Antigravity Session Rules

1. **One milestone per chat.** Feed only the relevant doc section + the single milestone below.
2. **Contract-first testing.** Require a working CLI/pytest verification before closing a milestone.
3. **Zero silent schema edits.** Never alter `docs/03_LLD.md` tables without updating the doc first.
4. **Phase 1 Read-Only Lock.** Forbid `os.remove`, `shutil.rmtree`, `send2trash`, or Drive write scopes in Step 0 and Phase 1.

---

## Step 0 — Independent Silo Verification Probes (`D:\work\atlas\probes\`)

### Milestone 0.1 — `probes/probe_drive.py`

> Create `probes/probe_drive.py` using `google-api-python-client` and `google-auth-oauthlib`.
>
> 1. Accept `--account <label>` and `--secret <path>`. Store token at `data/tokens/probe_<label>.json`. Scope strictly `https://www.googleapis.com/auth/drive.readonly`.
> 2. Query `'me' in owners and trashed = false` requesting `nextPageToken, files(id, name, parents, mimeType, size, md5Checksum, sha256Checksum, modifiedTime, webViewLink)`.
> 3. Reconstruct full folder paths from `parents`.
> 4. Print total binary files, total Google native files, 5 sample binary files with path + `sha256Checksum` + `md5Checksum`, and total HTTP metadata bytes downloaded. Never download file contents.

### Milestone 0.2 — `probes/probe_takeout_zip.py`

> Create `probes/probe_takeout_zip.py` using `google-auth` + `httpx`.
>
> 1. Given `--token` and Drive `--file-id` of a `.zip`, fetch total size via Drive API metadata.
> 2. Send HTTP `Range` (`206 Partial Content`) to `https://www.googleapis.com/drive/v3/files/{id}?alt=media` for the last 65,536 bytes.
> 3. Parse EOCD (`0x06054b50`) AND Zip64 EOCD Locator (`0x07064b50`) + Zip64 EOCD (`0x06064b50`) to get `cd_offset` and `cd_size`.
> 4. Send a second `Range` request for `[cd_offset, cd_offset + cd_size - 1]` and parse all Central Directory entries (`0x02014b50`) in RAM (`filename`, `uncompressed_size`, `crc32` 8-char hex, DOS timestamp).
> 5. Print total entries, first 10 entries, and `total_bytes_downloaded` vs `zip_total_size`.

### Milestone 0.3 — `probes/probe_oldpc/main.cpp`

> Create `probes/probe_oldpc/main.cpp` compiled via MSYS2 `MINGW64`: `g++ -std=c++20 -O2 -static -static-libgcc -static-libstdc++ -D_WIN32_WINNT=0x0601 main.cpp -lz -lws2_32 -liphlpapi -o probe_oldpc.exe`
>
> 1. Include self-contained SHA-256 and MD5 + zlib `crc32()` in one sequential 64 KB buffered read.
> 2. Use Win32 Wide APIs (`FindFirstFileExW`, `CreateFileW`, `GetDiskFreeSpaceExW`, `GetVolumeInformationW`) with `\\?\` long-path prefix.
> 3. Single-threaded I/O. Accept `--root <path>` and `--out <snapshot.jsonl.gz>`.
> 4. Print Readiness Report (volume serial, free GB, NIC link speed via `GetAdaptersAddresses`) and write gzipped NDJSON matching `docs/02_HLD.md`.

### Milestone 0.4 — `probes/probe_mobile_adb.py` + `atlas_android`

> 1. Cross-compile the shared C++20 single-pass hasher (`SHA-256 + MD5 + CRC32`, POSIX `opendir`/`stat`, zlib `gzopen`) for Android ARM64 via Android NDK (`aarch64-linux-android28-clang++ -std=c++20 -O2 -static-libstdc++ -lz`).
> 2. Create `probes/probe_mobile_adb.py` that checks `adb devices`, checks `/sdcard` free space, pushes `atlas_android` to `/data/local/tmp/`, scans a test folder (flagging `.trashed-*` as `is_trashed: true`), pulls `.jsonl.gz`, and prints count + 5 sample entries.

---

## Phase 1 — Core Database, Ingestion & Native Qt 6 App

* **1.1 (`master_py/db/`):** Exact SQLite 3 (WAL) DDL from `docs/03_LLD.md` + UUID node/root CRUD + `pytest`.
* **1.2 (`master_py/engine/ingestor.py`):** Pure Set-Difference Ingestion Pipeline + Takeout upgrade bridge + `pytest` fixtures.
* **1.3 (`core_cpp/`):** Production `win7_agent` (`cpp-httplib` LAN + `--offline-scan` + 200-file cache checkpoints), `win11_scanner`, `android_scanner`.
* **1.4 (`master_py/connectors/`):** Multi-account Drive v3, Multi-account Takeout Range Reader, ADB Bridge, Win11 Local, `Adi-PC` LAN Client behind `BaseConnector`.
* **1.5 (`master_py/ui/`):** Native Qt 6 `FluentWindow` (`PySide6-Fluent-Widgets`): Top Readiness Strip, Node Explorer (folder tree + virtualized table + clickable presence pills + `Photos-Only` filter + Inspector), History Ledger, Nodes & Settings.
* **1.6 (`master_py/similarity/`):** Laptop WebP thumbnail cache + Level 2 similarity (`PyMuPDF` text hash + unified 64-bit `pHash` for Images & PDF Page 1) + Similarity Review UI.

## Phase 2 — Unified Offline AI Organization, Policies & Execution

* **2.1 (`master_py/ai/`):** Local RTX 4050 `OpenCLIP`/`SigLIP` embeddings + zero-shot tag suggestions + Level 3 re-photographed doc matching + AI Suggestion Queue UI.
* **2.2 (`master_py/engine/policy_eval.py`, `ui/`):** Tags & Copy Policies UI + compliance evaluator.
* **2.3 (`master_py/engine/plan_compiler.py`, `plan_executor.py`):** Unified `COPY` → `MOVE` → `QUARANTINE` executor with local-first routing, live `SHA-256` verification, `min_copies` guard, and Quarantine restore. Mandatory sandbox test before touching real files.
* **2.4 (`master_py/ai/ocr_helper.py`, optional):** On-demand local Ollama VLM/OCR (`Qwen3-VL-2B` / `glm-ocr`) for low-confidence scanned docs.