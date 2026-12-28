#include "diagnostics.h"

#include "d3d12_readback.h"
#include "image.h"
#include "log.h"
#include "objects.h"
#include "pipe_server.h"
#include "reflect.h"
#include "ue_globals.h"

namespace ht {
namespace {
namespace fs = std::filesystem;

HANDLE stopEvent = nullptr;
const char* coreVersion = "";
fs::path root;
std::mutex queries;
std::mutex snapshotLock;
bool watcherReady = false;
std::map<std::wstring, int> snapshot;

// Keep scans independent of the watcher's work on the engine thread.
Image image;
ObjectSystem objects;
size_t innerOffset = 0, structOffset = 0;

std::wstring Lower(std::wstring value) {
    CharLowerBuffW(value.data(), static_cast<DWORD>(value.size()));
    return value;
}

std::string PathString(const fs::path& path) {
    return JsonQuote(Utf8(path.wstring()));
}

std::string Packages(bool modsOnly, const std::string& filter) {
    std::map<std::wstring, int> mounted;
    bool ready;
    {
        std::lock_guard lock(snapshotLock);
        ready = watcherReady;
        mounted = snapshot;
    }
    const auto wanted = Lower(fs::path(std::u8string(filter.begin(), filter.end())).wstring());
    std::string list;
    size_t count = 0;
    std::error_code error;
    fs::recursive_directory_iterator it(root, fs::directory_options::skip_permission_denied, error);
    for (; !error && it != fs::recursive_directory_iterator(); it.increment(error)) {
        const auto& path = it->path();
        if (GetFileAttributesW(path.c_str()) & FILE_ATTRIBUTE_REPARSE_POINT) {
            it.disable_recursion_pending();
            continue;
        }
        if (Lower(path.extension().wstring()) != L".pak" || !it->is_regular_file(error)) continue;
        const auto key = Lower(path.wstring());
        const auto entry = mounted.find(key);
        if ((modsOnly ? path.parent_path() == root : entry == mounted.end()) ||
            key.find(wanted) == std::wstring::npos) continue;
        if (count++) list += ",";
        const char* source = entry == mounted.end() ? "untracked" :
                             entry->second == 0 ? "startup_assumption" : "mount_returned_success";
        list += "{\"path\":" + PathString(path) + ",\"relPath\":" + PathString(path.lexically_relative(root)) +
                ",\"source\":" + JsonQuote(source);
        if (entry != mounted.end() && entry->second > 0)
            list += ",\"sequence\":" + std::to_string(entry->second);
        list += "}";
    }
    return std::string("{\"ok\":true,\"watcherReady\":") + JsonBool(ready) +
           ",\"complete\":" + JsonBool(!error) + ",\"count\":" + std::to_string(count) +
           (modsOnly ? ",\"cmd\":\"mods\",\"mods\":[" : ",\"cmd\":\"pkgs\",\"paks\":[") + list + "]}";
}
}  // namespace

void PublishPaks(const std::map<std::wstring, int>& mounted) {
    std::lock_guard lock(snapshotLock);
    if (mounted != snapshot) snapshot = mounted;
    watcherReady = true;
}

std::string Query(const std::string& line) {
    if (line == "status") {
        std::lock_guard lock(snapshotLock);
        return "{\"cmd\":\"status\",\"ok\":true,\"coreVersion\":" + JsonQuote(coreVersion) +
               ",\"discoveryRoot\":" + PathString(root) + ",\"watcherReady\":" + JsonBool(watcherReady) +
               ",\"tracked\":" + std::to_string(snapshot.size()) + "}";
    }
    if (line == "mods") return Packages(true, {});
    if (line == "pkgs" || line.starts_with("pkgs ")) return Packages(false, line.size() > 5 ? line.substr(5) : "");
    return R"({"ok":false,"error":"unknown_query"})";
}

bool EnsureUeGlobalsResolved(UeGlobals* out, bool refresh) {
    if (refresh || !objects.Ready()) {
        if (!image.Open()) return false;
        image.Refresh();
        ObjectSystem next;
        if (!next.Locate(image)) return false;
        ObjectView view(next);
        Reflection reflection(next, view);
        innerOffset = reflection.InnerOffset();
        structOffset = reflection.StructOffset();
        objects = next;
    }
    out->innerOffset = innerOffset;
    out->structOffset = structOffset;
    out->moduleBase = image.base;
    out->moduleSize = image.end - image.base;
    return objects.Globals(*out);
}

Diagnostics::Diagnostics(const CoreHost& host, void* stop, const fs::path& paksDir, const char* version) {
    root = paksDir;
    coreVersion = version;
    stopEvent = stop;
    if (StartPipeServer(host, stopEvent, queries))
        Log("Diagnostics ready: ht-reload-%lu, generation %u", GetCurrentProcessId(), host.generation);
    else
        Log("Diagnostics pipe unavailable; the file command channel is unaffected");
}

Diagnostics::~Diagnostics() {
    SetEvent(stopEvent);
    while (!StopPipeServer()) {}
    while (!ShutdownD3D12Readback()) Sleep(100);
}

}  // namespace ht
