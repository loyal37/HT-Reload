#pragma once

#include <cstdint>
#include <optional>
#include <string>
#include <utility>
#include <vector>

namespace ht::pipe {

constexpr uint32_t kMaxHeader = 1u << 20, kMaxPayload = 64u << 20, kMaxRead = 4u << 20;
inline constexpr char kCustomVersions[] = "ue_custom_versions";
using Spans = std::vector<std::pair<uintptr_t, uint32_t>>;

struct Request {
    std::string op;
    std::optional<std::string> line;
    std::optional<uintptr_t> addr;
    std::optional<uintptr_t> resource;
    std::optional<uint32_t> size;
    uint64_t offset = 0;
    uint32_t mip = 0, slice = 0;
    std::optional<Spans> reads;
    bool refresh = false;
};

// Throws invalid_argument for malformed JSON, duplicate keys or out-of-range spans.
Request ParseRequest(const std::string& header);

}  // namespace ht::pipe
