# Project Atlas — Software Requirements Specification (SRS v3.0)

**Workspace Root:** `D:\work\atlas`

## 1. Core Purpose & Design Principles

Project Atlas is a 100% free, local-first, cross-node Digital Asset Inventory, Similarity, Audit, and Offline AI-Assisted Organization system. Duplication is a symptom; lack of visibility and unified organization across disconnected devices and cloud accounts is the root problem.

| Principle | Practical Rule |
| --- | --- |
| **1. Organization-First** | Build complete cross-node visibility first (Phase 1), then solve organization and duplicate removal together in one unified Plan Engine (Phase 2). |
| **2. Generality Over Hardcoding** | Support **N** local devices, **N** Google Drives, and **N** Google Photos snapshot accounts via UUIDv4 `node_id`s and general `tags`/`policies`—zero hardcoded node names or app-specific columns. |
| **3. Controllable Nodes vs. Reference Snapshots** | Separate live, writable storage (`LOCAL_FS`, `LAN_AGENT`, `ANDROID_ADB`, `GDRIVE`) from read-only snapshot sources (`GPHOTOS_TAKEOUT`). |
| **4. Right Expert Tool Per Node** | Compiled **C++20** for constrained/local nodes (`Adi-PC`, `Mobile ADB`, `Laptop` hasher); **Python 3.12+ & Native Qt 6** for the Master App; local **RTX 4050** for offline AI. |
| **5. Independent Silo Verification First** | Every silo connector is built and verified standalone (**Step 0**) before integrating into the Master DB and GUI. |

## 2. Target Environment Baseline

| Node Class | Current Baseline | Confirmed Environment | Phase 1 (Read-Only) | Phase 2 (Organize & Clean) |
| --- | --- | --- | --- | --- |
| **Controllable — Master** | Laptop | Acer Predator Helios Neo 16 (i5-13500HX, RTX 4050 6 GB, 16 GB RAM, Win 11 26H2) | Local C++20 scan + hosts Master DB, GUI & AI | Full read/write/move/quarantine |
| **Controllable — Legacy PC** | Adi-PC | Core 2 Duo E7300, 2 GB DDR2, 512 GB HDD, Win 7 Ultimate SP1 x64, 100 Mbps Realtek FE NIC | Local C++20 static scanner + Readiness Probe (Cat 6 LAN; offline `.jsonl.gz` fallback) | Verified move/copy/quarantine over Cat 6 LAN |
| **Controllable — Mobile** | Vivo T3x | Android 14 (Funtouch OS), USB 2.0 ADB | C++20 ARM64 binary executed via USB ADB | Verified push/pull/quarantine over USB ADB |
| **Controllable — Cloud Drives** | Drive Account 1 (\~50 GB), Drive Account 2 (\~15 GB) *(scalable to N)* | 5 TB Google Pro accounts | Drive API v3 metadata (`sha256Checksum`, `md5Checksum`, folder tree) — 0 file downloads | Drive API move/rename/upload/trash |
| **Snapshot-Only Reference** | Google Photos Acct 1 & Acct 2 *(scalable to N)* | Original Quality, Backup OFF on main | Takeout-to-Drive + HTTP `206` Range ZIP Central Directory index | Read-only presence reference + optional targeted extraction of Photos-only items |

## 3. Functional Requirements

### FR-1: Scoped Multi-Node Indexing & Universal Fingerprinting

* Scans only user-whitelisted archive folders per local node, personal (`'me' in owners`) folders per Google Drive account, and Takeout ZIP indexes per Google Photos account. Skips OS/dev junk (`.git`, `node_modules`, `$RECYCLE.BIN`, `.tmp`, `thumbs.db`).
* Computes `byte_size + SHA-256 + MD5 + CRC32` in one sequential read locally; fetches `SHA-256 + MD5` from Drive API; extracts `byte_size + CRC32` from Takeout ZIP Central Directories.
* **File Tiers:**
  * `Tier 1` (Primary): Images, Videos, PDFs.
  * `Tier 2` (Secondary): MS Office (`.docx`, `.xlsx`, `.pptx`, `.doc`, `.xls`, `.ppt`, `.csv`) and Google Workspace Native Docs/Sheets/Slides (`CLOUD_NATIVE`).
  * `Tier 3` (Other User Files): Archives, audio, text, etc. inside whitelisted folders.

### FR-2: Node-First Native Explorer UI with Cross-Node Presence Links

* Displays every node using its **exact original folder tree** inside a native Windows 11 Fluent desktop app (**Qt 6 / `PySide6-Fluent-Widgets`**, zero web/browser).
* Displays clickable inline presence pills (`[Drive Main] [Photos 1] [Adi-PC]`) next to every file row; clicking jumps directly to that copy on the other node.
* Includes a dedicated **Photos-Only** filter for items existing exclusively in `SNAPSHOT_ONLY` nodes.

### FR-3: 3-Level Equivalence Engine

1. **Level 1 — Exact Match (Phase 1):** Byte-identical `(byte_size, sha256)` or `(byte_size, crc32)` across any node.
2. **Level 2 — Rendered Visual & Text Similarity (Phase 1.5, Laptop-only):** Normalized PDF text hash + shared 64-bit `pHash` across **both Images and PDF Page 1** (catches `< 200 KB` portal-compressed files, `.jpg` ↔ `.pdf` conversions, and compressed chat copies).
3. **Level 3 — Re-Photographed / Semantic Similarity (Phase 2, Local RTX 4050):** Offline GPU embeddings (`OpenCLIP`/`SigLIP`) + optional local OCR to catch fresh camera photos/rescans of the same physical document taken in different years or lighting.

### FR-4: Fact-Only History Ledger

* Tracks exact verifiable facts across scan runs: `SEEN`, `GONE`, `ZERO_COPIES`, plus Atlas-executed Phase 2 actions (`PLAN_COPIED`, `PLAN_MOVED`, `QUARANTINED`).
* No speculative move/rename/modify guessing between periodic snapshots.

### FR-5: Lightweight Connection & Transfer Readiness Probe

* Compact in-memory top status bar in the Master UI backed by a lightweight probe on `Adi-PC` and ADB check on `Vivo T3x`: link status & speed, root reachability, free disk space, and live activity (`Idle`, `Scanning`, `Transferring`, `Verifying`).

### FR-6: Unified Organization, Copy Policies & Execution Planner (Phase 2)

* **Offline RTX 4050 AI Category Suggestions:** Proposes categories (*Nature, Sunrise, Sunset, Night, College, Friends, Memes, Documents, Private, etc.*) into a human-reviewable Suggestion Queue. Nothing moves without explicit approval.
* **Flexible Per-Category Copy Policies:** `min_copies`, `max_copies`, `required_nodes`, `forbidden_nodes` (e.g., `Private` blocked from cloud; `Mobile Favorites` pinned to Mobile).
* **Unified Plan Execution:** Compiles `COPY` (order 1) → `MOVE` (order 2) → `QUARANTINE` (order 3), preferring local links (`Laptop → Cat 6 Adi-PC → USB Mobile → Drive`), verifying live `SHA-256` before acting, and moving removed duplicates to `_ATLAS_QUARANTINE/` or Drive Trash.

## 4. Explicit Non-Goals

* No browser / WebView / Electron / Tauri UI.
* No silent auto-deletion or auto-moving.
* No treating Google Photos as a live writable node.
* No dedicated Android Kotlin APK.
* No paid APIs, Docker, or expiring cloud trials (AWS).
* No heavy compute (thumbnails, PDF rendering, AI) on `Adi-PC` or Mobile.
* No full-OS disk scanning or hardware/thermal monitoring.