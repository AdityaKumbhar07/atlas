# Project Atlas — System Architecture, Tech Stack & Wire Protocol (HLD v2.0)

**Workspace Root:** `D:\work\atlas`

## 1. Hub-and-Spoke Topology

* **Master Hub (Laptop, Win 11 26H2):** Hosts the native Qt 6 UI, Python Master Core, SQLite 3 (WAL) database, Cloud Connectors, Similarity Engine, and Phase 2 RTX 4050 AI Engine. Only the Master Core ever writes to `atlas.db`.
* **Controllable Spokes:** `atlas_win11.exe` (local subprocess), `atlas_win7.exe` (Cat 6 static LAN HTTP + offline `.jsonl.gz` fallback), `atlas_android` (USB ADB), and Multi-Account Google Drive API v3.
* **Snapshot-Only Sources:** Multi-Account Google Photos Takeout ZIPs read remotely via HTTP `206 Partial Content` Range requests.

## 2. Verified Tech Stack

| Layer | Technology | Build / Runtime Rule |
| --- | --- | --- |
| **Desktop GUI** | Python 3.12+ + `PySide6` + `PySide6-Fluent-Widgets` | Native Qt 6 widgets in `D:\work\atlas\.venv` (zero browser/WebView). |
| **Database** | SQLite 3 (WAL Mode) | Built-in Python `sqlite3`, stored at `D:\work\atlas\data\atlas.db`. |
| **Old PC Agent (`atlas_win7.exe`)** | C++20 static binary | MSYS2 `MINGW64` (MSVCRT): `g++ -std=c++20 -O2 -static -static-libgcc -static-libstdc++ -D_WIN32_WINNT=0x0601`. Zero external DLLs, 1 sequential I/O thread, < 32 MB RAM, UTF-16 Win32 `\\?\` long paths. |
| **Laptop Scanner (`atlas_win11.exe`)** | C++20 native binary | MSYS2 `UCRT64` (same shared C++20 core, multi-threaded NVMe hashing). |
| **Mobile Scanner (`atlas_android`)** | C++20 ARM64 static binary | Android NDK (`aarch64-linux-android28-clang++ -std=c++20 -O2 -static-libstdc++ -lz`), executed via `adb`. |
| **Cloud & Media** | `google-api-python-client`, `google-auth-oauthlib`, `httpx`, `PyMuPDF`, `Pillow`, `imagehash` | Installed in `.venv`. |
| **Offline AI (Phase 2)** | PyTorch CUDA (RTX 4050 6 GB) + `open_clip` + optional Ollama (`Qwen3-VL-2B` / `glm-ocr`) | Installed only in Phase 2. |

## 3. Direct Cat 6 Static LAN & Pre-Cable Fallback (`atlas_win7.exe`)

* **Static IPv4 (No Router Needed, Gateway Blank):**
  * Laptop Ethernet NIC: `192.168.50.1` / `255.255.255.0`
  * `Adi-PC` Ethernet NIC (`Realtek PCIe FE` 100 Mbps): `192.168.50.2` / `255.255.255.0`
* **Local HTTP Server (`192.168.50.2:7420`, `cpp-httplib`, header `X-Atlas-Token`):**
  * `GET /ready` (P1): Link speed, mounted drives, free bytes, root reachability, current worker state.
  * `POST /scan/start` (P1): Starts single-threaded sequential cached scan (checkpointed every 200 files / 500 MB).
  * `GET /scan/status` (P1): Live scan progress.
  * `GET /scan/snapshot` (P1): Streams `.jsonl.gz` snapshot (\~3–10 MB, transfers in < 1s at 100 Mbps).
  * `GET /file?path=...` (P2): Streams verified file to Laptop over Cat 6.
  * `POST /ops/execute` (P2): Executes approved local `MOVE` / `QUARANTINE` after live `SHA-256` verification.
* **Offline Fallback (Before Cat 6 Arrives):** `atlas_win7.exe --offline-scan --config profile.json --out snapshot.jsonl.gz` writes the exact same snapshot format for manual import.

## 4. Mobile USB ADB Protocol (`adb_bridge.py`)

1. `adb devices` + `df /sdcard` + folder check for Readiness Strip.
2. Push `atlas_android` once to `/data/local/tmp/atlas_android` (`chmod +x`).
3. Run scan directly on phone storage; flag `.trashed-*` with `is_trashed: true`; cache `(rel_path, byte_size, mtime_ns)`.
4. `adb pull` compressed `.jsonl.gz` snapshot into Master Ingestor.

## 5. Multi-Account Google Drive & Takeout Range Protocols

* **Google Drive (`drive_connector.py`):** One OAuth token per account under `data/tokens/`. Phase 1 uses `drive.readonly` strictly. Queries `'me' in owners and trashed = false` (excludes Shared With Me). Reconstructs full folder paths from `parents`, stores `changes.list` `startPageToken` for incremental re-scans, and emits Google Docs/Sheets/Slides as `CLOUD_NATIVE`.
* **Google Photos Takeout (`takeout_connector.py`):** Reads Takeout `.zip` files placed in Drive via **"Add to Drive"**. Uses two HTTP `206 Partial Content` `Range` requests per ZIP:
  1. Last 65,536 bytes → parse EOCD / Zip64 EOCD Locator to find `cd_offset` and `cd_size`.
  2. `[cd_offset, cd_offset + cd_size - 1]` → parse every Central Directory entry (`path`, `filename`, `uncompressed_size`, `crc32`, timestamp) in RAM.
  * Collapses Takeout album double-exports `(filename, uncompressed_size, crc32)` into one entry with `meta_json.albums`.

## 6. Unified Snapshot Wire Format (`.jsonl.gz`)

Streamable gzipped NDJSON (1 JSON object per line):

* **Line 1 (`header`):** `schema_version`, `node_id` (UUIDv4), `roots_checked` (`root_id`, `path`, `volume_id`, `reachable`, `free_bytes`).
* **Lines 2..N (`entry`):** `root_id`, `remote_id` (`""` locally; Drive `fileId` on Drive), `parent_dir`, `filename`, `ext`, `kind` (`BINARY`/`CLOUD_NATIVE`/`EMPTY`), `tier` (`1`/`2`/`3`), `byte_size`, `sha256`, `md5`, `crc32`, `mtime_utc`, `captured_utc`, `is_trashed`, `meta_json`.

## 7. Repository Layout (`D:\work\atlas`)

```text
D:\work\atlas\
├── docs\                   # 01_SRS.md .. 05_PLAYBOOK.md
├── probes\                 # Step 0 standalone verification tools
│   ├── probe_drive.py
│   ├── probe_takeout_zip.py
│   ├── probe_mobile_adb.py
│   └── probe_oldpc\
├── core_cpp\               # Shared C++20 single-pass hasher + node agents
│   ├── common\
│   ├── win7_agent\
│   ├── win11_scanner\
│   └── android_scanner\
├── master_py\              # Laptop Master App (Python 3.12+)
│   ├── db\
│   ├── engine\
│   ├── connectors\
│   ├── similarity\
│   ├── ai\
│   └── ui\
└── data\                   # Runtime state (gitignored: atlas.db, tokens\, thumbs\)
```