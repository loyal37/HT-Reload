#include "ue_globals.h"
#include "diagnostics.h"
#include <cstdio>

namespace ht {

std::string JsonQuote(const std::string& text) {
    std::string out;
    out.reserve(text.size() + 8);
    for (char c : text) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (static_cast<unsigned char>(c) < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned char>(c));
                    out += buf;
                } else {
                    out += c;
                }
        }
    }
    return "\"" + out + "\"";
}

std::string CmdUeGlobals(bool forceRefresh) {
#ifdef HTRELOAD_NO_PROBE
    (void)forceRefresh;
    return R"({"cmd":"ue_globals","ok":false,"error":"probe_disabled"})";
#else
    UeGlobals g;
    const bool ok = EnsureUeGlobalsResolved(&g, forceRefresh);
    std::string json = R"({"cmd":"ue_globals","ok":)";
    json += JsonBool(ok);
    if (!ok) json += R"(,"error":"not_found")";
    return json + ",\"moduleBase\":" + std::to_string(g.moduleBase) +
           ",\"moduleSize\":" + std::to_string(g.moduleSize) + ",\"gNames\":" + std::to_string(g.gNames) +
           ",\"gObjects\":" + std::to_string(g.gObjects) + ",\"numElements\":" + std::to_string(g.numElements) +
           ",\"numChunks\":" + std::to_string(g.numChunks) + ",\"currentNameBlock\":" +
           std::to_string(g.currentNameBlock) + ",\"itemSize\":" + std::to_string(g.itemSize) +
           ",\"itemPacked\":" + JsonBool(g.itemPacked) +
           ",\"innerOffset\":" + std::to_string(g.innerOffset) +
           ",\"structOffset\":" + std::to_string(g.structOffset) + "}";
#endif
}

}  // namespace ht
