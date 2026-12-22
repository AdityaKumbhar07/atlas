// Milestone 1.3 — Production Android ARM64 Single-Pass Scanner (atlas_android)
//
// Cross-compile (Android NDK):
//   aarch64-linux-android28-clang++ -std=c++20 -O2 -static-libstdc++ \
//       -I../common main.cpp -lz -o ../../bin/atlas_android
//
// Read-only lock: uses POSIX opendir/readdir/lstat/open(O_RDONLY) and never
// modifies or deletes scanned files. Supports local hash cache checkpointing
// every 200 files or 500 MB hashed and marks .trashed-* with is_trashed: true.

#include "atlas_common.hpp"
#include "hasher.hpp"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cstdint>
#include <cstdio>
#include <ctime>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

namespace {

using atlas::common::ExclusionFilter;
using atlas::common::HashCache;
using atlas::common::RootCheckReport;
using atlas::common::SnapshotEntry;
using atlas::common::SnapshotWriter;

std::string time_to_iso_utc(std::time_t t) {
    struct tm utc_tm{};
    if (gmtime_r(&t, &utc_tm) == nullptr) return "1970-01-01T00:00:00Z";
    char buf[32];
    std::snprintf(buf, sizeof(buf), "%04d-%02d-%02dT%02d:%02d:%02dZ",
                  utc_tm.tm_year + 1900, utc_tm.tm_mon + 1, utc_tm.tm_mday,
                  utc_tm.tm_hour, utc_tm.tm_min, utc_tm.tm_sec);
    return std::string(buf);
}

std::string generate_uuid_v4() {
    std::array<std::uint8_t, 16> bytes{};
    bool ok = false;
    int fd = open("/dev/urandom", O_RDONLY);
    if (fd >= 0) {
        std::size_t got = 0;
        while (got < bytes.size()) {
            ssize_t n = read(fd, bytes.data() + got, bytes.size() - got);
            if (n <= 0) break;
            got += static_cast<std::size_t>(n);
        }
        close(fd);
        ok = (got == bytes.size());
    }
    if (!ok) {
        std::uint64_t seed = static_cast<std::uint64_t>(std::time(nullptr));
        seed ^= static_cast<std::uint64_t>(getpid()) << 32;
        for (std::size_t i = 0; i < bytes.size(); ++i) {
            seed = seed * 6364136223846793005ULL + 1442695040888963407ULL;
            bytes[i] = static_cast<std::uint8_t>(seed >> 56);
        }
    }
    bytes[6] = static_cast<std::uint8_t>((bytes[6] & 0x0F) | 0x40);
    bytes[8] = static_cast<std::uint8_t>((bytes[8] & 0x3F) | 0x80);
    char buf[40];
    std::snprintf(
        buf, sizeof(buf),
        "%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x",
        bytes[0], bytes[1], bytes[2], bytes[3], bytes[4], bytes[5], bytes[6], bytes[7],
        bytes[8], bytes[9], bytes[10], bytes[11], bytes[12], bytes[13], bytes[14], bytes[15]);
    return std::string(buf);
}

std::string trim_trailing_slash(std::string p) {
    while (p.size() > 1 && p.back() == '/') p.pop_back();
    return p;
}

std::string join_path(const std::string& base, const std::string& name) {
    if (base.empty()) return name;
    if (base.back() == '/') return base + name;
    return base + "/" + name;
}

std::string make_parent_dir(const std::string& root, const std::string& dir) {
    if (dir.size() <= root.size()) return "";
    std::string rel = dir.substr(root.size());
    while (!rel.empty() && rel.front() == '/') rel.erase(rel.begin());
    return rel;
}

bool hash_file_single_pass(
    const std::string& path,
    std::vector<std::uint8_t>& read_buf,
    atlas::hash::HashResult& out,
    int& out_errno) {
    out_errno = 0;
    int fd = open(path.c_str(), O_RDONLY);
    if (fd < 0) { out_errno = errno; return false; }

    atlas::hash::SinglePassHasher hasher;
    while (true) {
        ssize_t n = read(fd, read_buf.data(), read_buf.size());
        if (n < 0) {
            if (errno == EINTR) continue;
            out_errno = errno;
            close(fd);
            return false;
        }
        if (n == 0) break;
        hasher.update(read_buf.data(), static_cast<std::size_t>(n));
    }
    close(fd);
    out = hasher.finalize();
    return true;
}

std::int64_t stat_mtime_ns(const struct stat& st) {
#if defined(__APPLE__)
    return static_cast<std::int64_t>(st.st_mtimespec.tv_sec) * 1000000000LL +
           static_cast<std::int64_t>(st.st_mtimespec.tv_nsec);
#else
    return static_cast<std::int64_t>(st.st_mtim.tv_sec) * 1000000000LL +
           static_cast<std::int64_t>(st.st_mtim.tv_nsec);
#endif
}

void print_usage() {
    std::cout << "Usage: atlas_android --root <dir> --out <snapshot.jsonl.gz> "
              << "[--node-id <uuid>] [--root-id <uuid>] [--cache <path>]\n"
              << "Read-only single-pass SHA-256 + MD5 + CRC32 scanner for Android ARM64.\n";
}

}  // namespace

int main(int argc, char** argv) {
    std::string root_arg, out_arg, node_id_arg, root_id_arg, cache_arg;

    for (int i = 1; i < argc; ++i) {
        std::string a = argv[i];
        if (a == "--help" || a == "-h") { print_usage(); return 0; }
        else if (a == "--root" && i + 1 < argc) root_arg = argv[++i];
        else if (a == "--out" && i + 1 < argc) out_arg = argv[++i];
        else if (a == "--node-id" && i + 1 < argc) node_id_arg = argv[++i];
        else if (a == "--root-id" && i + 1 < argc) root_id_arg = argv[++i];
        else if (a == "--cache" && i + 1 < argc) cache_arg = argv[++i];
        else {
            std::cerr << "Error: unknown argument: " << a << "\n";
            print_usage();
            return 1;
        }
    }

    if (root_arg.empty() || out_arg.empty()) {
        std::cerr << "Error: both --root and --out are required.\n";
        print_usage();
        return 1;
    }

    const std::string root = trim_trailing_slash(root_arg);
    const std::string node_id = node_id_arg.empty() ? generate_uuid_v4() : node_id_arg;
    const std::string root_id = root_id_arg.empty() ? generate_uuid_v4() : root_id_arg;
    const std::string captured_utc = time_to_iso_utc(std::time(nullptr));

    struct stat root_st{};
    if (stat(root.c_str(), &root_st) != 0 || !S_ISDIR(root_st.st_mode)) {
        std::cerr << "Error: root directory is not reachable: " << root << "\n";
        return 1;
    }

    std::uint64_t free_bytes = 0;
    struct statvfs vfs{};
    if (statvfs(root.c_str(), &vfs) == 0) {
        free_bytes = static_cast<std::uint64_t>(vfs.f_bavail) *
                     static_cast<std::uint64_t>(vfs.f_frsize);
    }

    std::ostringstream vol_id;
    vol_id << "fs:" << static_cast<unsigned long long>(root_st.st_dev);

    RootCheckReport rep;
    rep.root_id = root_id;
    rep.path = root;
    rep.volume_id = vol_id.str();
    rep.reachable = true;
    rep.free_bytes = free_bytes;

    SnapshotWriter writer;
    if (!writer.open(out_arg) || !writer.write_header(node_id, {rep})) {
        std::cerr << "Error: failed opening output snapshot: " << out_arg << "\n";
        return 1;
    }

    HashCache cache(cache_arg);
    if (!cache_arg.empty()) cache.load();

    ExclusionFilter exclusions;
    std::vector<std::uint8_t> read_buf(atlas::common::kReadBufferSize);
    std::vector<std::string> dir_stack{root};

    std::uint64_t files_scanned = 0, cache_hits = 0, trashed_files = 0, skipped_errors = 0, total_bytes = 0;

    while (!dir_stack.empty()) {
        std::string current_dir = std::move(dir_stack.back());
        dir_stack.pop_back();

        DIR* dir = opendir(current_dir.c_str());
        if (dir == nullptr) { ++skipped_errors; continue; }

        const std::string parent_dir = make_parent_dir(root, current_dir);
        struct dirent* de = nullptr;
        while ((de = readdir(dir)) != nullptr) {
            const std::string name = de->d_name;
            if (name == "." || name == "..") continue;

            const std::string full_path = join_path(current_dir, name);
            struct stat st{};
            if (lstat(full_path.c_str(), &st) != 0) { ++skipped_errors; continue; }
            if (S_ISLNK(st.st_mode)) continue;

            if (S_ISDIR(st.st_mode)) {
                if (exclusions.is_excluded_dir(name)) continue;
                dir_stack.push_back(full_path);
                continue;
            }
            if (!S_ISREG(st.st_mode) || exclusions.is_excluded_file(name)) continue;

            const std::uint64_t byte_size = static_cast<std::uint64_t>(st.st_size);
            const std::int64_t mtime_ns = stat_mtime_ns(st);
            const std::string rel_path = parent_dir.empty() ? name : (parent_dir + "/" + name);
            const std::string cache_key = root_id + "|" + rel_path;

            atlas::hash::HashResult hr;
            bool hit = false;
            if (byte_size == 0) {
                hr.byte_size = 0;
                hr.sha256_hex = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
                hr.md5_hex = "d41d8cd98f00b204e9800998ecf8427e";
                hr.crc32_hex = "00000000";
            } else if (!cache_arg.empty() && cache.lookup(cache_key, byte_size, mtime_ns, hr)) {
                hit = true;
            } else {
                int file_err = 0;
                if (!hash_file_single_pass(full_path, read_buf, hr, file_err)) {
                    ++skipped_errors;
                    continue;
                }
                if (!cache_arg.empty()) cache.put(cache_key, byte_size, mtime_ns, hr);
            }

            const bool is_trashed = atlas::common::is_trashed_name(name);
            SnapshotEntry e;
            e.root_id = root_id;
            e.parent_dir = parent_dir;
            e.filename = name;
            e.ext = atlas::common::extract_ext_lower(name);
            e.kind = (hr.byte_size == 0) ? "EMPTY" : "BINARY";
            e.tier = atlas::common::classify_tier(e.ext);
            e.byte_size = hr.byte_size;
            e.sha256 = hr.sha256_hex;
            e.md5 = hr.md5_hex;
            e.crc32 = hr.crc32_hex;
            e.mtime_utc = time_to_iso_utc(st.st_mtime);
            e.captured_utc = captured_utc;
            e.is_trashed = is_trashed;

            if (!writer.write_entry(e)) {
                if (!cache_arg.empty()) cache.flush();
                closedir(dir);
                std::cerr << "Error: failed writing entry to snapshot.\n";
                return 1;
            }

            ++files_scanned;
            if (hit) ++cache_hits;
            if (is_trashed) ++trashed_files;
            total_bytes += hr.byte_size;
        }
        closedir(dir);
    }

    if (!cache_arg.empty()) cache.flush();
    if (!writer.finish()) {
        std::cerr << "Error: failed finalizing snapshot.\n";
        return 1;
    }

    std::cout << "Scan complete.\n"
              << "  Files scanned:   " << files_scanned << "\n"
              << "  Cache hits:      " << cache_hits << "\n"
              << "  Trashed files:   " << trashed_files << "\n"
              << "  Skipped errors:  " << skipped_errors << "\n"
              << "  Bytes hashed:    " << total_bytes << "\n"
              << "  Snapshot written: " << out_arg << "\n";
    return 0;
}
