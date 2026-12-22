// Milestone 1.3 — Production Win7 SP1 x64 Scanner & LAN Agent (atlas_win7.exe)
//
// Build (MSYS2 MINGW64):
//   g++ -std=c++20 -O2 -static -static-libgcc -static-libstdc++ \
//       -D_WIN32_WINNT=0x0601 -I../common main.cpp -lz -lws2_32 -liphlpapi -o ../../bin/atlas_win7.exe
//
// Modes:
//   --offline-scan --config <profile.json> --out <snap.jsonl.gz>
//   --serve --port 7420 --token <secret> --config <profile.json>
//
// Constraints:
//   - Strictly 1 sequential I/O thread during scanning, < 32 MB RAM target
//   - UTF-16 Win32 W APIs + \\?\ long-path prefix
//   - Local hash cache checkpointed every 200 files or 500 MB hashed
//   - Zero file deletion code (Phase 1 read-only lock)

#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0601
#endif
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#define CPPHTTPLIB_THREAD_POOL_COUNT 2

#include "httplib.h"
#include "atlas_common.hpp"
#include "hasher.hpp"

#include <iphlpapi.h>
#include <wincrypt.h>

#include <algorithm>
#include <array>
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

using atlas::common::ExclusionFilter;
using atlas::common::HashCache;
using atlas::common::ProfileConfig;
using atlas::common::RootCheckReport;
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

bool constant_time_eq(const std::string& a, const std::string& b) {
    if (a.size() != b.size()) return false;
    unsigned char diff = 0;
    for (std::size_t i = 0; i < a.size(); ++i) {
        diff |= static_cast<unsigned char>(a[i] ^ b[i]);
    }
    return diff == 0;
}

struct NicInfo {
    std::string name;
    std::string type;
    std::uint64_t tx_bps = 0;
    std::uint64_t rx_bps = 0;
    bool up = false;
};

std::string adapter_type_name(ULONG if_type) {
    switch (if_type) {
        case IF_TYPE_ETHERNET_CSMACD: return "Ethernet";
        case IF_TYPE_IEEE80211:       return "Wi-Fi";
        default:                      return "Other";
    }
}

std::vector<NicInfo> probe_nics() {
    std::vector<NicInfo> results;
    ULONG flags = GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST | GAA_FLAG_SKIP_DNS_SERVER;
    ULONG buf_len = 15 * 1024;
    std::vector<std::uint8_t> buffer(buf_len);
    DWORD ret = ERROR_BUFFER_OVERFLOW;
    for (int attempt = 0; attempt < 4; ++attempt) {
        auto* addrs = reinterpret_cast<PIP_ADAPTER_ADDRESSES>(buffer.data());
        ret = GetAdaptersAddresses(AF_UNSPEC, flags, nullptr, addrs, &buf_len);
        if (ret == ERROR_BUFFER_OVERFLOW) {
            buffer.resize(buf_len);
            continue;
        }
        break;
    }
    if (ret != NO_ERROR) return results;

    for (auto* a = reinterpret_cast<PIP_ADAPTER_ADDRESSES>(buffer.data()); a != nullptr; a = a->Next) {
        if (a->IfType == IF_TYPE_SOFTWARE_LOOPBACK || a->IfType == IF_TYPE_TUNNEL) continue;
        NicInfo nic;
        nic.name = a->FriendlyName ? wide_to_utf8(a->FriendlyName) : "(unnamed)";
        nic.type = adapter_type_name(a->IfType);
        nic.tx_bps = a->TransmitLinkSpeed;
        nic.rx_bps = a->ReceiveLinkSpeed;
        nic.up = (a->OperStatus == IfOperStatusUp);
        results.push_back(std::move(nic));
    }
    return results;
}

RootCheckReport probe_root(const atlas::common::RootConfig& rc) {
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
    } else {
        rep.volume_id = "";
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
    DWORD& out_error,
    bool& out_mid_write) {
    out_error = 0;
    out_mid_write = false;
    HandleGuard file(CreateFileW(
        full_ext_path.c_str(),
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr,
        OPEN_EXISTING,
        FILE_FLAG_SEQUENTIAL_SCAN,
        nullptr));
    if (!file.valid()) {
        out_error = GetLastError();
        return false;
    }

    BY_HANDLE_FILE_INFORMATION info_before{};
    if (!GetFileInformationByHandle(file.handle, &info_before)) {
        out_error = GetLastError();
        return false;
    }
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
            out_error = GetLastError();
            return false;
        }
        if (bytes_read == 0) break;
        hasher.update(read_buf.data(), bytes_read);
    }
    out = hasher.finalize();

    BY_HANDLE_FILE_INFORMATION info_after{};
    if (!GetFileInformationByHandle(file.handle, &info_after)) {
        out_error = GetLastError();
        return false;
    }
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

struct ScanStats {
    std::string state = "idle";  // idle | scanning | done | error
    std::uint64_t files_seen = 0;
    std::uint64_t files_hashed = 0;
    std::uint64_t cache_hits = 0;
    std::uint64_t empty_files = 0;
    std::uint64_t skipped_errors = 0;
    std::uint64_t skipped_mid_write = 0;
    std::uint64_t bytes_scanned = 0;
    std::uint64_t bytes_hashed = 0;
    double elapsed_seconds = 0.0;
    bool snapshot_ready = false;
    std::string snapshot_path;
    std::string error;
};

bool run_sequential_scan(
    const ProfileConfig& cfg,
    const std::string& out_path_utf8,
    ScanStats& live,
    std::mutex* live_mtx) {
    auto update_live = [&](auto&& fn) {
        if (live_mtx) {
            std::lock_guard<std::mutex> lk(*live_mtx);
            fn(live);
        } else {
            fn(live);
        }
    };

    LARGE_INTEGER qpc_freq{}, t_start{};
    QueryPerformanceFrequency(&qpc_freq);
    QueryPerformanceCounter(&t_start);

    update_live([&](ScanStats& s) {
        s = ScanStats{};
        s.state = "scanning";
        s.snapshot_path = out_path_utf8;
    });

    std::string cache_path = cfg.cache_path.empty() ? (out_path_utf8 + ".cache.jsonl") : cfg.cache_path;
    HashCache cache(cache_path);
    cache.load();

    std::vector<RootCheckReport> checked;
    checked.reserve(cfg.roots.size());
    for (const auto& rc : cfg.roots) {
        checked.push_back(probe_root(rc));
    }

    const std::string captured_utc = now_iso_utc();
    const std::string snapshot_uuid = atlas::common::generate_uuid_v4_common();
    const std::string origin_id = cfg.origin_id.empty()
        ? atlas::common::get_windows_machine_guid()
        : cfg.origin_id;

    SnapshotWriter writer;
    if (!writer.open(out_path_utf8)) {
        update_live([](ScanStats& s) {
            s.state = "error";
            s.error = "Failed to open output snapshot for writing";
        });
        return false;
    }
    if (!writer.write_header(cfg.node_id, checked, origin_id, snapshot_uuid, captured_utc)) {
        update_live([](ScanStats& s) {
            s.state = "error";
            s.error = "Failed to write snapshot header";
        });
        return false;
    }

    std::vector<std::uint8_t> read_buf(atlas::common::kReadBufferSize);

    for (std::size_t ri = 0; ri < cfg.roots.size(); ++ri) {
        const auto& rc = cfg.roots[ri];
        const auto& rep = checked[ri];
        if (!rep.reachable) continue;
        if (!rc.volume_fingerprint.empty() && !rep.volume_fingerprint.empty() &&
            rc.volume_fingerprint != rep.volume_fingerprint) {
            continue;
        }
        if (!rc.volume_id.empty() && !rep.volume_id.empty() &&
            rc.volume_id != rep.volume_id && rc.volume_id != rep.volume_fingerprint) {
            continue;
        }

        std::wstring root_ext = to_extended_path(utf8_to_wide(rc.path));
        std::wstring mount_ext = to_extended_path(utf8_to_wide(rep.mount_point.empty() ? rc.path : rep.mount_point));
        std::vector<std::wstring> dir_stack;
        dir_stack.push_back(root_ext);

        while (!dir_stack.empty()) {
            std::wstring current_dir = std::move(dir_stack.back());
            dir_stack.pop_back();

            std::wstring pattern = join_path(current_dir, L"*");
            WIN32_FIND_DATAW fd{};
            FindGuard finder(FindFirstFileExW(
                pattern.c_str(), FindExInfoBasic, &fd, FindExSearchNameMatch, nullptr, FIND_FIRST_EX_LARGE_FETCH));
            if (!finder.valid()) {
                if (GetLastError() != ERROR_FILE_NOT_FOUND) {
                    update_live([](ScanStats& s) { ++s.skipped_errors; });
                }
                continue;
            }

            const std::string parent_dir = make_parent_dir_posix(mount_ext, current_dir);
            const std::string current_dir_utf8 = wide_to_utf8(strip_extended_prefix(current_dir));

            do {
                const std::wstring wname = fd.cFileName;
                if (wname == L"." || wname == L"..") continue;

                const std::string name_utf8 = wide_to_utf8(wname);
                std::wstring full_path = join_path(current_dir, wname);

                if ((fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
                    if ((fd.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) continue;
                    if (cfg.exclusions.is_excluded_dir(name_utf8, current_dir_utf8)) continue;
                    dir_stack.push_back(std::move(full_path));
                    continue;
                }

                if (cfg.exclusions.is_excluded_file(name_utf8)) continue;
                if ((fd.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) continue;

                const std::uint64_t byte_size =
                    (static_cast<std::uint64_t>(fd.nFileSizeHigh) << 32) |
                    static_cast<std::uint64_t>(fd.nFileSizeLow);
                const std::int64_t mtime_ns = filetime_to_ns(fd.ftLastWriteTime);
                const std::string rel_path = parent_dir.empty() ? name_utf8 : (parent_dir + "/" + name_utf8);
                const std::string cache_key = rc.root_id + "|" + rel_path;

                atlas::hash::HashResult hr;
                bool hit = false;
                if (byte_size == 0) {
                    hr.byte_size = 0;
                    hr.sha256_hex = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
                    hr.md5_hex = "d41d8cd98f00b204e9800998ecf8427e";
                    hr.crc32_hex = "00000000";
                } else if (cache.lookup(cache_key, byte_size, mtime_ns, hr)) {
                    hit = true;
                } else {
                    DWORD file_err = 0;
                    bool mid_write = false;
                    if (!hash_file_single_pass(full_path, byte_size, mtime_ns, read_buf, hr, file_err, mid_write)) {
                        update_live([mid_write](ScanStats& s) {
                            if (mid_write) ++s.skipped_mid_write;
                            else ++s.skipped_errors;
                        });
                        continue;
                    }
                    cache.put(cache_key, byte_size, mtime_ns, hr);
                }

                SnapshotEntry entry;
                entry.root_id = rc.root_id;
                entry.parent_dir = parent_dir;
                entry.filename = name_utf8;
                entry.ext = atlas::common::extract_ext_lower(name_utf8);
                entry.kind = (hr.byte_size == 0) ? "EMPTY" : "BINARY";
                entry.tier = atlas::common::classify_tier(entry.ext);
                entry.byte_size = hr.byte_size;
                entry.sha256 = hr.sha256_hex;
                entry.md5 = hr.md5_hex;
                entry.crc32 = hr.crc32_hex;
                entry.mtime_utc = filetime_to_iso_utc(fd.ftLastWriteTime);
                entry.captured_utc = captured_utc;
                entry.is_trashed = false;

                if (!writer.write_entry(entry)) {
                    cache.flush();
                    update_live([](ScanStats& s) {
                        s.state = "error";
                        s.error = "Failed writing snapshot entry";
                    });
                    return false;
                }

                update_live([&](ScanStats& s) {
                    ++s.files_seen;
                    s.bytes_scanned += hr.byte_size;
                    if (hr.byte_size == 0) {
                        ++s.empty_files;
                    } else if (hit) {
                        ++s.cache_hits;
                    } else {
                        ++s.files_hashed;
                        s.bytes_hashed += hr.byte_size;
                    }
                });
            } while (FindNextFileW(finder.handle, &fd));
        }
    }

    cache.flush();
    if (!writer.finish()) {
        update_live([](ScanStats& s) {
            s.state = "error";
            s.error = "Failed finalizing gzipped snapshot";
        });
        return false;
    }

    LARGE_INTEGER t_end{};
    QueryPerformanceCounter(&t_end);
    double elapsed_s = (qpc_freq.QuadPart > 0)
        ? static_cast<double>(t_end.QuadPart - t_start.QuadPart) / static_cast<double>(qpc_freq.QuadPart)
        : 0.0;

    update_live([&](ScanStats& s) {
        s.state = "done";
        s.elapsed_seconds = elapsed_s;
        s.snapshot_ready = true;
    });
    return true;
}

std::string build_ready_json(const ProfileConfig& cfg, const ScanStats& st) {
    std::ostringstream oss;
    oss << "{\"node_id\":\"" << atlas::common::json_escape(cfg.node_id) << "\""
        << ",\"state\":\"" << st.state << "\""
        << ",\"nics\":[";
    auto nics = probe_nics();
    for (std::size_t i = 0; i < nics.size(); ++i) {
        if (i > 0) oss << ",";
        oss << "{\"name\":\"" << atlas::common::json_escape(nics[i].name) << "\""
            << ",\"type\":\"" << nics[i].type << "\""
            << ",\"up\":" << (nics[i].up ? "true" : "false")
            << ",\"tx_bps\":" << nics[i].tx_bps
            << ",\"rx_bps\":" << nics[i].rx_bps << "}";
    }
    oss << "],\"roots\":[";
    for (std::size_t i = 0; i < cfg.roots.size(); ++i) {
        if (i > 0) oss << ",";
        RootCheckReport r = probe_root(cfg.roots[i]);
        oss << "{\"root_id\":\"" << atlas::common::json_escape(r.root_id) << "\""
            << ",\"path\":\"" << atlas::common::json_escape(r.path) << "\""
            << ",\"volume_id\":\"" << atlas::common::json_escape(r.volume_id) << "\""
            << ",\"reachable\":" << (r.reachable ? "true" : "false")
            << ",\"free_bytes\":" << r.free_bytes
            << ",\"total_bytes\":" << r.total_bytes << "}";
    }
    oss << "]}";
    return oss.str();
}

std::string build_status_json(const ScanStats& st) {
    std::ostringstream oss;
    oss << std::fixed << std::setprecision(3)
        << "{\"state\":\"" << st.state << "\""
        << ",\"files_seen\":" << st.files_seen
        << ",\"files_hashed\":" << st.files_hashed
        << ",\"cache_hits\":" << st.cache_hits
        << ",\"empty_files\":" << st.empty_files
        << ",\"skipped_errors\":" << st.skipped_errors
        << ",\"skipped_mid_write\":" << st.skipped_mid_write
        << ",\"bytes_scanned\":" << st.bytes_scanned
        << ",\"bytes_hashed\":" << st.bytes_hashed
        << ",\"elapsed_seconds\":" << st.elapsed_seconds
        << ",\"snapshot_ready\":" << (st.snapshot_ready ? "true" : "false")
        << ",\"error\":\"" << atlas::common::json_escape(st.error) << "\"}";
    return oss.str();
}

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

std::string get_exe_dir_utf8() {
    wchar_t buf[MAX_PATH * 4]{};
    DWORD n = GetModuleFileNameW(nullptr, buf, static_cast<DWORD>(std::size(buf)));
    if (n == 0 || n >= std::size(buf)) return ".";
    std::wstring full(buf, n);
    std::size_t slash = full.find_last_of(L"\\/");
    if (slash == std::wstring::npos) return ".";
    return wide_to_utf8(full.substr(0, slash));
}

void pause_before_exit() {
    std::cout << "\nPress Enter to close..." << std::flush;
    std::string dummy;
    std::getline(std::cin, dummy);
}

std::string simple_uuid_v4() {
    std::array<std::uint8_t, 16> bytes{};
    HCRYPTPROV prov = 0;
    if (CryptAcquireContextW(&prov, nullptr, nullptr, PROV_RSA_FULL, CRYPT_VERIFYCONTEXT | CRYPT_SILENT)) {
        CryptGenRandom(prov, static_cast<DWORD>(bytes.size()), bytes.data());
        CryptReleaseContext(prov, 0);
    } else {
        std::uint64_t seed = static_cast<std::uint64_t>(GetTickCount64());
        seed ^= static_cast<std::uint64_t>(GetCurrentProcessId()) << 32;
        for (std::size_t i = 0; i < bytes.size(); ++i) {
            seed = seed * 6364136223846793005ULL + 1442695040888963407ULL;
            bytes[i] = static_cast<std::uint8_t>(seed >> 56);
        }
    }
    bytes[6] = static_cast<std::uint8_t>((bytes[6] & 0x0F) | 0x40);
    bytes[8] = static_cast<std::uint8_t>((bytes[8] & 0x3F) | 0x80);
    char out[40];
    std::snprintf(out, sizeof(out),
        "%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x",
        bytes[0], bytes[1], bytes[2], bytes[3], bytes[4], bytes[5], bytes[6], bytes[7],
        bytes[8], bytes[9], bytes[10], bytes[11], bytes[12], bytes[13], bytes[14], bytes[15]);
    return std::string(out);
}

bool write_text_file_utf8(const std::string& path_utf8, const std::string& content) {
    std::wstring wp = utf8_to_wide(path_utf8);
    FILE* fp = _wfopen(wp.c_str(), L"wb");
    if (!fp) return false;
    std::size_t written = std::fwrite(content.data(), 1, content.size(), fp);
    std::fclose(fp);
    return written == content.size();
}

void print_usage() {
    std::cout << "Usage:\n"
              << "  atlas_win7.exe                                       (interactive menu)\n"
              << "  atlas_win7.exe --offline-scan --config <profile.json> --out <snap.jsonl.gz>\n"
              << "  atlas_win7.exe --serve --port 7420 --token <secret> --config <profile.json>\n";
}

}  // namespace

int main() {
    auto args = parse_windows_cmdline_w();
    bool interactive = (args.size() <= 1);
    bool mode_offline = false;
    bool mode_serve = false;
    int port = 7420;
    std::string host = "0.0.0.0";
    std::string token;
    std::string config_path;
    std::string out_path;

    if (interactive) {
        std::string exe_dir = get_exe_dir_utf8();
        config_path = exe_dir + "\\config.json";
        out_path = exe_dir + "\\snap.jsonl.gz";

        std::cout << "=== Project Atlas - Win7 Agent ===\n"
                  << "Folder: " << exe_dir << "\n\n";

        std::string test_cfg;
        if (!atlas::common::read_text_file_utf8(config_path, test_cfg)) {
            std::cout << "No config.json found in this folder.\n"
                      << "Type a folder path to scan (example: D:\\Photos) and press Enter:\n> " << std::flush;
            std::string folder;
            std::getline(std::cin, folder);
            while (!folder.empty() && (folder.front() == '"' || folder.front() == ' ')) folder.erase(folder.begin());
            while (!folder.empty() && (folder.back() == '"' || folder.back() == ' ' || folder.back() == '\r')) folder.pop_back();
            if (folder.empty()) {
                std::cout << "Cancelled.\n";
                pause_before_exit();
                return 0;
            }
            std::ostringstream cfg_json;
            cfg_json << "{\n"
                     << "  \"node_id\": \"" << simple_uuid_v4() << "\",\n"
                     << "  \"cache_path\": \"" << atlas::common::json_escape(exe_dir + "\\cache.jsonl") << "\",\n"
                     << "  \"roots\": [\n"
                     << "    {\n"
                     << "      \"root_id\": \"" << simple_uuid_v4() << "\",\n"
                     << "      \"path\": \"" << atlas::common::json_escape(folder) << "\"\n"
                     << "    }\n"
                     << "  ]\n"
                     << "}\n";
            if (!write_text_file_utf8(config_path, cfg_json.str())) {
                std::cerr << "Error: could not write " << config_path << "\n";
                pause_before_exit();
                return 1;
            }
            std::cout << "Created " << config_path << "\n\n";
        }

        std::cout << "Choose an option:\n"
                  << "  1) Offline Scan (writes snap.jsonl.gz)\n"
                  << "  2) Start LAN Server (port 7420, token: test123)\n"
                  << "  3) Exit\n> " << std::flush;
        std::string choice;
        std::getline(std::cin, choice);
        if (choice == "1") {
            mode_offline = true;
        } else if (choice == "2") {
            mode_serve = true;
            token = "test123";
        } else {
            return 0;
        }
    } else {
        for (std::size_t i = 1; i < args.size(); ++i) {
            std::wstring a = args[i];
            if (a == L"--help" || a == L"-h") { print_usage(); return 0; }
            else if (a == L"--offline-scan") mode_offline = true;
            else if (a == L"--serve") mode_serve = true;
            else if (a == L"--port" && i + 1 < args.size()) port = std::stoi(wide_to_utf8(args[++i]));
            else if (a == L"--host" && i + 1 < args.size()) host = wide_to_utf8(args[++i]);
            else if (a == L"--token" && i + 1 < args.size()) token = wide_to_utf8(args[++i]);
            else if (a == L"--config" && i + 1 < args.size()) config_path = wide_to_utf8(args[++i]);
            else if (a == L"--out" && i + 1 < args.size()) out_path = wide_to_utf8(args[++i]);
            else {
                std::cerr << "Error: unknown argument: " << wide_to_utf8(a) << "\n";
                print_usage();
                return 1;
            }
        }
    }

    if (mode_offline == mode_serve || config_path.empty()) {
        std::cerr << "Error: choose exactly one of --offline-scan or --serve, and pass --config.\n";
        print_usage();
        if (interactive) pause_before_exit();
        return 1;
    }

    std::string cfg_text;
    if (!atlas::common::read_text_file_utf8(config_path, cfg_text)) {
        std::cerr << "Error: cannot read config file: " << config_path << "\n";
        if (interactive) pause_before_exit();
        return 1;
    }
    ProfileConfig cfg;
    std::string cfg_err;
    if (!atlas::common::load_profile_config(cfg_text, cfg, cfg_err)) {
        std::cerr << "Error: invalid config JSON: " << cfg_err << "\n";
        if (interactive) pause_before_exit();
        return 1;
    }

    if (mode_offline) {
        if (out_path.empty()) {
            std::cerr << "Error: --out is required in --offline-scan mode.\n";
            if (interactive) pause_before_exit();
            return 1;
        }
        ScanStats stats;
        bool ok = run_sequential_scan(cfg, out_path, stats, nullptr);
        std::cout << build_status_json(stats) << "\n";
        if (interactive) pause_before_exit();
        return ok ? 0 : 1;
    }

    // --serve mode
    if (token.empty()) {
        std::cerr << "Error: --token is required in --serve mode.\n";
        return 1;
    }
    if (out_path.empty()) {
        out_path = (cfg.cache_path.empty() ? config_path : cfg.cache_path) + ".snapshot.jsonl.gz";
    }

    std::mutex stats_mtx;
    ScanStats stats;
    std::atomic<bool> scanning{false};
    std::thread worker;

    httplib::Server svr;
    auto check_auth = [&](const httplib::Request& req, httplib::Response& res) -> bool {
        auto provided = req.get_header_value("X-Atlas-Token");
        if (!constant_time_eq(provided, token)) {
            res.status = 401;
            res.set_content("{\"error\":\"unauthorized\"}", "application/json");
            return false;
        }
        return true;
    };

    svr.Get("/ready", [&](const httplib::Request& req, httplib::Response& res) {
        if (!check_auth(req, res)) return;
        ScanStats snap;
        {
            std::lock_guard<std::mutex> lk(stats_mtx);
            snap = stats;
        }
        res.set_content(build_ready_json(cfg, snap), "application/json");
    });

    svr.Post("/scan/start", [&](const httplib::Request& req, httplib::Response& res) {
        if (!check_auth(req, res)) return;
        bool expected = false;
        if (!scanning.compare_exchange_strong(expected, true)) {
            res.status = 409;
            res.set_content("{\"error\":\"scan already running\"}", "application/json");
            return;
        }
        if (worker.joinable()) worker.join();
        worker = std::thread([&]() {
            run_sequential_scan(cfg, out_path, stats, &stats_mtx);
            scanning.store(false);
        });
        res.status = 202;
        res.set_content("{\"status\":\"started\"}", "application/json");
    });

    svr.Get("/scan/status", [&](const httplib::Request& req, httplib::Response& res) {
        if (!check_auth(req, res)) return;
        ScanStats snap;
        {
            std::lock_guard<std::mutex> lk(stats_mtx);
            snap = stats;
        }
        res.set_content(build_status_json(snap), "application/json");
    });

    svr.Get("/scan/snapshot", [&](const httplib::Request& req, httplib::Response& res) {
        if (!check_auth(req, res)) return;
        bool ready = false;
        std::string snap_path;
        {
            std::lock_guard<std::mutex> lk(stats_mtx);
            ready = stats.snapshot_ready;
            snap_path = stats.snapshot_path;
        }
        if (!ready || snap_path.empty()) {
            res.status = 404;
            res.set_content("{\"error\":\"snapshot not ready\"}", "application/json");
            return;
        }
        std::wstring ws = utf8_to_wide(snap_path);
        HANDLE h = CreateFileW(ws.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, FILE_FLAG_SEQUENTIAL_SCAN, nullptr);
        if (h == INVALID_HANDLE_VALUE) {
            res.status = 404;
            res.set_content("{\"error\":\"snapshot file unreadable\"}", "application/json");
            return;
        }
        LARGE_INTEGER sz{};
        GetFileSizeEx(h, &sz);
        CloseHandle(h);
        auto* fp = _wfopen(ws.c_str(), L"rb");
        if (!fp) {
            res.status = 500;
            res.set_content("{\"error\":\"snapshot open failed\"}", "application/json");
            return;
        }
        res.set_content_provider(
            static_cast<std::size_t>(sz.QuadPart),
            "application/gzip",
            [fp](std::size_t /*offset*/, std::size_t length, httplib::DataSink& sink) {
                std::vector<char> buf(std::min<std::size_t>(length, 65536));
                std::size_t n = std::fread(buf.data(), 1, buf.size(), fp);
                if (n > 0) sink.write(buf.data(), n);
                return true;
            },
            [fp](bool) { std::fclose(fp); });
    });

    std::cout << "atlas_win7 listening on http://" << host << ":" << port
              << " (node_id=" << cfg.node_id << ")\n";
    svr.listen(host.c_str(), port);
    if (worker.joinable()) worker.join();
    if (interactive) pause_before_exit();
    return 0;
}
