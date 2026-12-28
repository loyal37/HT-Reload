#pragma once

#include <cstdint>
#include <vector>

namespace ht {

struct D3D12Readback {
    const char* error = nullptr;
    uint64_t width = 0;
    uint32_t height = 0, format = 0, mipLevels = 0, arraySize = 0, rowSize = 0, numRows = 0;
    uint32_t mipWidth = 0, mipHeight = 0;
    std::vector<unsigned char> bytes{};
};

D3D12Readback ReadD3D12Buffer(uintptr_t resource, uint64_t offset, uint32_t size);
D3D12Readback ReadD3D12Texture(uintptr_t resource, uint32_t mip, uint32_t slice);
// False while the GPU still owns a submitted copy. The shell will retry CoreStop.
bool ShutdownD3D12Readback();

}  // namespace ht
