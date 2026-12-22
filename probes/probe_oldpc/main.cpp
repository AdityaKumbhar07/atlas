// Milestone 0.3 — Standalone Old-PC Readiness Probe & Single-Pass Scanner
//
// Compile (MSYS2 MINGW64):
//   g++ -std=c++20 -O2 -static -static-libgcc -static-libstdc++ \
//       -D_WIN32_WINNT=0x0601 main.cpp -lz -lws2_32 -liphlpapi -o probe_oldpc.exe
//
// Read-only lock: only opens scanned files with GENERIC_READ and never modifies
// or deletes scanned files. Only writes the gzipped NDJSON snapshot to --out.

#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0601
#endif
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX

#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <iphlpapi.h>
#include <wincrypt.h>
#include <zlib.h>

#include <algorithm>
#include <array>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <iomanip>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

namespace {

constexpr std::size_t kReadBufferSize = 64 * 1024;
constexpr int kSchemaVersion = 1;

// ---------------------------------------------------------------------------
// RAII Helpers
// ---------------------------------------------------------------------------

struct HandleGuard {
    HANDLE handle = INVALID_HANDLE_VALUE;
    explicit HandleGuard(HANDLE h) : handle(h) {}
    ~HandleGuard() {
        if (handle != INVALID_HANDLE_VALUE && handle != nullptr) {
            CloseHandle(handle);
        }
    }
    HandleGuard(const HandleGuard&) = delete;
    HandleGuard& operator=(const HandleGuard&) = delete;
    bool valid() const { return handle != INVALID_HANDLE_VALUE && handle != nullptr; }
};

struct FindGuard {
    HANDLE handle = INVALID_HANDLE_VALUE;
    explicit FindGuard(HANDLE h) : handle(h) {}
    ~FindGuard() {
        if (handle != INVALID_HANDLE_VALUE && handle != nullptr) {
            FindClose(handle);
        }
    }
    FindGuard(const FindGuard&) = delete;
    FindGuard& operator=(const FindGuard&) = delete;
    bool valid() const { return handle != INVALID_HANDLE_VALUE && handle != nullptr; }
};

// ---------------------------------------------------------------------------
// UTF-16 <-> UTF-8 & String Helpers
// ---------------------------------------------------------------------------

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

std::wstring to_lower_ascii(std::wstring s) {
    for (wchar_t& ch : s) {
        if (ch >= L'A' && ch <= L'Z') {
            ch = static_cast<wchar_t>(ch - L'A' + L'a');
        }
    }
    return s;
}

std::string to_lower_ascii(std::string s) {
    for (char& ch : s) {
        if (ch >= 'A' && ch <= 'Z') {
            ch = static_cast<char>(ch - 'A' + 'a');
        }
    }
    return s;
}

std::string bytes_to_hex(const std::uint8_t* data, std::size_t len) {
    static constexpr char kHex[] = "0123456789abcdef";
    std::string out;
    out.resize(len * 2);
    for (std::size_t i = 0; i < len; ++i) {
        out[i * 2] = kHex[(data[i] >> 4) & 0x0F];
        out[i * 2 + 1] = kHex[data[i] & 0x0F];
    }
    return out;
}

std::string crc32_to_hex(std::uint32_t value) {
    char buf[16];
    std::snprintf(buf, sizeof(buf), "%08x", value);
    return std::string(buf);
}

std::string json_escape(const std::string& input) {
    std::string out;
    out.reserve(input.size() + 8);
    for (unsigned char c : input) {
        switch (c) {
            case '"':  out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b";  break;
            case '\f': out += "\\f";  break;
            case '\n': out += "\\n";  break;
            case '\r': out += "\\r";  break;
            case '\t': out += "\\t";  break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                    out += buf;
                } else {
                    out.push_back(static_cast<char>(c));
                }
                break;
        }
    }
    return out;
}

std::string format_systemtime_iso(const SYSTEMTIME& st) {
    char buf[32];
    std::snprintf(
        buf,
        sizeof(buf),
        "%04u-%02u-%02uT%02u:%02u:%02uZ",
        st.wYear,
        st.wMonth,
        st.wDay,
        st.wHour,
        st.wMinute,
        st.wSecond);
    return std::string(buf);
}

std::string filetime_to_iso_utc(const FILETIME& ft) {
    SYSTEMTIME st{};
    if (!FileTimeToSystemTime(&ft, &st)) {
        return "1970-01-01T00:00:00Z";
    }
    return format_systemtime_iso(st);
}

std::string now_iso_utc() {
    SYSTEMTIME st{};
    GetSystemTime(&st);
    return format_systemtime_iso(st);
}

std::string generate_uuid_v4() {
    std::array<std::uint8_t, 16> bytes{};
    bool ok = false;

    HCRYPTPROV prov = 0;
    if (CryptAcquireContextW(&prov, nullptr, nullptr, PROV_RSA_FULL, CRYPT_VERIFYCONTEXT | CRYPT_SILENT)) {
        if (CryptGenRandom(prov, static_cast<DWORD>(bytes.size()), bytes.data())) {
            ok = true;
        }
        CryptReleaseContext(prov, 0);
    }

    if (!ok) {
        FILETIME ft{};
        GetSystemTimeAsFileTime(&ft);
        std::uint64_t seed = (static_cast<std::uint64_t>(ft.dwHighDateTime) << 32) |
                             static_cast<std::uint64_t>(ft.dwLowDateTime);
        seed ^= static_cast<std::uint64_t>(GetCurrentProcessId()) << 32;
        seed ^= static_cast<std::uint64_t>(GetTickCount());
        for (std::size_t i = 0; i < bytes.size(); ++i) {
            seed = seed * 6364136223846793005ULL + 1442695040888963407ULL;
            bytes[i] = static_cast<std::uint8_t>(seed >> 56);
        }
    }

    bytes[6] = static_cast<std::uint8_t>((bytes[6] & 0x0F) | 0x40);  // version 4
    bytes[8] = static_cast<std::uint8_t>((bytes[8] & 0x3F) | 0x80);  // RFC 4122 variant

    char buf[40];
    std::snprintf(
        buf,
        sizeof(buf),
        "%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x",
        bytes[0], bytes[1], bytes[2], bytes[3],
        bytes[4], bytes[5],
        bytes[6], bytes[7],
        bytes[8], bytes[9],
        bytes[10], bytes[11], bytes[12], bytes[13], bytes[14], bytes[15]);
    return std::string(buf);
}

// ---------------------------------------------------------------------------
// Self-Contained SHA-256 (FIPS 180-4)
// ---------------------------------------------------------------------------

class Sha256 {
public:
    Sha256() { reset(); }

    void reset() {
        state_ = {
            0x6a09e667u, 0xbb67ae85u, 0x3c6ef372u, 0xa54ff53au,
            0x510e527fu, 0x9b05688cu, 0x1f83d9abu, 0x5be0cd19u,
        };
        total_bytes_ = 0;
        buf_len_ = 0;
    }

    void update(const std::uint8_t* data, std::size_t len) {
        total_bytes_ += len;
        while (len > 0) {
            std::size_t take = std::min(len, std::size_t{64} - buf_len_);
            std::memcpy(buf_.data() + buf_len_, data, take);
            buf_len_ += take;
            data += take;
            len -= take;
            if (buf_len_ == 64) {
                compress(buf_.data());
                buf_len_ = 0;
            }
        }
    }

    std::string finalize_hex() {
        std::uint64_t total_bits = total_bytes_ * 8ULL;
        std::uint8_t pad = 0x80;
        update(&pad, 1);
        std::uint8_t zero = 0x00;
        while (buf_len_ != 56) {
            update(&zero, 1);
        }
        std::array<std::uint8_t, 8> len_be{};
        for (int i = 7; i >= 0; --i) {
            len_be[static_cast<std::size_t>(i)] = static_cast<std::uint8_t>(total_bits & 0xFFu);
            total_bits >>= 8;
        }
        // Append length directly without mutating total_bytes_ further.
        std::memcpy(buf_.data() + 56, len_be.data(), 8);
        compress(buf_.data());

        std::array<std::uint8_t, 32> digest{};
        for (std::size_t i = 0; i < 8; ++i) {
            std::uint32_t v = state_[i];
            digest[i * 4 + 0] = static_cast<std::uint8_t>((v >> 24) & 0xFFu);
            digest[i * 4 + 1] = static_cast<std::uint8_t>((v >> 16) & 0xFFu);
            digest[i * 4 + 2] = static_cast<std::uint8_t>((v >> 8) & 0xFFu);
            digest[i * 4 + 3] = static_cast<std::uint8_t>(v & 0xFFu);
        }
        return bytes_to_hex(digest.data(), digest.size());
    }

private:
    static std::uint32_t rotr(std::uint32_t x, std::uint32_t n) {
        return (x >> n) | (x << (32u - n));
    }

    void compress(const std::uint8_t* block) {
        static constexpr std::array<std::uint32_t, 64> K = {
            0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u, 0x3956c25bu, 0x59f111f1u, 0x923f82a4u, 0xab1c5ed5u,
            0xd807aa98u, 0x12835b01u, 0x243185beu, 0x550c7dc3u, 0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u, 0xc19bf174u,
            0xe49b69c1u, 0xefbe4786u, 0x0fc19dc6u, 0x240ca1ccu, 0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau,
            0x983e5152u, 0xa831c66du, 0xb00327c8u, 0xbf597fc7u, 0xc6e00bf3u, 0xd5a79147u, 0x06ca6351u, 0x14292967u,
            0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu, 0x53380d13u, 0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u,
            0xa2bfe8a1u, 0xa81a664bu, 0xc24b8b70u, 0xc76c51a3u, 0xd192e819u, 0xd6990624u, 0xf40e3585u, 0x106aa070u,
            0x19a4c116u, 0x1e376c08u, 0x2748774cu, 0x34b0bcb5u, 0x391c0cb3u, 0x4ed8aa4au, 0x5b9cca4fu, 0x682e6ff3u,
            0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u, 0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u,
        };

        std::array<std::uint32_t, 64> w{};
        for (std::size_t i = 0; i < 16; ++i) {
            w[i] = (static_cast<std::uint32_t>(block[i * 4 + 0]) << 24) |
                   (static_cast<std::uint32_t>(block[i * 4 + 1]) << 16) |
                   (static_cast<std::uint32_t>(block[i * 4 + 2]) << 8) |
                   static_cast<std::uint32_t>(block[i * 4 + 3]);
        }
        for (std::size_t i = 16; i < 64; ++i) {
            std::uint32_t s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >> 3);
            std::uint32_t s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16] + s0 + w[i - 7] + s1;
        }

        std::uint32_t a = state_[0];
        std::uint32_t b = state_[1];
        std::uint32_t c = state_[2];
        std::uint32_t d = state_[3];
        std::uint32_t e = state_[4];
        std::uint32_t f = state_[5];
        std::uint32_t g = state_[6];
        std::uint32_t h = state_[7];

        for (std::size_t i = 0; i < 64; ++i) {
            std::uint32_t S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
            std::uint32_t ch = (e & f) ^ ((~e) & g);
            std::uint32_t temp1 = h + S1 + ch + K[i] + w[i];
            std::uint32_t S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
            std::uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
            std::uint32_t temp2 = S0 + maj;

            h = g;
            g = f;
            f = e;
            e = d + temp1;
            d = c;
            c = b;
            b = a;
            a = temp1 + temp2;
        }

        state_[0] += a;
        state_[1] += b;
        state_[2] += c;
        state_[3] += d;
        state_[4] += e;
        state_[5] += f;
        state_[6] += g;
        state_[7] += h;
    }

    std::array<std::uint32_t, 8> state_{};
    std::array<std::uint8_t, 64> buf_{};
    std::uint64_t total_bytes_ = 0;
    std::size_t buf_len_ = 0;
};

// ---------------------------------------------------------------------------
// Self-Contained MD5 (RFC 1321)
// ---------------------------------------------------------------------------

class Md5 {
public:
    Md5() { reset(); }

    void reset() {
        state_ = {0x67452301u, 0xefcdab89u, 0x98badcfeu, 0x10325476u};
        total_bytes_ = 0;
        buf_len_ = 0;
    }

    void update(const std::uint8_t* data, std::size_t len) {
        total_bytes_ += len;
        while (len > 0) {
            std::size_t take = std::min(len, std::size_t{64} - buf_len_);
            std::memcpy(buf_.data() + buf_len_, data, take);
            buf_len_ += take;
            data += take;
            len -= take;
            if (buf_len_ == 64) {
                compress(buf_.data());
                buf_len_ = 0;
            }
        }
    }

    std::string finalize_hex() {
        std::uint64_t total_bits = total_bytes_ * 8ULL;
        std::uint8_t pad = 0x80;
        update(&pad, 1);
        std::uint8_t zero = 0x00;
        while (buf_len_ != 56) {
            update(&zero, 1);
        }
        for (int i = 0; i < 8; ++i) {
            buf_[56 + static_cast<std::size_t>(i)] = static_cast<std::uint8_t>(total_bits & 0xFFu);
            total_bits >>= 8;
        }
        compress(buf_.data());

        std::array<std::uint8_t, 16> digest{};
        for (std::size_t i = 0; i < 4; ++i) {
            std::uint32_t v = state_[i];
            digest[i * 4 + 0] = static_cast<std::uint8_t>(v & 0xFFu);
            digest[i * 4 + 1] = static_cast<std::uint8_t>((v >> 8) & 0xFFu);
            digest[i * 4 + 2] = static_cast<std::uint8_t>((v >> 16) & 0xFFu);
            digest[i * 4 + 3] = static_cast<std::uint8_t>((v >> 24) & 0xFFu);
        }
        return bytes_to_hex(digest.data(), digest.size());
    }

private:
    static std::uint32_t rotl(std::uint32_t x, std::uint32_t n) {
        return (x << n) | (x >> (32u - n));
    }

    void compress(const std::uint8_t* block) {
        static constexpr std::array<std::uint32_t, 64> K = {
            0xd76aa478u, 0xe8c7b756u, 0x242070dbu, 0xc1bdceeeu, 0xf57c0fafu, 0x4787c62au, 0xa8304613u, 0xfd469501u,
            0x698098d8u, 0x8b44f7afu, 0xffff5bb1u, 0x895cd7beu, 0x6b901122u, 0xfd987193u, 0xa679438eu, 0x49b40821u,
            0xf61e2562u, 0xc040b340u, 0x265e5a51u, 0xe9b6c7aau, 0xd62f105du, 0x02441453u, 0xd8a1e681u, 0xe7d3fbc8u,
            0x21e1cde6u, 0xc33707d6u, 0xf4d50d87u, 0x455a14edu, 0xa9e3e905u, 0xfcefa3f8u, 0x676f02d9u, 0x8d2a4c8au,
            0xfffa3942u, 0x8771f681u, 0x6d9d6122u, 0xfde5380cu, 0xa4beea44u, 0x4bdecfa9u, 0xf6bb4b60u, 0xbebfbc70u,
            0x289b7ec6u, 0xeaa127fau, 0xd4ef3085u, 0x04881d05u, 0xd9d4d039u, 0xe6db99e5u, 0x1fa27cf8u, 0xc4ac5665u,
            0xf4292244u, 0x432aff97u, 0xab9423a7u, 0xfc93a039u, 0x655b59c3u, 0x8f0ccc92u, 0xffeff47du, 0x85845dd1u,
            0x6fa87e4fu, 0xfe2ce6e0u, 0xa3014314u, 0x4e0811a1u, 0xf7537e82u, 0xbd3af235u, 0x2ad7d2bbu, 0xeb86d391u,
        };
        static constexpr std::array<std::uint32_t, 64> S = {
            7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
            5,  9, 14, 20, 5,  9, 14, 20, 5,  9, 14, 20, 5,  9, 14, 20,
            4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
            6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21,
        };

        std::array<std::uint32_t, 16> m{};
        for (std::size_t i = 0; i < 16; ++i) {
            m[i] = static_cast<std::uint32_t>(block[i * 4 + 0]) |
                   (static_cast<std::uint32_t>(block[i * 4 + 1]) << 8) |
                   (static_cast<std::uint32_t>(block[i * 4 + 2]) << 16) |
                   (static_cast<std::uint32_t>(block[i * 4 + 3]) << 24);
        }

        std::uint32_t a = state_[0];
        std::uint32_t b = state_[1];
        std::uint32_t c = state_[2];
        std::uint32_t d = state_[3];

        for (std::size_t i = 0; i < 64; ++i) {
            std::uint32_t f = 0;
            std::size_t g = 0;
            if (i < 16) {
                f = (b & c) | ((~b) & d);
                g = i;
            } else if (i < 32) {
                f = (d & b) | ((~d) & c);
                g = (5 * i + 1) % 16;
            } else if (i < 48) {
                f = b ^ c ^ d;
                g = (3 * i + 5) % 16;
            } else {
                f = c ^ (b | (~d));
                g = (7 * i) % 16;
            }

            std::uint32_t temp = d;
            d = c;
            c = b;
            b = b + rotl(a + f + K[i] + m[g], S[i]);
            a = temp;
        }

        state_[0] += a;
        state_[1] += b;
        state_[2] += c;
        state_[3] += d;
    }

    std::array<std::uint32_t, 4> state_{};
    std::array<std::uint8_t, 64> buf_{};
    std::uint64_t total_bytes_ = 0;
    std::size_t buf_len_ = 0;
};

// ---------------------------------------------------------------------------
// Long-Path Helpers (\\?\)
// ---------------------------------------------------------------------------

std::wstring normalize_separators(std::wstring p) {
    for (wchar_t& ch : p) {
        if (ch == L'/') ch = L'\\';
    }
    return p;
}

bool is_drive_root(const std::wstring& p) {
    // Matches "C:\" or "\\?\C:\"
    if (p.size() == 3 && p[1] == L':' && p[2] == L'\\') return true;
    if (p.size() == 7 && p.rfind(L"\\\\?\\", 0) == 0 && p[5] == L':' && p[6] == L'\\') return true;
    return false;
}

std::wstring trim_trailing_slash(std::wstring p) {
    while (p.size() > 1 && p.back() == L'\\' && !is_drive_root(p)) {
        p.pop_back();
    }
    return p;
}

std::wstring to_extended_path(const std::wstring& input) {
    std::wstring p = normalize_separators(input);
    if (p.rfind(L"\\\\?\\", 0) == 0) {
        return trim_trailing_slash(p);
    }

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

    if (full.rfind(L"\\\\?\\", 0) == 0) {
        return trim_trailing_slash(full);
    }
    if (full.rfind(L"\\\\", 0) == 0) {
        return trim_trailing_slash(L"\\\\?\\UNC\\" + full.substr(2));
    }
    return trim_trailing_slash(L"\\\\?\\" + full);
}

std::wstring strip_extended_prefix(const std::wstring& p) {
    if (p.rfind(L"\\\\?\\UNC\\", 0) == 0) {
        return L"\\\\" + p.substr(8);
    }
    if (p.rfind(L"\\\\?\\", 0) == 0) {
        return p.substr(4);
    }
    return p;
}

std::wstring join_path(const std::wstring& base, const std::wstring& child) {
    if (base.empty()) return child;
    if (base.back() == L'\\') return base + child;
    return base + L'\\' + child;
}

std::string make_parent_dir_posix(const std::wstring& root_ext, const std::wstring& dir_ext) {
    if (dir_ext.size() <= root_ext.size()) {
        return "";
    }
    std::wstring rel = dir_ext.substr(root_ext.size());
    while (!rel.empty() && rel.front() == L'\\') {
        rel.erase(rel.begin());
    }
    for (wchar_t& ch : rel) {
        if (ch == L'\\') ch = L'/';
    }
    return wide_to_utf8(rel);
}

// ---------------------------------------------------------------------------
// Classification & Junk Filtering (SRS FR-1)
// ---------------------------------------------------------------------------

bool is_junk_dir(const std::wstring& name) {
    std::wstring lower = to_lower_ascii(name);
    return lower == L".git" || lower == L"node_modules" || lower == L"$recycle.bin";
}

bool is_junk_file(const std::wstring& name) {
    std::wstring lower = to_lower_ascii(name);
    if (lower == L"thumbs.db") return true;
    if (lower.size() >= 4 && lower.compare(lower.size() - 4, 4, L".tmp") == 0) return true;
    return false;
}

std::string extract_ext_lower(const std::string& filename_utf8) {
    std::size_t dot = filename_utf8.rfind('.');
    if (dot == std::string::npos || dot == 0 || dot + 1 == filename_utf8.size()) {
        return "";
    }
    return to_lower_ascii(filename_utf8.substr(dot));
}

int classify_tier(const std::string& ext_lower) {
    // Tier 1: Images, Videos, PDFs
    if (ext_lower == ".jpg" || ext_lower == ".jpeg" || ext_lower == ".png" ||
        ext_lower == ".gif" || ext_lower == ".bmp" || ext_lower == ".webp" ||
        ext_lower == ".tif" || ext_lower == ".tiff" || ext_lower == ".heic" ||
        ext_lower == ".heif" || ext_lower == ".raw" || ext_lower == ".cr2" ||
        ext_lower == ".nef" || ext_lower == ".arw" || ext_lower == ".dng" ||
        ext_lower == ".svg" || ext_lower == ".avif" ||
        ext_lower == ".mp4" || ext_lower == ".mov" || ext_lower == ".mkv" ||
        ext_lower == ".avi" || ext_lower == ".wmv" || ext_lower == ".flv" ||
        ext_lower == ".webm" || ext_lower == ".m4v" || ext_lower == ".3gp" ||
        ext_lower == ".mts" || ext_lower == ".m2ts" ||
        ext_lower == ".pdf") {
        return 1;
    }

    // Tier 2: MS Office & CSV
    if (ext_lower == ".docx" || ext_lower == ".xlsx" || ext_lower == ".pptx" ||
        ext_lower == ".doc" || ext_lower == ".xls" || ext_lower == ".ppt" ||
        ext_lower == ".csv") {
        return 2;
    }

    return 3;
}

// ---------------------------------------------------------------------------
// Volume & NIC Readiness Probe
// ---------------------------------------------------------------------------

struct VolumeInfo {
    std::wstring volume_root;
    std::string volume_serial_hex;
    std::uint64_t free_bytes = 0;
    std::uint64_t total_bytes = 0;
    bool reachable = false;
};

struct NicInfo {
    std::string name;
    std::string description;
    std::string type;
    std::uint64_t tx_bps = 0;
    std::uint64_t rx_bps = 0;
    bool up = false;
};

VolumeInfo probe_volume(const std::wstring& root_ext) {
    VolumeInfo info;
    std::wstring plain_root = strip_extended_prefix(root_ext);

    wchar_t vol_path_buf[MAX_PATH * 4]{};
    if (GetVolumePathNameW(plain_root.c_str(), vol_path_buf, static_cast<DWORD>(std::size(vol_path_buf)))) {
        info.volume_root = vol_path_buf;
    } else if (plain_root.size() >= 3 && plain_root[1] == L':') {
        info.volume_root = plain_root.substr(0, 3);
    } else {
        info.volume_root = plain_root;
    }

    DWORD attrs = GetFileAttributesW(root_ext.c_str());
    info.reachable = (attrs != INVALID_FILE_ATTRIBUTES) && ((attrs & FILE_ATTRIBUTE_DIRECTORY) != 0);

    std::wstring vol_ext = to_extended_path(info.volume_root);
    if (!vol_ext.empty() && vol_ext.back() != L'\\') {
        vol_ext.push_back(L'\\');
    }

    DWORD serial = 0;
    DWORD max_comp = 0;
    DWORD fs_flags = 0;
    if (GetVolumeInformationW(
            vol_ext.c_str(),
            nullptr, 0,
            &serial,
            &max_comp,
            &fs_flags,
            nullptr, 0)) {
        char buf[16];
        std::snprintf(buf, sizeof(buf), "%04X-%04X", (serial >> 16) & 0xFFFFu, serial & 0xFFFFu);
        info.volume_serial_hex = buf;
    } else {
        info.volume_serial_hex = "UNKNOWN";
    }

    ULARGE_INTEGER avail{};
    ULARGE_INTEGER total{};
    ULARGE_INTEGER total_free{};
    if (GetDiskFreeSpaceExW(vol_ext.c_str(), &avail, &total, &total_free)) {
        info.free_bytes = avail.QuadPart;
        info.total_bytes = total.QuadPart;
    }

    return info;
}

std::string adapter_type_name(ULONG if_type) {
    switch (if_type) {
        case IF_TYPE_ETHERNET_CSMACD: return "Ethernet";
        case IF_TYPE_IEEE80211:       return "Wi-Fi";
        case IF_TYPE_SOFTWARE_LOOPBACK: return "Loopback";
        case IF_TYPE_TUNNEL:          return "Tunnel";
        default:                      return "Other";
    }
}

std::string format_link_speed(std::uint64_t bps) {
    if (bps == 0 || bps == ~0ULL) {
        return "unknown";
    }
    double mbps = static_cast<double>(bps) / 1'000'000.0;
    std::ostringstream oss;
    if (mbps >= 1000.0) {
        oss << std::fixed << std::setprecision(2) << (mbps / 1000.0) << " Gbps";
    } else {
        oss << std::fixed << std::setprecision(0) << mbps << " Mbps";
    }
    return oss.str();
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

    if (ret != NO_ERROR) {
        return results;
    }

    for (auto* a = reinterpret_cast<PIP_ADAPTER_ADDRESSES>(buffer.data()); a != nullptr; a = a->Next) {
        if (a->IfType == IF_TYPE_SOFTWARE_LOOPBACK || a->IfType == IF_TYPE_TUNNEL) {
            continue;
        }
        NicInfo nic;
        nic.name = a->FriendlyName ? wide_to_utf8(a->FriendlyName) : "(unnamed)";
        nic.description = a->Description ? wide_to_utf8(a->Description) : "";
        nic.type = adapter_type_name(a->IfType);
        nic.tx_bps = a->TransmitLinkSpeed;
        nic.rx_bps = a->ReceiveLinkSpeed;
        nic.up = (a->OperStatus == IfOperStatusUp);
        results.push_back(std::move(nic));
    }

    return results;
}

void print_readiness_report(
    const std::wstring& root_ext,
    const VolumeInfo& vol,
    const std::vector<NicInfo>& nics) {
    double free_gb = static_cast<double>(vol.free_bytes) / (1024.0 * 1024.0 * 1024.0);
    std::cout << "=== Project Atlas — Old-PC Readiness Report ===\n";
    std::cout << "Root path:     " << wide_to_utf8(strip_extended_prefix(root_ext)) << "\n";
    std::cout << "Volume root:   " << wide_to_utf8(vol.volume_root) << "\n";
    std::cout << "Reachable:     " << (vol.reachable ? "true" : "false") << "\n";
    std::cout << "Volume serial: " << vol.volume_serial_hex << "\n";
    std::cout << std::fixed << std::setprecision(2)
              << "Free space:    " << free_gb << " GiB (" << vol.free_bytes << " bytes)\n";
    std::cout << "Network adapters:\n";

    bool any_up = false;
    for (const auto& nic : nics) {
        if (!nic.up) continue;
        any_up = true;
        std::cout << "  - " << nic.name << " [" << nic.type << ", UP] "
                  << "tx=" << format_link_speed(nic.tx_bps)
                  << " rx=" << format_link_speed(nic.rx_bps) << "\n";
    }
    if (!any_up) {
        if (nics.empty()) {
            std::cout << "  (no non-loopback adapters reported)\n";
        } else {
            std::cout << "  (no adapters currently UP; " << nics.size() << " offline)\n";
        }
    }
    std::cout << "===============================================\n";
}

// ---------------------------------------------------------------------------
// Single-Pass Buffered File Hasher
// ---------------------------------------------------------------------------

struct HashResult {
    std::uint64_t byte_size = 0;
    std::string sha256_hex;
    std::string md5_hex;
    std::string crc32_hex;
};

bool hash_file_single_pass(
    const std::wstring& full_ext_path,
    std::vector<std::uint8_t>& read_buf,
    HashResult& out,
    DWORD& out_error) {
    out_error = 0;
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

    Sha256 sha256;
    Md5 md5;
    uLong crc = crc32(0L, Z_NULL, 0);
    std::uint64_t total = 0;

    while (true) {
        DWORD bytes_read = 0;
        BOOL ok = ReadFile(
            file.handle,
            read_buf.data(),
            static_cast<DWORD>(read_buf.size()),
            &bytes_read,
            nullptr);
        if (!ok) {
            out_error = GetLastError();
            return false;
        }
        if (bytes_read == 0) {
            break;
        }
        sha256.update(read_buf.data(), bytes_read);
        md5.update(read_buf.data(), bytes_read);
        crc = crc32(crc, read_buf.data(), static_cast<uInt>(bytes_read));
        total += bytes_read;
    }

    out.byte_size = total;
    out.sha256_hex = sha256.finalize_hex();
    out.md5_hex = md5.finalize_hex();
    out.crc32_hex = crc32_to_hex(static_cast<std::uint32_t>(crc & 0xFFFFFFFFUL));
    return true;
}

// ---------------------------------------------------------------------------
// Gzipped NDJSON Writer
// ---------------------------------------------------------------------------

bool gz_write_line(gzFile gz, const std::string& line) {
    const std::size_t len = line.size();
    std::size_t written_total = 0;
    while (written_total < len) {
        unsigned int chunk = static_cast<unsigned int>(
            std::min<std::size_t>(len - written_total, 1u << 30));
        int w = gzwrite(gz, line.data() + written_total, chunk);
        if (w <= 0) return false;
        written_total += static_cast<std::size_t>(w);
    }
    return gzwrite(gz, "\n", 1) == 1;
}

// ---------------------------------------------------------------------------
// Windows Command-Line Parser (UTF-16, no shell32 dependency)
// ---------------------------------------------------------------------------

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
                while (*p == L'\\') {
                    ++slashes;
                    ++p;
                }
                if (*p == L'"') {
                    arg.append(slashes / 2, L'\\');
                    if (slashes % 2 == 1) {
                        arg.push_back(L'"');
                        ++p;
                    } else {
                        in_quotes = !in_quotes;
                        ++p;
                    }
                } else {
                    arg.append(slashes, L'\\');
                }
            } else if (*p == L'"') {
                in_quotes = !in_quotes;
                ++p;
            } else if (!in_quotes && (*p == L' ' || *p == L'\t')) {
                break;
            } else {
                arg.push_back(*p);
                ++p;
            }
        }
        args.push_back(std::move(arg));
    }
    return args;
}

void print_usage() {
    std::cout << "Usage: probe_oldpc.exe --root <path> --out <snapshot.jsonl.gz>\n"
              << "Read-only single-threaded SHA-256 + MD5 + CRC32 scanner and readiness probe.\n";
}

}  // namespace

int main() {
    std::vector<std::wstring> args = parse_windows_cmdline_w();
    std::wstring root_arg;
    std::wstring out_arg;

    for (std::size_t i = 1; i < args.size(); ++i) {
        if (args[i] == L"--help" || args[i] == L"-h") {
            print_usage();
            return 0;
        }
        if (args[i] == L"--root" && i + 1 < args.size()) {
            root_arg = args[++i];
        } else if (args[i] == L"--out" && i + 1 < args.size()) {
            out_arg = args[++i];
        } else {
            std::cerr << "Error: unknown or incomplete argument: " << wide_to_utf8(args[i]) << "\n";
            print_usage();
            return 1;
        }
    }

    if (root_arg.empty() || out_arg.empty()) {
        std::cerr << "Error: both --root and --out are required.\n";
        print_usage();
        return 1;
    }

    std::wstring root_ext = to_extended_path(root_arg);
    std::wstring out_ext = to_extended_path(out_arg);

    VolumeInfo vol = probe_volume(root_ext);
    std::vector<NicInfo> nics = probe_nics();
    print_readiness_report(root_ext, vol, nics);

    if (!vol.reachable) {
        std::cerr << "Error: root directory is not reachable: "
                  << wide_to_utf8(strip_extended_prefix(root_ext)) << "\n";
        return 1;
    }

    gzFile gz = gzopen_w(out_ext.c_str(), "wb6");
    if (gz == nullptr) {
        std::cerr << "Error: failed to open output snapshot for writing: "
                  << wide_to_utf8(strip_extended_prefix(out_ext)) << "\n";
        return 1;
    }

    const std::string node_id = generate_uuid_v4();
    const std::string root_id = generate_uuid_v4();
    const std::string captured_utc = now_iso_utc();
    const std::string root_plain_utf8 = wide_to_utf8(strip_extended_prefix(root_ext));

    // Line 1: header (docs/02_HLD.md)
    {
        std::ostringstream hdr;
        hdr << "{\"type\":\"header\""
            << ",\"schema_version\":" << kSchemaVersion
            << ",\"node_id\":\"" << json_escape(node_id) << "\""
            << ",\"roots_checked\":[{\"root_id\":\"" << json_escape(root_id) << "\""
            << ",\"path\":\"" << json_escape(root_plain_utf8) << "\""
            << ",\"volume_id\":\"" << json_escape(vol.volume_serial_hex) << "\""
            << ",\"reachable\":" << (vol.reachable ? "true" : "false")
            << ",\"free_bytes\":" << vol.free_bytes
            << "}]}";
        if (!gz_write_line(gz, hdr.str())) {
            gzclose(gz);
            std::cerr << "Error: failed to write header line to snapshot.\n";
            return 1;
        }
    }

    // Single-threaded iterative traversal with one reusable 64 KB buffer
    std::vector<std::uint8_t> read_buf(kReadBufferSize);
    std::vector<std::wstring> dir_stack;
    dir_stack.push_back(root_ext);

    std::uint64_t files_scanned = 0;
    std::uint64_t empty_files = 0;
    std::uint64_t skipped_errors = 0;
    std::uint64_t total_bytes_hashed = 0;
    LARGE_INTEGER qpc_freq{};
    LARGE_INTEGER t_start{};
    QueryPerformanceFrequency(&qpc_freq);
    QueryPerformanceCounter(&t_start);

    while (!dir_stack.empty()) {
        std::wstring current_dir = std::move(dir_stack.back());
        dir_stack.pop_back();

        std::wstring search_pattern = join_path(current_dir, L"*");
        WIN32_FIND_DATAW fd{};
        FindGuard finder(FindFirstFileExW(
            search_pattern.c_str(),
            FindExInfoBasic,
            &fd,
            FindExSearchNameMatch,
            nullptr,
            FIND_FIRST_EX_LARGE_FETCH));

        if (!finder.valid()) {
            DWORD err = GetLastError();
            if (err != ERROR_FILE_NOT_FOUND) {
                std::cerr << "Warning: cannot enumerate directory "
                          << wide_to_utf8(strip_extended_prefix(current_dir))
                          << " (Win32 error " << err << ")\n";
                ++skipped_errors;
            }
            continue;
        }

        const std::string parent_dir_posix = make_parent_dir_posix(root_ext, current_dir);

        do {
            const std::wstring name = fd.cFileName;
            if (name == L"." || name == L"..") {
                continue;
            }

            if ((fd.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
                continue;
            }

            std::wstring full_path = join_path(current_dir, name);
            if ((fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
                if (is_junk_dir(name)) {
                    continue;
                }
                dir_stack.push_back(std::move(full_path));
                continue;
            }

            if (is_junk_file(name)) {
                continue;
            }

            HashResult hr;
            DWORD file_err = 0;
            if (!hash_file_single_pass(full_path, read_buf, hr, file_err)) {
                std::cerr << "Warning: skipping unreadable file "
                          << wide_to_utf8(strip_extended_prefix(full_path))
                          << " (Win32 error " << file_err << ")\n";
                ++skipped_errors;
                continue;
            }

            const std::string filename_utf8 = wide_to_utf8(name);
            const std::string ext_lower = extract_ext_lower(filename_utf8);
            const char* kind = (hr.byte_size == 0) ? "EMPTY" : "BINARY";
            const int tier = classify_tier(ext_lower);
            const std::string mtime_utc = filetime_to_iso_utc(fd.ftLastWriteTime);

            std::ostringstream line;
            line << "{\"type\":\"entry\""
                 << ",\"root_id\":\"" << json_escape(root_id) << "\""
                 << ",\"remote_id\":\"\""
                 << ",\"parent_dir\":\"" << json_escape(parent_dir_posix) << "\""
                 << ",\"filename\":\"" << json_escape(filename_utf8) << "\""
                 << ",\"ext\":\"" << json_escape(ext_lower) << "\""
                 << ",\"kind\":\"" << kind << "\""
                 << ",\"tier\":" << tier
                 << ",\"byte_size\":" << hr.byte_size
                 << ",\"sha256\":\"" << hr.sha256_hex << "\""
                 << ",\"md5\":\"" << hr.md5_hex << "\""
                 << ",\"crc32\":\"" << hr.crc32_hex << "\""
                 << ",\"mtime_utc\":\"" << mtime_utc << "\""
                 << ",\"captured_utc\":\"" << captured_utc << "\""
                 << ",\"is_trashed\":false"
                 << ",\"meta_json\":{}}";

            if (!gz_write_line(gz, line.str())) {
                gzclose(gz);
                std::cerr << "Error: failed writing entry to snapshot.\n";
                return 1;
            }

            ++files_scanned;
            if (hr.byte_size == 0) ++empty_files;
            total_bytes_hashed += hr.byte_size;
        } while (FindNextFileW(finder.handle, &fd));
    }

    int close_rc = gzclose(gz);
    if (close_rc != Z_OK) {
        std::cerr << "Error: gzclose failed with code " << close_rc << ".\n";
        return 1;
    }

    LARGE_INTEGER t_end{};
    QueryPerformanceCounter(&t_end);
    const double elapsed_s =
        (qpc_freq.QuadPart > 0)
            ? static_cast<double>(t_end.QuadPart - t_start.QuadPart) /
                  static_cast<double>(qpc_freq.QuadPart)
            : 0.0;

    std::cout << "Scan complete.\n"
              << "  Files scanned:   " << files_scanned << "\n"
              << "  Empty files:     " << empty_files << "\n"
              << "  Skipped errors:  " << skipped_errors << "\n"
              << "  Bytes hashed:    " << total_bytes_hashed << "\n"
              << std::fixed << std::setprecision(3)
              << "  Elapsed seconds: " << elapsed_s << "\n"
              << "  Snapshot written: " << wide_to_utf8(strip_extended_prefix(out_ext)) << "\n";
    return 0;
}
