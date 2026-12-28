#include "pipe_request.h"

#include <algorithm>
#include <array>
#include <charconv>
#include <stdexcept>
#include <string_view>
#include <windows.h>

namespace ht::pipe {
namespace {

[[noreturn]] void Invalid() { throw std::invalid_argument("invalid_request"); }

class Parser {
    std::string_view input;

    void Space() {
        const size_t next = input.find_first_not_of(" \t\r\n");
        input.remove_prefix(next == input.npos ? input.size() : next);
    }
    bool Take(char ch) {
        Space();
        if (!input.starts_with(ch)) return false;
        input.remove_prefix(1);
        return true;
    }
    void Expect(char ch) { if (!Take(ch)) Invalid(); }

    wchar_t HexUnit() {
        if (input.size() < 4) Invalid();
        unsigned value;
        const char* end = input.data() + 4;
        const auto parsed = std::from_chars(input.data(), end, value, 16);
        if (parsed.ec != std::errc{} || parsed.ptr != end) Invalid();
        input.remove_prefix(4);
        return static_cast<wchar_t>(value);
    }
    void Unicode(std::string& text) {
        wchar_t pair[2] = {HexUnit(), 0};
        int units = 1;
        if (pair[0] >= 0xd800 && pair[0] <= 0xdbff) {
            if (!input.starts_with("\\u")) Invalid();
            input.remove_prefix(2);
            pair[1] = HexUnit();
            ++units;
        }
        char bytes[4];
        const int count = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, pair, units,
                                              bytes, sizeof(bytes), nullptr, nullptr);
        if (!count) Invalid();
        text.append(bytes, static_cast<size_t>(count));
    }
    std::string String() {
        Expect('"');
        std::string text;
        while (!input.empty()) {
            const char ch = input.front();
            input.remove_prefix(1);
            if (ch == '"') return text;
            if (static_cast<unsigned char>(ch) < 32) Invalid();
            if (ch != '\\') { text += ch; continue; }
            if (input.empty()) Invalid();
            const char escape = input.front();
            input.remove_prefix(1);
            switch (escape) {
                case '"': case '\\': case '/': text += escape; break;
                case 'b': text += '\b'; break;
                case 'f': text += '\f'; break;
                case 'n': text += '\n'; break;
                case 'r': text += '\r'; break;
                case 't': text += '\t'; break;
                case 'u': Unicode(text); break;
                default: Invalid();
            }
        }
        Invalid();
    }
    uint64_t Integer() {
        Space();
        if (input.empty()) Invalid();
        const char* start = input.data();
        uint64_t value;
        const auto parsed = std::from_chars(start, start + input.size(), value);
        if (parsed.ec != std::errc{} || (*start == '0' && parsed.ptr != start + 1)) Invalid();
        input.remove_prefix(static_cast<size_t>(parsed.ptr - start));
        return value;
    }
    uintptr_t Address() {
        Space();
        if (!input.starts_with('"')) return Integer();
        const auto string = String();
        std::string_view digits(string);
        if (digits.starts_with("0x") || digits.starts_with("0X")) digits.remove_prefix(2);
        uintptr_t value;
        const char* end = digits.data() + digits.size();
        const auto parsed = std::from_chars(digits.data(), end, value, 16);
        if (parsed.ec != std::errc{} || parsed.ptr != end) Invalid();
        return value;
    }
    uint32_t Number32() {
        const uint64_t n = Integer();
        if (n > UINT32_MAX) Invalid();
        return static_cast<uint32_t>(n);
    }
    bool Boolean() {
        Space();
        if (input.starts_with("true")) { input.remove_prefix(4); return true; }
        if (input.starts_with("false")) { input.remove_prefix(5); return false; }
        Invalid();
    }
    Spans Reads() {
        Expect('[');
        Spans spans;
        uint32_t total = 0;
        if (Take(']')) return spans;
        do {
            Expect('[');
            const uintptr_t addr = Address();
            Expect(',');
            const uint32_t size = Number32();
            Expect(']');
            if (spans.size() == 512 || !size || size > kMaxRead - total) Invalid();
            spans.emplace_back(addr, size);
            total += size;
        } while (Take(','));
        Expect(']');
        return spans;
    }
public:
    explicit Parser(std::string_view bytes) : input(bytes) {}

    Request Object() {
        constexpr std::array<std::string_view, 10> keys = {
            "op", "line", "refresh", "addr", "size", "reads", "resource", "offset", "mip", "slice"};
        unsigned seen = 0;
        Request request;
        Expect('{');
        do {
            const auto key = String();
            const auto field = std::find(keys.begin(), keys.end(), key);
            if (field == keys.end()) Invalid();
            const auto index = field - keys.begin();
            const unsigned bit = 1u << index;
            if (seen & bit) Invalid();
            seen |= bit;
            Expect(':');
            switch (index) {
                case 0: request.op = String(); break;
                case 1: request.line = String(); break;
                case 2: request.refresh = Boolean(); break;
                case 3: request.addr = Address(); break;
                case 4: request.size = Number32(); break;
                case 5: request.reads = Reads(); break;
                case 6: request.resource = Address(); break;
                case 7: request.offset = Integer(); break;
                case 8: request.mip = Number32(); break;
                case 9: request.slice = Number32(); break;
            }
        } while (Take(','));
        Expect('}');
        Space();
        if (!input.empty() || request.op.empty()) Invalid();
        // The registry query takes only "op" and the optional boolean "refresh".
        constexpr unsigned queryFields = (1u << 0) | (1u << 2);
        if (request.op == kCustomVersions && (seen & ~queryFields)) Invalid();
        const auto limit = request.op == "read_d3d12_buffer" ? kMaxPayload : kMaxRead;
        if (request.size && (!*request.size || *request.size > limit)) Invalid();
        return request;
    }
};

}  // namespace

Request ParseRequest(const std::string& header) {
    if (header.empty() || header.size() > kMaxHeader ||
        !MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, header.data(),
                             static_cast<int>(header.size()), nullptr, 0)) Invalid();
    return Parser(header).Object();
}

}  // namespace ht::pipe
