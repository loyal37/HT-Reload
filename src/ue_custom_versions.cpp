#include "ue_custom_versions.h"

#ifndef HTRELOAD_NO_PROBE
#include <array>
#include <bit>
#include <format>
#include <mutex>
#include <set>
#include <tuple>
#include "diagnostics.h"
#include "log.h"
#include "memory.h"
#include "ue_globals.h"
#include <winver.h>
#endif

namespace ht {
#ifndef HTRELOAD_NO_PROBE
namespace {

struct ExeVersion {
    std::string fixed, product, file;
};

ExeVersion ReadExeVersion() {
    ExeVersion result;
    std::wstring path(32768, L'\0');
    const DWORD length = GetModuleFileNameW(nullptr, path.data(), static_cast<DWORD>(path.size()));
    if (!length || length >= path.size()) return result;
    DWORD ignored;
    const DWORD size = GetFileVersionInfoSizeW(path.c_str(), &ignored);
    std::vector<unsigned char> bytes(size);
    if (!size || !GetFileVersionInfoW(path.c_str(), 0, size, bytes.data())) return result;
    void* data;
    UINT n;
    if (VerQueryValueW(bytes.data(), L"\\", &data, &n) && n >= sizeof(VS_FIXEDFILEINFO)) {
        const auto& v = *static_cast<const VS_FIXEDFILEINFO*>(data);
        if (v.dwSignature == VS_FFI_SIGNATURE)
            result.fixed = std::format("{}.{}.{}.{}", HIWORD(v.dwFileVersionMS), LOWORD(v.dwFileVersionMS),
                                       HIWORD(v.dwFileVersionLS), LOWORD(v.dwFileVersionLS));
    }

    struct Translation { WORD language, codepage; };
    const auto strings = [&](Translation t) {
        const auto prefix = std::format(L"\\StringFileInfo\\{:04x}{:04x}\\", t.language, t.codepage);
        const auto query = [&](const wchar_t* key, std::string& out) {
            if (out.empty() && VerQueryValueW(bytes.data(), (prefix + key).c_str(), &data, &n) && n > 1)
                out = Utf8(std::wstring(static_cast<const wchar_t*>(data), n - 1));
        };
        query(L"ProductVersion", result.product);
        query(L"FileVersion", result.file);
    };
    if (VerQueryValueW(bytes.data(), L"\\VarFileInfo\\Translation", &data, &n)) {
        const std::span translations(static_cast<const Translation*>(data), n / sizeof(Translation));
        for (const auto& t : translations) strings(t);
    }
    strings({0x0409, 1200});
    strings({0x0409, 1252});
    return result;
}

// FGuid is four little-endian words, not the layout of a Windows GUID.
using Guid = std::array<uint32_t, 4>;
constexpr Guid anchors[] = {
    {0x375EC13C, 0x06E448FB, 0xB50084F0, 0x262A717E},
    {0x697DD581, 0xE64F41AB, 0xAA4A51EC, 0xBEB7B628},
    {0xCFFC743F, 0x43B04480, 0x939114DF, 0x171D2073},
    {0x12F88B9F, 0x88754AFC, 0xA67CD90C, 0x383ABD29}, // Stock Dev-Rendering
    {0x9C54D522, 0xA8264FBE, 0x94210746, 0x61B482D0},
};

unsigned Anchor(const Guid& key) {
    for (unsigned i = 0; i < std::size(anchors); ++i)
        if (key == anchors[i]) return 1u << i;
    return 0;
}

std::string GuidText(const Guid& key) {
    return std::format("{:08X}-{:04X}-{:04X}-{:04X}-{:04X}{:08X}", key[0], key[1] >> 16,
                       key[1] & 0xffff, key[2] >> 16, key[2] & 0xffff, key[3]);
}

constexpr DWORD writable = PAGE_READWRITE | PAGE_WRITECOPY | PAGE_EXECUTE_READWRITE | PAGE_EXECUTE_WRITECOPY;
constexpr DWORD dataTypes = MEM_PRIVATE | MEM_IMAGE;
struct Hit { uintptr_t address; unsigned bit; };

std::vector<Hit> FindAnchors() {
    static constexpr auto firstByte = [] {
        std::array<bool, 256> possible{};
        for (const auto& key : anchors) possible[key[0] & 255] = true;
        return possible;
    }();
    std::vector<Hit> hits;
    SYSTEM_INFO info{};
    GetSystemInfo(&info);
    memory::VisitReadableChunks(reinterpret_cast<uintptr_t>(info.lpMinimumApplicationAddress),
        reinterpret_cast<uintptr_t>(info.lpMaximumApplicationAddress) + 1, sizeof(Guid) - 1,
        [&](uintptr_t base, std::span<const unsigned char> bytes) {
            for (size_t i = (0 - base) & 3; i + sizeof(Guid) <= bytes.size(); i += 4) {
                if (!firstByte[bytes[i]]) continue;
                Guid key;
                std::memcpy(&key, bytes.data() + i, sizeof(key));
                if (const auto bit = Anchor(key)) hits.push_back({base + i, bit});
            }
            return true;
        }, writable, dataTypes);
    return hits;
}

struct Slot {
    Guid key;
    int32_t version, references;
    uintptr_t validator;
    uint32_t comparison, number;
};
static_assert(sizeof(Slot) == 40 && offsetof(Slot, validator) == 24 && offsetof(Slot, comparison) == 32);

struct Layout {
    size_t stride;
    bool validator, friendly;
};

bool Valid(Slot& s, Layout layout, uint32_t nameLimit) {
    constexpr Guid erased{UINT32_MAX, UINT32_MAX, UINT32_MAX, UINT32_MAX};
    if (s.key == Guid{} || s.key == erased || s.version < 0 || s.version > 100000 ||
        s.references < 1 || s.references > 1000000) return false;
    if (!layout.validator && layout.friendly) {
        s.comparison = static_cast<uint32_t>(s.validator);
        s.number = static_cast<uint32_t>(s.validator >> 32);
        s.validator = 0;
    }
    if (layout.friendly && (s.number || !s.comparison || s.comparison >= nameLimit)) return false;
    if (!s.validator) return true;
    MEMORY_BASIC_INFORMATION r{};
    return VirtualQuery(reinterpret_cast<LPCVOID>(s.validator), &r, sizeof(r)) && r.Type == MEM_IMAGE &&
           memory::ReadableRegion(r, PAGE_EXECUTE | memory::kExecutableRead);
}

struct Table {
    uintptr_t first = 0, last = 0;
    Layout layout{};
    unsigned mask = 0;
    std::vector<std::string> entries;

    auto Rank() const {
        const size_t span = first ? 1 + (last - first) / layout.stride : 0;
        return std::tuple(std::popcount(mask), entries.size() * 2 > span, entries.size(), layout.stride);
    }
};

Table Walk(uintptr_t seed, Layout layout, uint32_t nameLimit) {
    Table table;
    table.layout = layout;
    std::set<Guid> seen;
    size_t remaining = 2048;
    MEMORY_BASIC_INFORMATION origin{};
    if (!VirtualQuery(reinterpret_cast<LPCVOID>(seed), &origin, sizeof(origin)) ||
        !memory::ReadableRegion(origin, writable) || !(origin.Type & dataTypes)) return table;
    const auto walk = [&](uintptr_t at, bool backward) {
        auto region = origin;
        unsigned misses = 0;
        while (remaining && misses < 64) {
            --remaining;
            const auto base = reinterpret_cast<uintptr_t>(region.BaseAddress);
            if (at < base || at + layout.stride > base + region.RegionSize) {
                if (!VirtualQuery(reinterpret_cast<LPCVOID>(at), &region, sizeof(region)) ||
                    region.AllocationBase != origin.AllocationBase || !memory::ReadableRegion(region, writable) ||
                    at + layout.stride > reinterpret_cast<uintptr_t>(region.BaseAddress) + region.RegionSize) break;
            }
            Slot s{};
            if (!memory::ReadMemory(at, &s, std::min(layout.stride, sizeof(s)), &region)) break;
            if (Valid(s, layout, nameLimit)) {
                misses = 0;
                if (seen.insert(s.key).second) {
                    table.mask |= Anchor(s.key);
                    if (!table.first || at < table.first) table.first = at;
                    table.last = std::max(at, table.last);
                    table.entries.push_back(std::format(
                        R"({{"guid":"{}","version":{},"referenceCount":{},"validator":"0x{:X}","friendlyNameComparison":{},"friendlyNameNumber":{}}})",
                        GuidText(s.key), s.version, s.references, s.validator, s.comparison, s.number));
                }
            } else {
                ++misses;
            }
            at = backward ? at - layout.stride : at + layout.stride;
        }
    };
    walk(seed - layout.stride, true);
    std::reverse(table.entries.begin(), table.entries.end());
    walk(seed, false);
    return table;
}

Table Locate(bool refresh) {
    UeGlobals globals;
    EnsureUeGlobalsResolved(&globals, refresh);
    uint32_t nameLimit = 8192u << 16;
    if (globals.gNames && globals.currentNameBlock < 8192) {
        nameLimit = (globals.currentNameBlock + 1) << 16;
        uint32_t cursor;
        if (memory::ReadMemory(globals.gNames + 12, &cursor, sizeof(cursor)) && cursor <= 131072)
            nameLimit = (globals.currentNameBlock << 16) + cursor / 2;
    }

    const auto hits = FindAnchors();
    Table best;
    constexpr Layout layouts[] = {{48, true, true}, {40, true, true}, {32, true, false},
                                  {32, false, true}, {24, false, false}};
    for (const auto layout : layouts) {
        // Sorted hits in one residue class are separated by exact multiples of this stride.
        std::array<Hit, 48> previous{};
        for (const auto hit : hits) {
            auto& prev = previous[hit.address % layout.stride];
            if (prev.bit && prev.bit != hit.bit && hit.address - prev.address <= 256 * 1024) {
                auto candidate = Walk(prev.address, layout, nameLimit);
                // A sparse set can also align on smaller strides (e.g. 96 % 32 == 0).
                // For the same anchors prefer the more fully validated layout. Otherwise
                // name/hash bytes may masquerade as extra GUIDs at the shorter stride.
                const bool sameTable = prev.address >= best.first && prev.address <= best.last &&
                    candidate.mask == best.mask && layout.stride < best.layout.stride;
                if (!sameTable && std::popcount(candidate.mask) >= 2 && candidate.Rank() > best.Rank())
                    best = std::move(candidate);
            }
            prev = hit;
        }
    }
    return best;
}

std::string Inspect(bool refresh) {
    const auto v = ReadExeVersion();
    const auto table = Locate(refresh);
    std::string json = table.first ? R"({"ok":true)" : R"({"ok":false,"error":"not_found")";
    json += ",\"fileVersion\":" + JsonQuote(v.fixed.empty() ? v.file : v.fixed) +
            ",\"productVersion\":" + JsonQuote(v.product);
    if (!v.file.empty()) json += ",\"fileVersionString\":" + JsonQuote(v.file);
    if (!table.first) return json + "}";
    json += std::format(R"(,"tableAddress":"0x{:X}","stride":{},"hasValidator":{},"hasFriendlyName":{},"count":{},"versions":[)",
                        table.first, table.layout.stride, table.layout.validator, table.layout.friendly, table.entries.size());
    for (const auto& entry : table.entries) {
        if (json.back() != '[') json += ',';
        json += entry;
    }
    return json + "]}";
}

}  // namespace
#endif

std::string CmdUeCustomVersions(bool forceRefresh) {
#ifdef HTRELOAD_NO_PROBE
    (void)forceRefresh;
    return R"({"ok":false,"error":"probe_disabled"})";
#else
    static std::mutex mutex;
    static std::string cached;
    std::lock_guard lock(mutex);
    if (forceRefresh || cached.empty()) cached = Inspect(forceRefresh);
    return cached;
#endif
}

}  // namespace ht
