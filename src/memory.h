#pragma once

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <span>
#include <vector>

#include <windows.h>
#include <psapi.h>

namespace ht::memory {

struct ModuleRange {
    uintptr_t base = 0;
    size_t size = 0;
    bool operator==(const ModuleRange&) const = default;
};

inline ModuleRange MainModule() {
    MODULEINFO info{};
    if (!K32GetModuleInformation(GetCurrentProcess(), GetModuleHandleW(nullptr), &info, sizeof(info))) return {};
    return {reinterpret_cast<uintptr_t>(info.lpBaseOfDll), info.SizeOfImage};
}

constexpr DWORD kExecutableRead = PAGE_EXECUTE_READ | PAGE_EXECUTE_READWRITE | PAGE_EXECUTE_WRITECOPY;
constexpr DWORD kReadable = PAGE_READONLY | PAGE_READWRITE | PAGE_WRITECOPY | kExecutableRead;

inline bool ReadableRegion(const MEMORY_BASIC_INFORMATION& region, DWORD protections = kReadable) {
    return region.State == MEM_COMMIT && !(region.Protect & PAGE_GUARD) && (region.Protect & protections);
}

// VirtualQuery may walk the entire remainder of a large allocation. Reuse its
// bounds within a single batch/scan only. ReadProcessMemory still checks every copy.
inline bool Readable(uintptr_t address, size_t size, MEMORY_BASIC_INFORMATION* last = nullptr) {
    if (!address || !size || size > UINTPTR_MAX - address) return false;
    const uintptr_t end = address + size;
    if (last && ReadableRegion(*last)) {
        const auto base = reinterpret_cast<uintptr_t>(last->BaseAddress);
        if (address >= base && end <= base + last->RegionSize) return true;
    }
    while (address < end) {
        MEMORY_BASIC_INFORMATION region{};
        if (!VirtualQuery(reinterpret_cast<LPCVOID>(address), &region, sizeof(region)) ||
            !ReadableRegion(region)) return false;
        if (last) *last = region;
        address = reinterpret_cast<uintptr_t>(region.BaseAddress) + region.RegionSize;
    }
    return true;
}

inline bool ReadMemory(uintptr_t address, void* buffer, size_t length, MEMORY_BASIC_INFORMATION* last = nullptr) {
    SIZE_T copied = 0;
    if (!Readable(address, length, last)) return false;
    if (ReadProcessMemory(GetCurrentProcess(), reinterpret_cast<LPCVOID>(address), buffer, length, &copied) &&
        copied == length) return true;
    if (last) *last = {};
    return false;
}

// The visitor sees local bytes and their original address. Carry only across consecutive
// successful reads, including readable pages on either side of a protection boundary.
template<class Visit>
size_t VisitReadableChunks(uintptr_t address, uintptr_t end, size_t overlap, Visit visit,
                           DWORD protections = kReadable, DWORD types = 0) {
    constexpr size_t chunkSize = 64 * 1024;
    SYSTEM_INFO system{};
    GetSystemInfo(&system);
    std::vector<unsigned char> buffer(chunkSize + overlap);
    const uintptr_t scratch = reinterpret_cast<uintptr_t>(buffer.data());
    const uintptr_t scratchEnd = scratch + buffer.size();
    size_t carry = 0, copied = 0;
    while (address < end) {
        // A process-wide scan can encounter its own scratch buffer.
        if (address >= scratch && address < scratchEnd) {
            address = scratchEnd;
            carry = 0;
            continue;
        }
        MEMORY_BASIC_INFORMATION region{};
        if (!VirtualQuery(reinterpret_cast<LPCVOID>(address), &region, sizeof(region))) break;
        uintptr_t regionEnd = std::min(end, reinterpret_cast<uintptr_t>(region.BaseAddress) + region.RegionSize);
        if (address < scratch) regionEnd = std::min(regionEnd, scratch);
        if (!ReadableRegion(region, protections) || (types && !(region.Type & types))) {
            address = regionEnd;
            carry = 0;
            continue;
        }
        while (address < regionEnd) {
            size_t length = std::min(chunkSize, regionEnd - address);
            if (!ReadMemory(address, buffer.data() + carry, length, &region)) {
                // A page may have changed since VirtualQuery. Recover readable neighbors.
                length = std::min<size_t>(length, system.dwPageSize - address % system.dwPageSize);
                if (!ReadMemory(address, buffer.data() + carry, length)) {
                    address += length;
                    carry = 0;
                    continue;
                }
            }
            copied += length;
            const size_t total = carry + length;
            if (!visit(address - carry, std::span<const unsigned char>(buffer.data(), total))) return copied;
            carry = std::min(overlap, total);
            std::memmove(buffer.data(), buffer.data() + total - carry, carry);
            address += length;
        }
    }
    return copied;
}

}  // namespace ht::memory
