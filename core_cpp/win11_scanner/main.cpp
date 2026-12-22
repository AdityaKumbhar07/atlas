// Milestone 1.3 — Production Win11 Multi-Threaded NVMe Scanner (atlas_win11.exe)
//
// Build (MSYS2 UCRT64):
//   g++ -std=c++20 -O2 -static -I../common main.cpp -lz -o ../../bin/atlas_win11.exe
//
// Modes:
//   --config <profile.json> --out <snap.jsonl.gz>
//   --root <path> --out <snap.jsonl.gz> [--node-id <uuid>] [--root-id <uuid>] [--cache <path>]
//
// Zero file deletion code (Phase 1 read-only lock).

#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0A00
#endif
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX

#include "atlas_common.hpp"
#include "hasher.hpp"

#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <iomanip>
#include <iostream>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

namespace {

using atlas::common::HashCache;
using atlas::common::ProfileConfig;
using atlas::common::RootCheckReport;
using atlas::common::RootConfig;
using atlas::common::SnapshotEntry;
using atlas::common::SnapshotWriter;

struct HandleGuard {
    HANDLE handle = INVALID_HANDLE_VALUE;
    explicit HandleGuard(HANDLE h) : handle(h) {}
    ~HandleGuard() {
        if (handle != INVALID_HANDLE_VALUE && handle != nullptr) CloseHandle(handle);
    }
    HandleGuard(const HandleGuard&) = delete;
    HandleGuard& operator=(const HandleGuard&) = delete;
    bool valid() const { return handle != INVALID_HANDLE_VALUE && handle != nullptr; }
};

struct FindGuard {
    HANDLE handle = INVALID_HANDLE_VALUE;
    explicit FindGuard(HANDLE h) : handle(h) {}
    ~FindGuard() {
        if (handle != INVALID_HANDLE_VALUE && handle != nullptr) FindClose(handle);
    }
    FindGuard(const FindGuard&) = delete;
    FindGuard& operator=(const FindGuard&) = delete;
    bool valid() const { return handle != INVALID_HANDLE_VALUE && handle != nullptr; }
};

std::string wide_to_utf8(const std::wstring& wide) {
    if (wide.empty()) return {};
    int needed = WideCharToMultiByte(
        CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), nullptr, 0, nullptr, nullptr);
    if (needed <= 0) return {};
    std::string out(static_cast<std::size_t>(needed), '\0');
    WideCharToMultiByte(
        CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), out.data(), needed, nullptr, nullptr);
    return out;
}

std::wstring utf8_to_wide(const std::string& utf8) {
    return atlas::common::utf8_to_wide_common(utf8);
}

std::wstring normalize_sep(std::wstring p) {
    for (wchar_t& ch : p) {
        if (ch == L'/') ch = L'\\';
    }
    return p;
}

bool is_drive_root(const std::wstring& p) {
    if (p.size() == 3 && p[1] == L':' && p[2] == L'\\') return true;
    if (p.size() == 7 && p.rfind(L"\\\\?\\", 0) == 0 && p[5] == L':' && p[6] == L'\\') return true;
    return false;
}

std::wstring trim_trailing_slash(std::wstring p) {
    while (p.size() > 1 && p.back() == L'\\' && !is_drive_root(p)) p.pop_back();
    return p;
}

std::wstring to_extended_path(const std::wstring& input) {
    std::wstring p = normalize_sep(input);
    if (p.rfind(L"\\\\?\\", 0) == 0) return trim_trailing_slash(p);
    DWORD needed = GetFullPathNameW(p.c_str(), 0, nullptr, nullptr);
    std::wstring full = p;
    if (needed > 0) {
        std::wstring buf(static_cast<std::size_t>(needed), L'\0');
        DWORD written = GetFullPathNameW(p.c_str(), needed, buf.data(), nullptr);
        if (written > 0 && written < needed) {
            buf.resize(written);
            full = std::move(buf);
        }
    }
    if (full.rfind(L"\\\\?\\", 0) == 0) return trim_trailing_slash(full);
    if (full.rfind(L"\\\\", 0) == 0) return trim_trailing_slash(L"\\\\?\\UNC\\" + full.substr(2));
    return trim_trailing_slash(L"\\\\?\\" + full);
}

std::wstring strip_extended_prefix(const std::wstring& p) {
    if (p.rfind(L"\\\\?\\UNC\\", 0) == 0) return L"\\\\" + p.substr(8);
    if (p.rfind(L"\\\\?\\", 0) == 0) return p.substr(4);
    return p;
}

std::wstring join_path(const std::wstring& base, const std::wstring& child) {
    if (base.empty()) return child;
    if (base.back() == L'\\') return base + child;
    return base + L'\\' + child;
}

std::string make_parent_dir_posix(const std::wstring& root_ext, const std::wstring& dir_ext) {
    if (dir_ext.size() <= root_ext.size()) return "";
    std::wstring rel = dir_ext.substr(root_ext.size());
    while (!rel.empty() && rel.front() == L'\\') rel.erase(rel.begin());
    for (wchar_t& ch : rel) {
        if (ch == L'\\') ch = L'/';
    }
    return wide_to_utf8(rel);
}

std::wstring parent_dir_w(const std::wstring& p) {
    if (is_drive_root(p)) return p;
    std::wstring s = trim_trailing_slash(p);
    std::size_t pos = s.find_last_of(L'\\');
    if (pos == std::wstring::npos) return L"";
    std::wstring parent = s.substr(0, pos);
    if (parent.size() == 2 && parent[1] == L':') parent.push_back(L'\\');
    return parent;
}

bool paths_equal_ci(const std::wstring& a, const std::wstring& b) {
    std::wstring na = trim_trailing_slash(normalize_sep(a));
    std::wstring nb = trim_trailing_slash(normalize_sep(b));
    return _wcsicmp(na.c_str(), nb.c_str()) == 0;
}

std::pair<std::wstring, std::string> find_atlas_volume_anchor(
    const std::wstring& plain_root, const std::wstring& vol_root) {
    std::wstring cur = trim_trailing_slash(normalize_sep(plain_root));
    std::wstring stop = trim_trailing_slash(normalize_sep(vol_root));
    for (int depth = 0; depth < 64 && !cur.empty(); ++depth) {
        std::string uuid = atlas::common::read_atlas_volume_uuid(wide_to_utf8(cur));
        if (!uuid.empty()) return {cur, uuid};
        if (paths_equal_ci(cur, stop)) break;
        std::wstring up = parent_dir_w(cur);
        if (up.empty() || paths_equal_ci(up, cur)) break;
        cur = std::move(up);
    }
    return {vol_root, ""};
}

std::int64_t filetime_to_ns(const FILETIME& ft) {
    std::uint64_t ticks = (static_cast<std::uint64_t>(ft.dwHighDateTime) << 32) |
                          static_cast<std::uint64_t>(ft.dwLowDateTime);
    return static_cast<std::int64_t>(ticks * 100ULL);
}

std::string format_systemtime_iso(const SYSTEMTIME& st) {
    char buf[32];
    std::snprintf(buf, sizeof(buf), "%04u-%02u-%02uT%02u:%02u:%02uZ",
                  st.wYear, st.wMonth, st.wDay, st.wHour, st.wMinute, st.wSecond);
    return std::string(buf);
}

std::string filetime_to_iso_utc(const FILETIME& ft) {
    SYSTEMTIME st{};
    if (!FileTimeToSystemTime(&ft, &st)) return "1970-01-01T00:00:00Z";
    return format_systemtime_iso(st);
}

std::string now_iso_utc() {
    SYSTEMTIME st{};
    GetSystemTime(&st);
    return format_systemtime_iso(st);
}

RootCheckReport probe_root(const RootConfig& rc) {
    RootCheckReport rep;
    rep.root_id = rc.root_id;
    rep.path = rc.path;
    std::wstring root_ext = to_extended_path(utf8_to_wide(rc.path));
    DWORD attrs = GetFileAttributesW(root_ext.c_str());
    rep.reachable = (attrs != INVALID_FILE_ATTRIBUTES) && ((attrs & FILE_ATTRIBUTE_DIRECTORY) != 0);

    std::wstring plain_root = strip_extended_prefix(root_ext);
    wchar_t vol_path_buf[MAX_PATH * 4]{};
    std::wstring vol_root;
    if (GetVolumePathNameW(plain_root.c_str(), vol_path_buf, static_cast<DWORD>(std::size(vol_path_buf)))) {
        vol_root = vol_path_buf;
    } else if (plain_root.size() >= 3 && plain_root[1] == L':') {
        vol_root = plain_root.substr(0, 3);
    } else {
        vol_root = plain_root;
    }

    std::wstring vol_ext = to_extended_path(vol_root);
    if (!vol_ext.empty() && vol_ext.back() != L'\\') vol_ext.push_back(L'\\');

    DWORD serial = 0, max_comp = 0, fs_flags = 0;
    if (GetVolumeInformationW(vol_ext.c_str(), nullptr, 0, &serial, &max_comp, &fs_flags, nullptr, 0)) {
        char buf[16];
        std::snprintf(buf, sizeof(buf), "%04X-%04X", (serial >> 16) & 0xFFFFu, serial & 0xFFFFu);
        rep.volume_id = buf;
    }

    auto [anchor_w, vol_uuid] = find_atlas_volume_anchor(plain_root, vol_root);
    rep.mount_point = wide_to_utf8(anchor_w);
    rep.volume_fingerprint = atlas::common::make_volume_fingerprint(vol_uuid, rep.volume_id);
    if (!rc.scope_rel_dir.empty()) {
        rep.scope_rel_dir = atlas::common::normalize_posix_rel_path(rc.scope_rel_dir);
    } else {
        std::wstring anchor_ext = to_extended_path(anchor_w);
        rep.scope_rel_dir = make_parent_dir_posix(anchor_ext, root_ext);
    }
    rep.case_sensitive = false;

    ULARGE_INTEGER avail{}, total{}, total_free{};
    if (GetDiskFreeSpaceExW(vol_ext.c_str(), &avail, &total, &total_free)) {
        rep.free_bytes = avail.QuadPart;
        rep.total_bytes = total.QuadPart;
    }
    return rep;
}

bool hash_file_single_pass(
    const std::wstring& full_ext_path,
    std::uint64_t expected_size,
    std::int64_t expected_mtime_ns,
    std::vector<std::uint8_t>& read_buf,
    atlas::hash::HashResult& out,
    bool& out_mid_write) {
    out_mid_write = false;
    HandleGuard file(CreateFileW(
        full_ext_path.c_str(),
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr,
        OPEN_EXISTING,
        FILE_FLAG_SEQUENTIAL_SCAN,
        nullptr));
    if (!file.valid()) return false;

    BY_HANDLE_FILE_INFORMATION info_before{};
    if (!GetFileInformationByHandle(file.handle, &info_before)) return false;
    const std::uint64_t before_size =
        (static_cast<std::uint64_t>(info_before.nFileSizeHigh) << 32) |
        static_cast<std::uint64_t>(info_before.nFileSizeLow);
    const std::int64_t before_mtime_ns = filetime_to_ns(info_before.ftLastWriteTime);
    if (before_size != expected_size || before_mtime_ns != expected_mtime_ns) {
        out_mid_write = true;
        return false;
    }

    atlas::hash::SinglePassHasher hasher;
    while (true) {
        DWORD bytes_read = 0;
        if (!ReadFile(file.handle, read_buf.data(), static_cast<DWORD>(read_buf.size()), &bytes_read, nullptr)) {
            return false;
        }
        if (bytes_read == 0) break;
        hasher.update(read_buf.data(), bytes_read);
    }
    out = hasher.finalize();

    BY_HANDLE_FILE_INFORMATION info_after{};
    if (!GetFileInformationByHandle(file.handle, &info_after)) return false;
    const std::uint64_t after_size =
        (static_cast<std::uint64_t>(info_after.nFileSizeHigh) << 32) |
        static_cast<std::uint64_t>(info_after.nFileSizeLow);
    const std::int64_t after_mtime_ns = filetime_to_ns(info_after.ftLastWriteTime);
    if (after_size != before_size || after_mtime_ns != before_mtime_ns || out.byte_size != before_size) {
        out_mid_write = true;
        return false;
    }
    return true;
}

struct PendingFile {
    std::wstring full_path;
    std::string root_id;
    std::string parent_dir;
    std::string filename;
    std::string cache_key;
    std::string mtime_utc;
    std::uint64_t byte_size = 0;
    std::int64_t mtime_ns = 0;
};

std::vector<std::wstring> parse_windows_cmdline_w() {
    const wchar_t* p = GetCommandLineW();
    std::vector<std::wstring> args;
    while (*p != L'\0') {
        while (*p == L' ' || *p == L'\t') ++p;
        if (*p == L'\0') break;
        std::wstring arg;
        bool in_quotes = false;
        while (*p != L'\0') {
            if (*p == L'\\') {
                std::size_t slashes = 0;
                while (*p == L'\\') { ++slashes; ++p; }
                if (*p == L'"') {
                    arg.append(slashes / 2, L'\\');
                    if (slashes % 2 == 1) { arg.push_back(L'"'); ++p; }
                    else { in_quotes = !in_quotes; ++p; }
                } else {
                    arg.append(slashes, L'\\');
                }
            } else if (*p == L'"') {
                in_quotes = !in_quotes; ++p;
            } else if (!in_quotes && (*p == L' ' || *p == L'\t')) {
                break;
            } else {
                arg.push_back(*p); ++p;
            }
        }
        args.push_back(std::move(arg));
    }
    return args;
}

void print_usage() {
    std::cout << "Usage:\n"
              << "  atlas_win11.exe --config <profile.json> --out <snap.jsonl.gz>\n"
              << "  atlas_win11.exe --root <path> --out <snap.jsonl.gz> [--node-id <uuid>] [--root-id <uuid>] [--cache <path>]\n";
}

}  // namespace

int main() {
    auto args = parse_windows_cmdline_w();
    std::string config_path, root_arg, out_path, node_id_arg, root_id_arg, cache_arg, origin_id_arg;
    unsigned int threads = std::clamp(std::thread::hardware_concurrency(), 2u, 8u);

    for (std::size_t i = 1; i < args.size(); ++i) {
        std::wstring a = args[i];
        if (a == L"--help" || a == L"-h") { print_usage(); return 0; }
        else if (a == L"--config" && i + 1 < args.size()) config_path = wide_to_utf8(args[++i]);
        else if (a == L"--root" && i + 1 < args.size()) root_arg = wide_to_utf8(args[++i]);
        else if (a == L"--out" && i + 1 < args.size()) out_path = wide_to_utf8(args[++i]);
        else if (a == L"--node-id" && i + 1 < args.size()) node_id_arg = wide_to_utf8(args[++i]);
        else if (a == L"--root-id" && i + 1 < args.size()) root_id_arg = wide_to_utf8(args[++i]);
        else if (a == L"--origin-id" && i + 1 < args.size()) origin_id_arg = wide_to_utf8(args[++i]);
        else if (a == L"--cache" && i + 1 < args.size()) cache_arg = wide_to_utf8(args[++i]);
        else if (a == L"--threads" && i + 1 < args.size()) {
            threads = std::clamp<unsigned int>(static_cast<unsigned int>(std::stoi(wide_to_utf8(args[++i]))), 1u, 16u);
        } else {
            std::cerr << "Error: unknown argument: " << wide_to_utf8(a) << "\n";
            print_usage();
            return 1;
        }
    }

    if (out_path.empty() || (config_path.empty() && root_arg.empty())) {
        std::cerr << "Error: --out and either --config or --root are required.\n";
        print_usage();
        return 1;
    }

    ProfileConfig cfg;
    if (!config_path.empty()) {
        std::string cfg_text, err;
        if (!atlas::common::read_text_file_utf8(config_path, cfg_text) ||
            !atlas::common::load_profile_config(cfg_text, cfg, err)) {
            std::cerr << "Error loading profile config: " << err << "\n";
            return 1;
        }
    } else {
        cfg.node_id = node_id_arg.empty() ? "local-node" : node_id_arg;
        cfg.cache_path = cache_arg;
        cfg.roots.push_back(RootConfig{root_id_arg.empty() ? "local-root" : root_id_arg, root_arg, ""});
    }

    if (!origin_id_arg.empty()) cfg.origin_id = origin_id_arg;
    if (cfg.origin_id.empty()) cfg.origin_id = atlas::common::get_windows_machine_guid();

    std::string cache_path = cfg.cache_path.empty() ? (out_path + ".cache.jsonl") : cfg.cache_path;
    HashCache cache(cache_path);
    cache.load();

    std::vector<RootCheckReport> checked;
    for (const auto& rc : cfg.roots) checked.push_back(probe_root(rc));

    const std::string snapshot_uuid = atlas::common::generate_uuid_v4_common();
    const std::string captured_utc = now_iso_utc();

    SnapshotWriter writer;
    if (!writer.open(out_path) ||
        !writer.write_header(cfg.node_id, checked, cfg.origin_id, snapshot_uuid, captured_utc)) {
        std::cerr << "Error: failed opening snapshot or writing header.\n";
        return 1;
    }

    LARGE_INTEGER qpc_freq{}, t_start{};
    QueryPerformanceFrequency(&qpc_freq);
    QueryPerformanceCounter(&t_start);

    std::vector<PendingFile> to_hash;
    std::uint64_t files_seen = 0, cache_hits = 0, empty_files = 0, cloud_stubs = 0;
    std::uint64_t skipped_errors = 0, skipped_mid_write = 0, bytes_scanned = 0;

    for (std::size_t ri = 0; ri < cfg.roots.size(); ++ri) {
        const auto& rc = cfg.roots[ri];
        const auto& rep = checked[ri];
        if (!rep.reachable) continue;
        if (!rc.volume_fingerprint.empty() && !rep.volume_fingerprint.empty() &&
            rc.volume_fingerprint != rep.volume_fingerprint) continue;
        if (!rc.volume_id.empty() && !rep.volume_id.empty() &&
            rc.volume_id != rep.volume_id && rc.volume_id != rep.volume_fingerprint) continue;

        std::wstring root_ext = to_extended_path(utf8_to_wide(rc.path));
        std::wstring mount_ext = to_extended_path(utf8_to_wide(rep.mount_point.empty() ? rc.path : rep.mount_point));
        std::vector<std::wstring> dir_stack{root_ext};

        while (!dir_stack.empty()) {
            std::wstring current_dir = std::move(dir_stack.back());
            dir_stack.pop_back();

            std::wstring pattern = join_path(current_dir, L"*");
            WIN32_FIND_DATAW fd{};
            FindGuard finder(FindFirstFileExW(
                pattern.c_str(), FindExInfoBasic, &fd, FindExSearchNameMatch, nullptr, FIND_FIRST_EX_LARGE_FETCH));
            if (!finder.valid()) {
                if (GetLastError() != ERROR_FILE_NOT_FOUND) ++skipped_errors;
                continue;
            }

            // Emit volume-relative parent_dir
            const std::string parent_dir = make_parent_dir_posix(mount_ext, current_dir);
            const std::string current_dir_utf8 = wide_to_utf8(strip_extended_prefix(current_dir));

            do {
                const std::wstring wname = fd.cFileName;
                if (wname == L"." || wname == L"..") continue;

                const std::string name_utf8 = wide_to_utf8(wname);
                std::wstring full_path = join_path(current_dir, wname);
                if ((fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
                    // Always skip directory reparse points / junctions / symlinks
                    if ((fd.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) continue;
                    if (cfg.exclusions.is_excluded_dir(name_utf8, current_dir_utf8)) continue;
                    dir_stack.push_back(std::move(full_path));
                    continue;
                }

                if (cfg.exclusions.is_excluded_file(name_utf8)) continue;

                const std::uint64_t byte_size =
                    (static_cast<std::uint64_t>(fd.nFileSizeHigh) << 32) |
                    static_cast<std::uint64_t>(fd.nFileSizeLow);
                const std::int64_t mtime_ns = filetime_to_ns(fd.ftLastWriteTime);
                const std::string rel_path = parent_dir.empty() ? name_utf8 : (parent_dir + "/" + name_utf8);
                const std::string cache_key = rc.root_id + "|" + rel_path;
                const std::string mtime_utc = filetime_to_iso_utc(fd.ftLastWriteTime);

                // Cloud placeholder stubs (OneDrive/iCloud/Dropbox): record as CLOUD_STUB without opening/recalling
                if ((fd.dwFileAttributes & atlas::common::kCloudStubAttributes) != 0) {
                    SnapshotEntry e;
                    e.root_id = rc.root_id;
                    e.parent_dir = parent_dir;
                    e.filename = name_utf8;
                    e.ext = atlas::common::extract_ext_lower(name_utf8);
                    e.kind = "CLOUD_STUB";
                    e.tier = atlas::common::classify_tier(e.ext);
                    e.byte_size = byte_size;
                    e.mtime_utc = mtime_utc;
                    e.captured_utc = captured_utc;
                    writer.write_entry(e);
                    ++files_seen;
                    ++cloud_stubs;
                    continue;
                }

                // Skip non-cloud file symlinks / reparse points
                if ((fd.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) continue;

                if (byte_size == 0) {
                    SnapshotEntry e;
                    e.root_id = rc.root_id;
                    e.parent_dir = parent_dir;
                    e.filename = name_utf8;
                    e.ext = atlas::common::extract_ext_lower(name_utf8);
                    e.kind = "EMPTY";
                    e.tier = atlas::common::classify_tier(e.ext);
                    e.byte_size = 0;
                    e.sha256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
                    e.md5 = "d41d8cd98f00b204e9800998ecf8427e";
                    e.crc32 = "00000000";
                    e.mtime_utc = mtime_utc;
                    e.captured_utc = captured_utc;
                    writer.write_entry(e);
                    ++files_seen;
                    ++empty_files;
                    continue;
                }

                atlas::hash::HashResult hr;
                if (cache.lookup(cache_key, byte_size, mtime_ns, hr)) {
                    SnapshotEntry e;
                    e.root_id = rc.root_id;
                    e.parent_dir = parent_dir;
                    e.filename = name_utf8;
                    e.ext = atlas::common::extract_ext_lower(name_utf8);
                    e.kind = "BINARY";
                    e.tier = atlas::common::classify_tier(e.ext);
                    e.byte_size = hr.byte_size;
                    e.sha256 = hr.sha256_hex;
                    e.md5 = hr.md5_hex;
                    e.crc32 = hr.crc32_hex;
                    e.mtime_utc = mtime_utc;
                    e.captured_utc = captured_utc;
                    writer.write_entry(e);
                    ++files_seen;
                    ++cache_hits;
                    bytes_scanned += hr.byte_size;
                } else {
                    to_hash.push_back(PendingFile{
                        std::move(full_path), rc.root_id, parent_dir, name_utf8, cache_key, mtime_utc, byte_size, mtime_ns});
                }
            } while (FindNextFileW(finder.handle, &fd));
        }
    }

    // Multi-threaded NVMe hashing phase for cache misses
    std::atomic<std::size_t> next_idx{0};
    std::atomic<std::uint64_t> files_hashed{0}, bytes_hashed{0}, hash_errors{0}, mid_write_skips{0};
    std::mutex io_mtx;

    auto worker_fn = [&]() {
        std::vector<std::uint8_t> read_buf(atlas::common::kReadBufferSize);
        while (true) {
            std::size_t idx = next_idx.fetch_add(1);
            if (idx >= to_hash.size()) break;
            const auto& pf = to_hash[idx];
            atlas::hash::HashResult hr;
            bool mid_write = false;
            if (!hash_file_single_pass(pf.full_path, pf.byte_size, pf.mtime_ns, read_buf, hr, mid_write)) {
                if (mid_write) mid_write_skips.fetch_add(1);
                else hash_errors.fetch_add(1);
                continue;
            }
            SnapshotEntry e;
            e.root_id = pf.root_id;
            e.parent_dir = pf.parent_dir;
            e.filename = pf.filename;
            e.ext = atlas::common::extract_ext_lower(pf.filename);
            e.kind = (hr.byte_size == 0) ? "EMPTY" : "BINARY";
            e.tier = atlas::common::classify_tier(e.ext);
            e.byte_size = hr.byte_size;
            e.sha256 = hr.sha256_hex;
            e.md5 = hr.md5_hex;
            e.crc32 = hr.crc32_hex;
            e.mtime_utc = pf.mtime_utc;
            e.captured_utc = captured_utc;

            {
                std::lock_guard<std::mutex> lk(io_mtx);
                writer.write_entry(e);
                cache.put(pf.cache_key, hr.byte_size, pf.mtime_ns, hr);
            }
            files_hashed.fetch_add(1);
            bytes_hashed.fetch_add(hr.byte_size);
        }
    };

    const unsigned int spawn = std::min<unsigned int>(threads, static_cast<unsigned int>(std::max<std::size_t>(1, to_hash.size())));
    if (!to_hash.empty()) {
        std::vector<std::thread> pool;
        pool.reserve(spawn);
        for (unsigned int t = 0; t < spawn; ++t) pool.emplace_back(worker_fn);
        for (auto& th : pool) th.join();
    }

    cache.flush();
    if (!writer.finish()) {
        std::cerr << "Error: failed finalizing snapshot.\n";
        return 1;
    }

    files_seen += files_hashed.load();
    bytes_scanned += bytes_hashed.load();
    skipped_errors += hash_errors.load();
    skipped_mid_write += mid_write_skips.load();

    LARGE_INTEGER t_end{};
    QueryPerformanceCounter(&t_end);
    double elapsed_s = (qpc_freq.QuadPart > 0)
        ? static_cast<double>(t_end.QuadPart - t_start.QuadPart) / static_cast<double>(qpc_freq.QuadPart)
        : 0.0;

    std::cout << std::fixed << std::setprecision(3)
              << "{\"state\":\"done\",\"files_seen\":" << files_seen
              << ",\"files_hashed\":" << files_hashed.load()
              << ",\"cache_hits\":" << cache_hits
              << ",\"empty_files\":" << empty_files
              << ",\"cloud_stubs\":" << cloud_stubs
              << ",\"skipped_mid_write\":" << skipped_mid_write
              << ",\"skipped_errors\":" << skipped_errors
              << ",\"bytes_scanned\":" << bytes_scanned
              << ",\"bytes_hashed\":" << bytes_hashed.load()
              << ",\"elapsed_seconds\":" << elapsed_s << "}\n";
    return 0;
}
