# Project Atlas — Native Qt 6 UI/UX Spec & Failure-Recovery Matrix (v1.0)

## 1. Visual Design System

* **Framework:** `PySide6` (Qt 6) + `PySide6-Fluent-Widgets` (`FluentWindow`). Zero browser/WebEngine/Electron/Tauri.
* **Theme:** Windows 11 Fluent Dark (default) + Light toggle, `Segoe UI Variable`, compact 28–32px table rows.
* **Persistent Top Readiness Strip (In-Memory State):** One status chip per registered node (`Green` Ready, `Amber` Active + %, `Gray` Disconnected/Snapshot, `Red` Error). Clicking opens the Readiness Drawer (link speed, mounted roots, free space, Sync Now).

## 2. Six Navigation Rail Views

1. **Node Explorer (Phase 1 Home):** Left node/folder tree mirroring each node's exact directory structure; Center virtualized `QTableView` (`Filename`, `Tier`, `Size`, `Modified`, clickable `Also On` presence pills); Right Inspector (thumbnail, path, `SHA-256`, copy list, read-only shortcuts: *Reveal in Explorer*, *Copy Path*, *Open in Drive*, *Search in Google Photos*, *Export CSV*). Filter chips: `All`, `Duplicates (2+)`, `Unique (1)`, `Photos-Only`, `Zero Copies`, `Empty`.
2. **Similarity Review (Phase 1.5 / 2):** Pending `similarity_pairs` list + side-by-side preview pane (Image or PDF Page 1) with `[Same Content]`, `[Different Files]`, `[Skip]`.
3. **Change History Ledger (Phase 1):** Filterable `history_events` table (`SEEN`, `GONE`, `ZERO_COPIES`, `QUARANTINED`, `PLAN_COPIED`, `PLAN_MOVED`).
4. **Tags & Copy Policies (Phase 2):** Manage category tags, `target_rel_dir`, and copy policies (`min_copies`, `max_copies`, `required_nodes`, `forbidden_nodes`) with compliance counts.
5. **AI Organizer & Action Plan (Phase 2):**
   * *Tab A (Offline RTX 4050 Queue):* Thumbnail review of AI category suggestions (`Approve` / `Change Tag` / `Reject` + confidence filter + folder exclusions).
   * *Tab B (Unified Action Plan):* Preview & execute `COPY` → `MOVE` → `QUARANTINE` queue with Dry Run, Pause/Abort, and Quarantine Restore.
6. **Nodes & Settings (Phase 1):** Add/edit UUID nodes, whitelisted `scan_roots`, junk-exclusion patterns, and `atlas.db` backup.

## 3. UI Threading Contract

* Main GUI thread: Qt rendering + indexed SQLite reads (`< 20 ms`) only.
* `QThreadPool` workers: All scans, ingestion, API/Range calls, thumbnails, PDF rendering, AI inference, and file transfers.

## 4. Failure-Recovery Matrix

| Failure Scenario | System Behavior | Recovery |
| --- | --- | --- |
| Power cut on `Adi-PC` mid-scan | Local hash cache flushes every 200 files / 500 MB. | Restart scan; cached files skip in seconds. |
| Cat 6 cable unplugged mid-transfer | Deletes `.atlas_part` temp file; marks item `FAILED`; never quarantines source. | Reconnect cable → click **Resume Plan**. |
| Partition unmounted during scan | `reachable: false` / `volume_id` mismatch skips diffing for that root (`PARTIAL`). | Mount drive and re-scan; zero false `GONE`. |
| USB dropped mid-ADB scan | Cleans `/data/local/tmp/*.part`; DB unchanged. | Reconnect USB → re-run. |
| File changed before Plan execution | Live `SHA-256 != expected_sha256` → `SKIPPED_MISMATCH`; file untouched. | Re-scan node and re-evaluate. |
| Drive OAuth expired / `429` rate limit | Auto token refresh + exponential backoff (2s–32s, max 5 retries). | Resumes from saved page token. |
| Takeout ZIP > 4 GB | Parses Zip64 EOCD Locator (`0x07064b50`) in 64 KB tail slice. | Handles 10 GB / 50 GB ZIPs cleanly. |
| Regret a Phase 2 Quarantine | File intact in `<root>/_ATLAS_QUARANTINE/<plan_id>/` or Drive Trash. | Click **Restore** in Atlas. |
| Master crash mid-ingestion | Single SQLite WAL transaction per root rolls back atomically. | Re-import snapshot cleanly. |