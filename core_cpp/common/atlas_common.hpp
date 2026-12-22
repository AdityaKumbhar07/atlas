#pragma once

// Shared C++20 utilities for Project Atlas scanners (Windows & Android):
// - Minimal JSON parser & serializer (zero external dependencies)
// - Exclusion filter (.git, node_modules, $RECYCLE.BIN, .tmp, thumbs.db)
// - Tier 1 / 2 / 3 classifier
// - .jsonl.gz snapshot writer (docs/02_HLD.md)
// - Local hash cache ((root_id, rel_path, byte_size, mtime_ns) -> hashes)
//   with crash checkpoints every 200 files or 500 MB hashed
//
// Read-only lock: no file deletion APIs anywhere in this header.

#include "hasher.hpp"

#include <zlib.h>

#include <algorithm>
#include <array>
#include <cctype>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <map>
#include <sstream>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <wincrypt.h>
#ifndef FILE_ATTRIBUTE_OFFLINE
#define FILE_ATTRIBUTE_OFFLINE 0x00001000
#endif
#ifndef FILE_ATTRIBUTE_RECALL_ON_OPEN
#define FILE_ATTRIBUTE_RECALL_ON_OPEN 0x00040000
#endif
#ifndef FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
#define FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS 0x00400000
#endif
#else
#include <fcntl.h>
#include <unistd.h>
#endif

namespace atlas::common {

constexpr int kSchemaVersion = 1;
constexpr std::size_t kReadBufferSize = 64 * 1024;
constexpr std::uint64_t kCheckpointFiles = 200;
constexpr std::uint64_t kCheckpointBytes = 500ULL * 1024ULL * 1024ULL;

// ---------------------------------------------------------------------------
// String & JSON Helpers
// ---------------------------------------------------------------------------

inline std::string to_lower_ascii(std::string s) {
    for (char& ch : s) {
        if (ch >= 'A' && ch <= 'Z') {
            ch = static_cast<char>(ch - 'A' + 'a');
        }
    }
    return s;
}

inline bool ends_with_ascii(const std::string& s, const std::string& suffix) {
    return s.size() >= suffix.size() &&
           s.compare(s.size() - suffix.size(), suffix.size(), suffix) == 0;
}

inline std::string normalize_posix_rel_path(std::string s) {
    for (char& ch : s) {
        if (ch == '\\') ch = '/';
    }
    while (!s.empty() && s.front() == '/') s.erase(s.begin());
    while (!s.empty() && s.back() == '/') s.pop_back();
    return s;
}

inline std::string json_escape(const std::string& input) {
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

// ---------------------------------------------------------------------------
// Minimal Self-Contained JSON Parser (supports config profiles & cache lines)
// ---------------------------------------------------------------------------

struct JsonValue {
    enum class Type { Null, Bool, Int, Double, String, Array, Object };
    Type type = Type::Null;
    bool bool_val = false;
    std::int64_t int_val = 0;
    double double_val = 0.0;
    std::string str_val;
    std::vector<JsonValue> arr_val;
    std::map<std::string, JsonValue> obj_val;

    const JsonValue* get(const std::string& key) const {
        if (type != Type::Object) return nullptr;
        auto it = obj_val.find(key);
        return (it == obj_val.end()) ? nullptr : &it->second;
    }

    std::string get_str(const std::string& key, const std::string& def = "") const {
        const JsonValue* v = get(key);
        return (v && v->type == Type::String) ? v->str_val : def;
    }

    std::int64_t get_int(const std::string& key, std::int64_t def = 0) const {
        const JsonValue* v = get(key);
        if (!v) return def;
        if (v->type == Type::Int) return v->int_val;
        if (v->type == Type::Double) return static_cast<std::int64_t>(v->double_val);
        return def;
    }

    bool get_bool(const std::string& key, bool def = false) const {
        const JsonValue* v = get(key);
        return (v && v->type == Type::Bool) ? v->bool_val : def;
    }
};

class JsonParser {
public:
    explicit JsonParser(const std::string& src) : s_(src) {}

    bool parse(JsonValue& out, std::string& err) {
        skip_ws();
        if (!parse_value(out, err)) return false;
        skip_ws();
        if (pos_ != s_.size()) {
            err = "Unexpected trailing characters at offset " + std::to_string(pos_);
            return false;
        }
        return true;
    }

private:
    const std::string& s_;
    std::size_t pos_ = 0;

    void skip_ws() {
        while (pos_ < s_.size() &&
               (s_[pos_] == ' ' || s_[pos_] == '\t' || s_[pos_] == '\r' || s_[pos_] == '\n')) {
            ++pos_;
        }
    }

    static void append_utf8(std::string& out, std::uint32_t cp) {
        if (cp <= 0x7Fu) {
            out.push_back(static_cast<char>(cp));
        } else if (cp <= 0x7FFu) {
            out.push_back(static_cast<char>(0xC0u | (cp >> 6)));
            out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
        } else if (cp <= 0xFFFFu) {
            out.push_back(static_cast<char>(0xE0u | (cp >> 12)));
            out.push_back(static_cast<char>(0x80u | ((cp >> 6) & 0x3Fu)));
            out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
        } else if (cp <= 0x10FFFFu) {
            out.push_back(static_cast<char>(0xF0u | (cp >> 18)));
            out.push_back(static_cast<char>(0x80u | ((cp >> 12) & 0x3Fu)));
            out.push_back(static_cast<char>(0x80u | ((cp >> 6) & 0x3Fu)));
            out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
        }
    }

    bool parse_hex4(std::uint32_t& out) {
        if (pos_ + 4 > s_.size()) return false;
        out = 0;
        for (int i = 0; i < 4; ++i) {
            char c = s_[pos_++];
            out <<= 4;
            if (c >= '0' && c <= '9') out |= static_cast<std::uint32_t>(c - '0');
            else if (c >= 'a' && c <= 'f') out |= static_cast<std::uint32_t>(c - 'a' + 10);
            else if (c >= 'A' && c <= 'F') out |= static_cast<std::uint32_t>(c - 'A' + 10);
            else return false;
        }
        return true;
    }

    bool parse_string(std::string& out, std::string& err) {
        if (pos_ >= s_.size() || s_[pos_] != '"') {
            err = "Expected '\"'";
            return false;
        }
        ++pos_;
        out.clear();
        while (pos_ < s_.size()) {
            char c = s_[pos_++];
            if (c == '"') return true;
            if (c == '\\') {
                if (pos_ >= s_.size()) {
                    err = "Unterminated escape";
                    return false;
                }
                char esc = s_[pos_++];
                switch (esc) {
                    case '"':  out.push_back('"'); break;
                    case '\\': out.push_back('\\'); break;
                    case '/':  out.push_back('/'); break;
                    case 'b':  out.push_back('\b'); break;
                    case 'f':  out.push_back('\f'); break;
                    case 'n':  out.push_back('\n'); break;
                    case 'r':  out.push_back('\r'); break;
                    case 't':  out.push_back('\t'); break;
                    case 'u': {
                        std::uint32_t cp = 0;
                        if (!parse_hex4(cp)) {
                            err = "Invalid \\u escape";
                            return false;
                        }
                        if (cp >= 0xD800u && cp <= 0xDBFFu && pos_ + 2 <= s_.size() &&
                            s_[pos_] == '\\' && s_[pos_ + 1] == 'u') {
                            pos_ += 2;
                            std::uint32_t low = 0;
                            if (parse_hex4(low) && low >= 0xDC00u && low <= 0xDFFFu) {
                                cp = 0x10000u + (((cp - 0xD800u) << 10) | (low - 0xDC00u));
                            }
                        }
                        append_utf8(out, cp);
                        break;
                    }
                    default:
                        err = std::string("Unknown escape \\") + esc;
                        return false;
                }
            } else {
                out.push_back(c);
            }
        }
        err = "Unterminated string";
        return false;
    }

    bool parse_number(JsonValue& out, std::string& err) {
        std::size_t start = pos_;
        if (pos_ < s_.size() && s_[pos_] == '-') ++pos_;
        while (pos_ < s_.size() && std::isdigit(static_cast<unsigned char>(s_[pos_]))) ++pos_;
        bool is_float = false;
        if (pos_ < s_.size() && s_[pos_] == '.') {
            is_float = true;
            ++pos_;
            while (pos_ < s_.size() && std::isdigit(static_cast<unsigned char>(s_[pos_]))) ++pos_;
        }
        if (pos_ < s_.size() && (s_[pos_] == 'e' || s_[pos_] == 'E')) {
            is_float = true;
            ++pos_;
            if (pos_ < s_.size() && (s_[pos_] == '+' || s_[pos_] == '-')) ++pos_;
            while (pos_ < s_.size() && std::isdigit(static_cast<unsigned char>(s_[pos_]))) ++pos_;
        }
        std::string tok = s_.substr(start, pos_ - start);
        if (tok.empty() || tok == "-") {
            err = "Invalid number";
            return false;
        }
        if (is_float) {
            out.type = JsonValue::Type::Double;
            out.double_val = std::strtod(tok.c_str(), nullptr);
        } else {
            out.type = JsonValue::Type::Int;
            out.int_val = std::strtoll(tok.c_str(), nullptr, 10);
        }
        return true;
    }

    bool parse_value(JsonValue& out, std::string& err) {
        skip_ws();
        if (pos_ >= s_.size()) {
            err = "Unexpected end of JSON";
            return false;
        }
        char c = s_[pos_];
        if (c == '"') {
            out.type = JsonValue::Type::String;
            return parse_string(out.str_val, err);
        }
        if (c == '{') {
            out.type = JsonValue::Type::Object;
            ++pos_;
            skip_ws();
            if (pos_ < s_.size() && s_[pos_] == '}') {
                ++pos_;
                return true;
            }
            while (true) {
                skip_ws();
                std::string key;
                if (!parse_string(key, err)) return false;
                skip_ws();
                if (pos_ >= s_.size() || s_[pos_] != ':') {
                    err = "Expected ':'";
                    return false;
                }
                ++pos_;
                JsonValue val;
                if (!parse_value(val, err)) return false;
                out.obj_val[std::move(key)] = std::move(val);
                skip_ws();
                if (pos_ >= s_.size()) {
                    err = "Unterminated object";
                    return false;
                }
                if (s_[pos_] == '}') {
                    ++pos_;
                    return true;
                }
                if (s_[pos_] != ',') {
                    err = "Expected ',' or '}'";
                    return false;
                }
                ++pos_;
            }
        }
        if (c == '[') {
            out.type = JsonValue::Type::Array;
            ++pos_;
            skip_ws();
            if (pos_ < s_.size() && s_[pos_] == ']') {
                ++pos_;
                return true;
            }
            while (true) {
                JsonValue elem;
                if (!parse_value(elem, err)) return false;
                out.arr_val.push_back(std::move(elem));
                skip_ws();
                if (pos_ >= s_.size()) {
                    err = "Unterminated array";
                    return false;
                }
                if (s_[pos_] == ']') {
                    ++pos_;
                    return true;
                }
                if (s_[pos_] != ',') {
                    err = "Expected ',' or ']'";
                    return false;
                }
                ++pos_;
            }
        }
        if (s_.compare(pos_, 4, "true") == 0) {
            pos_ += 4;
            out.type = JsonValue::Type::Bool;
            out.bool_val = true;
            return true;
        }
        if (s_.compare(pos_, 5, "false") == 0) {
            pos_ += 5;
            out.type = JsonValue::Type::Bool;
            out.bool_val = false;
            return true;
        }
        if (s_.compare(pos_, 4, "null") == 0) {
            pos_ += 4;
            out.type = JsonValue::Type::Null;
            return true;
        }
        if (c == '-' || std::isdigit(static_cast<unsigned char>(c))) {
            return parse_number(out, err);
        }
        err = std::string("Unexpected character: ") + c;
        return false;
    }
};

inline bool parse_json(const std::string& text, JsonValue& out, std::string& err) {
    JsonParser parser(text);
    return parser.parse(out, err);
}

// ---------------------------------------------------------------------------
// Exclusion Filter & Tier 1/2/3 Classifier
// ---------------------------------------------------------------------------

struct ExclusionFilter {
    std::vector<std::string> extra_dirs_lower;
    std::vector<std::string> extra_files_lower;
    std::vector<std::string> extra_exts_lower;

    bool is_excluded_dir(const std::string& name_utf8, const std::string& parent_dir_utf8 = "") const {
        std::string lower = to_lower_ascii(name_utf8);
        if (lower == ".git" || lower == "node_modules" || lower == "$recycle.bin") {
            return true;
        }
        // Default-exclude DCIM/.thumbnails anywhere in the tree
        if (lower == ".thumbnails") {
            std::string parent_norm = normalize_posix_rel_path(to_lower_ascii(parent_dir_utf8));
            if (parent_norm == "dcim" || ends_with_ascii(parent_norm, "/dcim")) {
                return true;
            }
        }
        for (const auto& d : extra_dirs_lower) {
            if (lower == d) return true;
        }
        return false;
    }

    bool is_excluded_file(const std::string& name_utf8) const {
        std::string lower = to_lower_ascii(name_utf8);
        if (lower == "thumbs.db") return true;
        if (lower.rfind(".thumbdata", 0) == 0) return true;
        if (lower.size() >= 4 && lower.compare(lower.size() - 4, 4, ".tmp") == 0) {
            return true;
        }
        for (const auto& f : extra_files_lower) {
            if (lower == f) return true;
        }
        for (const auto& ext : extra_exts_lower) {
            if (lower.size() >= ext.size() &&
                lower.compare(lower.size() - ext.size(), ext.size(), ext) == 0) {
                return true;
            }
        }
        return false;
    }
};

inline bool is_trashed_name(const std::string& filename_utf8) {
    return filename_utf8.rfind(".trashed-", 0) == 0;
}

inline std::string extract_ext_lower(const std::string& filename_utf8) {
    std::size_t dot = filename_utf8.rfind('.');
    if (dot == std::string::npos || dot == 0 || dot + 1 == filename_utf8.size()) {
        return "";
    }
    return to_lower_ascii(filename_utf8.substr(dot));
}

inline int classify_tier(const std::string& ext_lower) {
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
// Profile Config
// ---------------------------------------------------------------------------

struct RootConfig {
    std::string root_id;
    std::string path;
    std::string volume_id;
    std::string volume_fingerprint;
    std::string scope_rel_dir;
};

struct ProfileConfig {
    std::string node_id;
    std::string origin_id;
    std::string cache_path;
    std::vector<RootConfig> roots;
    ExclusionFilter exclusions;
};

inline bool load_profile_config(
    const std::string& json_text, ProfileConfig& out, std::string& err) {
    JsonValue root;
    if (!parse_json(json_text, root, err)) return false;
    if (root.type != JsonValue::Type::Object) {
        err = "Profile config must be a JSON object";
        return false;
    }

    out = ProfileConfig{};
    out.node_id = root.get_str("node_id");
    out.origin_id = root.get_str("origin_id");
    out.cache_path = root.get_str("cache_path");

    const JsonValue* roots_arr = root.get("roots");
    if (!roots_arr || roots_arr->type != JsonValue::Type::Array) {
        err = "Profile config must contain a 'roots' array";
        return false;
    }
    for (const auto& item : roots_arr->arr_val) {
        if (item.type != JsonValue::Type::Object) continue;
        RootConfig rc;
        rc.root_id = item.get_str("root_id");
        rc.path = item.get_str("path");
        rc.volume_id = item.get_str("volume_id");
        rc.volume_fingerprint = item.get_str("volume_fingerprint");
        rc.scope_rel_dir = normalize_posix_rel_path(item.get_str("scope_rel_dir"));
        if (!rc.root_id.empty() && !rc.path.empty()) {
            out.roots.push_back(std::move(rc));
        }
    }

    if (const JsonValue* ed = root.get("exclude_dirs"); ed && ed->type == JsonValue::Type::Array) {
        for (const auto& v : ed->arr_val) {
            if (v.type == JsonValue::Type::String && !v.str_val.empty()) {
                out.exclusions.extra_dirs_lower.push_back(to_lower_ascii(v.str_val));
            }
        }
    }
    if (const JsonValue* ef = root.get("exclude_files"); ef && ef->type == JsonValue::Type::Array) {
        for (const auto& v : ef->arr_val) {
            if (v.type == JsonValue::Type::String && !v.str_val.empty()) {
                out.exclusions.extra_files_lower.push_back(to_lower_ascii(v.str_val));
            }
        }
    }
    if (const JsonValue* ee = root.get("exclude_exts"); ee && ee->type == JsonValue::Type::Array) {
        for (const auto& v : ee->arr_val) {
            if (v.type == JsonValue::Type::String && !v.str_val.empty()) {
                out.exclusions.extra_exts_lower.push_back(to_lower_ascii(v.str_val));
            }
        }
    }
    return true;
}

// ---------------------------------------------------------------------------
// Atomic File Replace (zero delete APIs)
// ---------------------------------------------------------------------------

#ifdef _WIN32
inline std::wstring utf8_to_wide_common(const std::string& utf8) {
    if (utf8.empty()) return {};
    int needed = MultiByteToWideChar(
        CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), nullptr, 0);
    if (needed <= 0) return {};
    std::wstring out(static_cast<std::size_t>(needed), L'\0');
    MultiByteToWideChar(
        CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), out.data(), needed);
    return out;
}

inline bool atomic_replace_file_utf8(const std::string& tmp_path, const std::string& dst_path) {
    std::wstring w_tmp = utf8_to_wide_common(tmp_path);
    std::wstring w_dst = utf8_to_wide_common(dst_path);
    return MoveFileExW(w_tmp.c_str(), w_dst.c_str(), MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH) != 0;
}
#else
inline bool atomic_replace_file_utf8(const std::string& tmp_path, const std::string& dst_path) {
    return std::rename(tmp_path.c_str(), dst_path.c_str()) == 0;
}
#endif

// ---------------------------------------------------------------------------
// Local Hash Cache: (rel_path, byte_size, mtime_ns) -> {sha256, md5, crc32}
// Flushes crash checkpoint every 200 files or 500 MB hashed.
// ---------------------------------------------------------------------------

struct CacheEntry {
    std::uint64_t byte_size = 0;
    std::int64_t mtime_ns = 0;
    std::string sha256;
    std::string md5;
    std::string crc32;
};

class HashCache {
public:
    explicit HashCache(std::string path = "") : path_(std::move(path)) {}

    void set_path(std::string path) { path_ = std::move(path); }
    const std::string& path() const { return path_; }
    std::size_t size() const { return map_.size(); }

    void load() {
        map_.clear();
        if (path_.empty()) return;
#ifdef _WIN32
        std::wstring wpath = utf8_to_wide_common(path_);
        FILE* fp = _wfopen(wpath.c_str(), L"rb");
#else
        FILE* fp = std::fopen(path_.c_str(), "rb");
#endif
        if (!fp) return;

        std::string line;
        std::array<char, 4096> buf{};
        while (std::fgets(buf.data(), static_cast<int>(buf.size()), fp) != nullptr) {
            line += buf.data();
            if (!line.empty() && line.back() == '\n') {
                parse_line(line);
                line.clear();
            }
        }
        if (!line.empty()) {
            parse_line(line);
        }
        std::fclose(fp);
        dirty_ = false;
        files_since_flush_ = 0;
        bytes_since_flush_ = 0;
    }

    bool lookup(
        const std::string& key,
        std::uint64_t byte_size,
        std::int64_t mtime_ns,
        atlas::hash::HashResult& out) const {
        auto it = map_.find(key);
        if (it == map_.end()) return false;
        const CacheEntry& e = it->second;
        if (e.byte_size != byte_size || e.mtime_ns != mtime_ns) return false;
        out.byte_size = e.byte_size;
        out.sha256_hex = e.sha256;
        out.md5_hex = e.md5;
        out.crc32_hex = e.crc32;
        return true;
    }

    void put(
        const std::string& key,
        std::uint64_t byte_size,
        std::int64_t mtime_ns,
        const atlas::hash::HashResult& hr) {
        CacheEntry e;
        e.byte_size = byte_size;
        e.mtime_ns = mtime_ns;
        e.sha256 = hr.sha256_hex;
        e.md5 = hr.md5_hex;
        e.crc32 = hr.crc32_hex;
        map_[key] = std::move(e);
        dirty_ = true;
        ++files_since_flush_;
        bytes_since_flush_ += byte_size;
        if (files_since_flush_ >= kCheckpointFiles || bytes_since_flush_ >= kCheckpointBytes) {
            flush();
        }
    }

    bool flush() {
        if (path_.empty() || !dirty_) return true;
        const std::string tmp_path = path_ + ".part";
#ifdef _WIN32
        std::wstring wtmp = utf8_to_wide_common(tmp_path);
        FILE* fp = _wfopen(wtmp.c_str(), L"wb");
#else
        FILE* fp = std::fopen(tmp_path.c_str(), "wb");
#endif
        if (!fp) return false;

        std::string line;
        line.reserve(256);
        for (const auto& [k, v] : map_) {
            line.clear();
            line += "{\"k\":\"";
            line += json_escape(k);
            line += "\",\"s\":";
            line += std::to_string(v.byte_size);
            line += ",\"m\":";
            line += std::to_string(v.mtime_ns);
            line += ",\"h256\":\"";
            line += v.sha256;
            line += "\",\"md5\":\"";
            line += v.md5;
            line += "\",\"crc\":\"";
            line += v.crc32;
            line += "\"}\n";
            if (std::fwrite(line.data(), 1, line.size(), fp) != line.size()) {
                std::fclose(fp);
                return false;
            }
        }
        std::fflush(fp);
        if (std::fclose(fp) != 0) return false;
        if (!atomic_replace_file_utf8(tmp_path, path_)) return false;
        dirty_ = false;
        files_since_flush_ = 0;
        bytes_since_flush_ = 0;
        return true;
    }

private:
    std::string path_;
    std::unordered_map<std::string, CacheEntry> map_;
    bool dirty_ = false;
    std::uint64_t files_since_flush_ = 0;
    std::uint64_t bytes_since_flush_ = 0;

    void parse_line(const std::string& line) {
        if (line.size() < 2) return;
        JsonValue val;
        std::string err;
        if (!parse_json(line, val, err) || val.type != JsonValue::Type::Object) return;
        std::string k = val.get_str("k");
        if (k.empty()) return;
        CacheEntry e;
        e.byte_size = static_cast<std::uint64_t>(val.get_int("s", 0));
        e.mtime_ns = val.get_int("m", 0);
        e.sha256 = val.get_str("h256");
        e.md5 = val.get_str("md5");
        e.crc32 = val.get_str("crc");
        map_[std::move(k)] = std::move(e);
    }
};

// ---------------------------------------------------------------------------
// Gzipped NDJSON Snapshot Writer
// ---------------------------------------------------------------------------

struct RootCheckReport {
    std::string root_id;
    std::string path;
    std::string volume_id;
    std::string volume_fingerprint;
    std::string mount_point;
    std::string scope_rel_dir;
    bool case_sensitive = false;
    bool reachable = false;
    std::uint64_t free_bytes = 0;
    std::uint64_t total_bytes = 0;
};

struct SnapshotEntry {
    std::string root_id;
    std::string remote_id;
    std::string parent_dir;
    std::string filename;
    std::string ext;
    const char* kind = "BINARY";
    int tier = 3;
    std::uint64_t byte_size = 0;
    std::string sha256;
    std::string md5;
    std::string crc32;
    std::string mtime_utc;
    std::string captured_utc;
    bool is_trashed = false;
};

class SnapshotWriter {
public:
    SnapshotWriter() = default;
    ~SnapshotWriter() {
        if (gz_ != nullptr) {
            gzclose(gz_);
            gz_ = nullptr;
        }
    }

    SnapshotWriter(const SnapshotWriter&) = delete;
    SnapshotWriter& operator=(const SnapshotWriter&) = delete;

    bool open(const std::string& out_path_utf8) {
        final_path_ = out_path_utf8;
        part_path_ = out_path_utf8 + ".part";
#ifdef _WIN32
        std::wstring wpart = utf8_to_wide_common(part_path_);
        gz_ = gzopen_w(wpart.c_str(), "wb6");
#else
        gz_ = gzopen(part_path_.c_str(), "wb6");
#endif
        return gz_ != nullptr;
    }

    bool write_header(
        const std::string& node_id,
        const std::vector<RootCheckReport>& roots,
        const std::string& origin_id = "",
        const std::string& snapshot_uuid = "",
        const std::string& snapshot_utc = "") {
        std::ostringstream hdr;
        hdr << "{\"type\":\"header\""
            << ",\"schema_version\":" << kSchemaVersion
            << ",\"node_id\":\"" << json_escape(node_id) << "\"";
        if (!origin_id.empty()) {
            hdr << ",\"origin_id\":\"" << json_escape(origin_id) << "\"";
        }
        if (!snapshot_uuid.empty()) {
            hdr << ",\"snapshot_uuid\":\"" << json_escape(snapshot_uuid) << "\"";
        }
        if (!snapshot_utc.empty()) {
            hdr << ",\"snapshot_utc\":\"" << json_escape(snapshot_utc) << "\"";
        }
        hdr << ",\"roots_checked\":[";
        for (std::size_t i = 0; i < roots.size(); ++i) {
            if (i > 0) hdr << ",";
            const auto& r = roots[i];
            const std::string& fp = r.volume_fingerprint.empty() ? r.volume_id : r.volume_fingerprint;
            hdr << "{\"root_id\":\"" << json_escape(r.root_id) << "\""
                << ",\"path\":\"" << json_escape(r.path) << "\""
                << ",\"volume_id\":\"" << json_escape(r.volume_id) << "\""
                << ",\"volume_fingerprint\":\"" << json_escape(fp) << "\""
                << ",\"mount_point\":\"" << json_escape(r.mount_point) << "\""
                << ",\"scope_rel_dir\":\"" << json_escape(r.scope_rel_dir) << "\""
                << ",\"case_sensitive\":" << (r.case_sensitive ? "true" : "false")
                << ",\"reachable\":" << (r.reachable ? "true" : "false")
                << ",\"free_bytes\":" << r.free_bytes
                << "}";
        }
        hdr << "]}";
        return write_line(hdr.str());
    }

    bool write_entry(const SnapshotEntry& e) {
        std::ostringstream line;
        line << "{\"type\":\"entry\""
             << ",\"root_id\":\"" << json_escape(e.root_id) << "\""
             << ",\"remote_id\":\"" << json_escape(e.remote_id) << "\""
             << ",\"parent_dir\":\"" << json_escape(e.parent_dir) << "\""
             << ",\"filename\":\"" << json_escape(e.filename) << "\""
             << ",\"ext\":\"" << json_escape(e.ext) << "\""
             << ",\"kind\":\"" << e.kind << "\""
             << ",\"tier\":" << e.tier
             << ",\"byte_size\":" << e.byte_size
             << ",\"sha256\":\"" << e.sha256 << "\""
             << ",\"md5\":\"" << e.md5 << "\""
             << ",\"crc32\":\"" << e.crc32 << "\""
             << ",\"mtime_utc\":\"" << e.mtime_utc << "\""
             << ",\"captured_utc\":\"" << e.captured_utc << "\""
             << ",\"is_trashed\":" << (e.is_trashed ? "true" : "false")
             << ",\"meta_json\":{}}";
        return write_line(line.str());
    }

    bool finish() {
        if (gz_ == nullptr) return false;
        int rc = gzclose(gz_);
        gz_ = nullptr;
        if (rc != Z_OK) return false;
        return atomic_replace_file_utf8(part_path_, final_path_);
    }

private:
    gzFile gz_ = nullptr;
    std::string part_path_;
    std::string final_path_;

    bool write_line(const std::string& line) {
        if (gz_ == nullptr) return false;
        std::size_t written = 0;
        while (written < line.size()) {
            unsigned int chunk = static_cast<unsigned int>(
                std::min<std::size_t>(line.size() - written, 1u << 30));
            int w = gzwrite(gz_, line.data() + written, chunk);
            if (w <= 0) return false;
            written += static_cast<std::size_t>(w);
        }
        return gzwrite(gz_, "\n", 1) == 1;
    }
};

inline bool read_text_file_utf8(const std::string& path_utf8, std::string& out) {
#ifdef _WIN32
    std::wstring wp = utf8_to_wide_common(path_utf8);
    FILE* fp = _wfopen(wp.c_str(), L"rb");
#else
    FILE* fp = std::fopen(path_utf8.c_str(), "rb");
#endif
    if (!fp) return false;
    out.clear();
    std::array<char, 4096> buf{};
    while (true) {
        std::size_t n = std::fread(buf.data(), 1, buf.size(), fp);
        if (n > 0) out.append(buf.data(), n);
        if (n < buf.size()) break;
    }
    std::fclose(fp);
    return true;
}

inline std::string make_volume_fingerprint(
    const std::string& volume_uuid, const std::string& partition_serial) {
    if (!volume_uuid.empty() && !partition_serial.empty()) {
        return volume_uuid + ":" + partition_serial;
    }
    if (!volume_uuid.empty()) return volume_uuid;
    return partition_serial;
}

inline std::string read_atlas_volume_uuid(const std::string& dir_utf8) {
    if (dir_utf8.empty()) return "";
    std::string sep = "/";
#ifdef _WIN32
    sep = (dir_utf8.find('\\') != std::string::npos) ? "\\" : "/";
#endif
    std::string marker = dir_utf8;
    if (marker.back() != '/' && marker.back() != '\\') marker += sep;
    marker += ".atlas_volume.json";

    std::string text;
    if (!read_text_file_utf8(marker, text)) return "";
    JsonValue val;
    std::string err;
    if (!parse_json(text, val, err) || val.type != JsonValue::Type::Object) return "";
    std::string u = val.get_str("volume_uuid");
    if (u.empty()) u = val.get_str("uuid");
    return u;
}

inline std::string generate_uuid_v4_common() {
    std::array<std::uint8_t, 16> bytes{};
    bool ok = false;
#ifdef _WIN32
    HCRYPTPROV prov = 0;
    if (CryptAcquireContextW(&prov, nullptr, nullptr, PROV_RSA_FULL, CRYPT_VERIFYCONTEXT | CRYPT_SILENT)) {
        ok = (CryptGenRandom(prov, static_cast<DWORD>(bytes.size()), bytes.data()) != 0);
        CryptReleaseContext(prov, 0);
    }
    if (!ok) {
        std::uint64_t seed = static_cast<std::uint64_t>(GetTickCount64());
        seed ^= static_cast<std::uint64_t>(GetCurrentProcessId()) << 32;
        LARGE_INTEGER qpc{};
        QueryPerformanceCounter(&qpc);
        seed ^= static_cast<std::uint64_t>(qpc.QuadPart);
        for (std::size_t i = 0; i < bytes.size(); ++i) {
            seed = seed * 6364136223846793005ULL + 1442695040888963407ULL;
            bytes[i] = static_cast<std::uint8_t>(seed >> 56);
        }
    }
#else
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
        std::uint64_t seed = static_cast<std::uint64_t>(getpid()) << 32;
        seed ^= static_cast<std::uint64_t>(reinterpret_cast<std::uintptr_t>(&bytes));
        for (std::size_t i = 0; i < bytes.size(); ++i) {
            seed = seed * 6364136223846793005ULL + 1442695040888963407ULL;
            bytes[i] = static_cast<std::uint8_t>(seed >> 56);
        }
    }
#endif
    bytes[6] = static_cast<std::uint8_t>((bytes[6] & 0x0Fu) | 0x40u);
    bytes[8] = static_cast<std::uint8_t>((bytes[8] & 0x3Fu) | 0x80u);
    char buf[40];
    std::snprintf(
        buf, sizeof(buf),
        "%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x",
        bytes[0], bytes[1], bytes[2], bytes[3], bytes[4], bytes[5], bytes[6], bytes[7],
        bytes[8], bytes[9], bytes[10], bytes[11], bytes[12], bytes[13], bytes[14], bytes[15]);
    return std::string(buf);
}

#ifdef _WIN32
inline constexpr DWORD kCloudStubAttributes =
    FILE_ATTRIBUTE_OFFLINE |
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS |
    FILE_ATTRIBUTE_RECALL_ON_OPEN;

inline std::string get_windows_machine_guid() {
    HKEY hkey = nullptr;
    REGSAM flags = KEY_READ;
#ifdef KEY_WOW64_64KEY
    flags |= KEY_WOW64_64KEY;
#endif
    if (RegOpenKeyExW(
            HKEY_LOCAL_MACHINE,
            L"SOFTWARE\\Microsoft\\Cryptography",
            0,
            flags,
            &hkey) != ERROR_SUCCESS) {
        return "";
    }
    wchar_t buf[256]{};
    DWORD buf_bytes = sizeof(buf);
    DWORD type = 0;
    LONG rc = RegQueryValueExW(
        hkey, L"MachineGuid", nullptr, &type, reinterpret_cast<LPBYTE>(buf), &buf_bytes);
    RegCloseKey(hkey);
    if (rc != ERROR_SUCCESS || (type != REG_SZ && type != REG_EXPAND_SZ)) {
        return "";
    }
    std::size_t wlen = (buf_bytes / sizeof(wchar_t));
    while (wlen > 0 && buf[wlen - 1] == L'\0') --wlen;
    if (wlen == 0) return "";
    int needed = WideCharToMultiByte(
        CP_UTF8, 0, buf, static_cast<int>(wlen), nullptr, 0, nullptr, nullptr);
    if (needed <= 0) return "";
    std::string out(static_cast<std::size_t>(needed), '\0');
    WideCharToMultiByte(
        CP_UTF8, 0, buf, static_cast<int>(wlen), out.data(), needed, nullptr, nullptr);
    return out;
}
#endif

}  // namespace atlas::common
