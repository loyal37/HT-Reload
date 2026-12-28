#pragma once

#include <cstdint>
#include <string>

namespace ht {

struct UeGlobals {
    uintptr_t moduleBase = 0, moduleSize = 0, gNames = 0, gObjects = 0;
    int32_t numElements = 0, numChunks = 0;
    uint32_t currentNameBlock = 0;
    uintptr_t itemSize = 0;
    bool itemPacked = false;
    uintptr_t innerOffset = 0, structOffset = 0;
};

bool EnsureUeGlobalsResolved(UeGlobals* out, bool forceRefresh = false);
std::string CmdUeGlobals(bool forceRefresh = false);

}  // namespace ht
