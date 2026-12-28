#include "pipe_server.h"

#include <atomic>
#include <sddl.h>
#include <stdexcept>
#include "diagnostics.h"
#include "d3d12_readback.h"
#include "log.h"
#include "memory.h"
#include "pipe_request.h"
#include "ue_custom_versions.h"
#include "ue_globals.h"

namespace ht {
namespace {

// One stream per worker. A partial frame or a blocked write must never stall other clients.
constexpr DWORD kMaxClients = 8;
static_assert(kMaxClients <= MAXIMUM_WAIT_OBJECTS);

struct PipeInstance {
    HANDLE serverPipe = INVALID_HANDLE_VALUE, ioEvent = nullptr;

    HANDLE Start(const wchar_t* name, SECURITY_ATTRIBUTES& security, bool first);
    bool Complete(BOOL issued, OVERLAPPED& ov, DWORD& bytes, bool connect = false);
    bool Transfer(void* data, size_t length, bool write = false);
    bool OneFrame();
    void Close() {
        if (ioEvent) CloseHandle(ioEvent);
        if (serverPipe != INVALID_HANDLE_VALUE) CloseHandle(serverPipe);
        *this = {};
    }
};

PipeInstance instances[kMaxClients];
HANDLE pipeThreads[kMaxClients]{};
std::atomic<DWORD> threadCount{0};
HANDLE stopEvent = nullptr;
CoreHost pipeHost{};
std::mutex* commandMutex = nullptr;

bool Stopping() { return WaitForSingleObject(stopEvent, 0) != WAIT_TIMEOUT; }

// Reap an issued operation before its OVERLAPPED and buffer go out of scope.
bool PipeInstance::Complete(BOOL issued, OVERLAPPED& ov, DWORD& bytes, bool connect) {
    if (!issued) {
        const DWORD error = GetLastError();
        if (connect && error == ERROR_PIPE_CONNECTED) return true;
        if (error != ERROR_IO_PENDING) return false;
        const HANDLE events[] = {stopEvent, ioEvent};
        if (WaitForMultipleObjects(2, events, FALSE, INFINITE) != WAIT_OBJECT_0 + 1) {
            CancelIoEx(serverPipe, &ov);
            GetOverlappedResult(serverPipe, &ov, &bytes, TRUE);
            return false;
        }
    }
    return GetOverlappedResult(serverPipe, &ov, &bytes, FALSE) != FALSE;
}

bool PipeInstance::Transfer(void* data, size_t length, bool write) {
    auto* cursor = static_cast<unsigned char*>(data);
    while (length && !Stopping()) {
        OVERLAPPED ov{};
        ov.hEvent = ioEvent;
        ResetEvent(ioEvent);
        const DWORD n = static_cast<DWORD>(length);
        DWORD bytes = 0;
        const BOOL issued = write ? WriteFile(serverPipe, cursor, n, nullptr, &ov)
                                  : ReadFile(serverPipe, cursor, n, nullptr, &ov);
        if (!Complete(issued, ov, bytes) || !bytes) return false;
        cursor += bytes;
        length -= bytes;
    }
    return length == 0;
}

struct Reply {
    std::string header;
    std::vector<unsigned char> payload{};
};

Reply Error(const char* code) { return {"{\"ok\":false,\"error\":" + JsonQuote(code) + "}"}; }

Reply Dispatch(const pipe::Request& r) {
    if (r.op == "ping") {
#ifdef HTRELOAD_NO_PROBE
        constexpr bool enabled = false;
#else
        constexpr bool enabled = true;
#endif
        return {"{\"ok\":true,\"pid\":" + std::to_string(GetCurrentProcessId()) +
                ",\"generation\":" + std::to_string(pipeHost.generation) + ",\"abi\":" +
                std::to_string(pipeHost.abi) + ",\"protocol\":1,\"maxClients\":" + std::to_string(threadCount.load()) +
                ",\"probeEnabled\":" + JsonBool(enabled) + "}"};
    }
    if (r.op == "command") {
        if (!r.line || r.line->find('\0') != std::string::npos) return Error("invalid_request");
        std::lock_guard lock(*commandMutex);
        if (Stopping()) return Error("stopping");
        return {"{\"ok\":true,\"result\":" + Query(*r.line) + "}"};
    }
    if (r.op == "ue_globals" || r.op == pipe::kCustomVersions) {
        std::lock_guard lock(*commandMutex);
        if (Stopping()) return Error("stopping");
        return {r.op == "ue_globals" ? CmdUeGlobals(r.refresh) : CmdUeCustomVersions(r.refresh)};
    }
    if (r.op != "read_mem" && r.op != "read_batch" &&
        r.op != "read_d3d12_buffer" && r.op != "read_d3d12_texture") return Error("unknown_op");
#ifdef HTRELOAD_NO_PROBE
    return Error("probe_disabled");
#else
    if (r.op == "read_d3d12_buffer" || r.op == "read_d3d12_texture") {
        const bool buffer = r.op == "read_d3d12_buffer";
        if (!r.resource || (buffer && !r.size)) return Error("invalid_request");
        auto result = buffer ? ReadD3D12Buffer(*r.resource, r.offset, *r.size)
                             : ReadD3D12Texture(*r.resource, r.mip, r.slice);
        if (result.error) return Error(result.error);
        std::string header = "{\"ok\":true,\"sync_mode\":\"zero_hook_best_effort\",\"size\":" +
                             std::to_string(result.bytes.size());
        if (buffer) {
            header += ",\"resourceWidth\":" + std::to_string(result.width);
        } else {
            header += ",\"width\":" + std::to_string(result.width) + ",\"height\":" + std::to_string(result.height) +
                      ",\"format\":" + std::to_string(result.format) + ",\"mip\":" + std::to_string(r.mip) +
                      ",\"slice\":" + std::to_string(r.slice) + ",\"mipLevels\":" + std::to_string(result.mipLevels) +
                      ",\"arraySize\":" + std::to_string(result.arraySize) + ",\"rowSize\":" + std::to_string(result.rowSize) +
                      ",\"numRows\":" + std::to_string(result.numRows);
            if (result.width != result.mipWidth || result.height != result.mipHeight)
                header += ",\"mipWidth\":" + std::to_string(result.mipWidth) + ",\"mipHeight\":" + std::to_string(result.mipHeight);
        }
        return {header + "}", std::move(result.bytes)};
    }
    if (r.op == "read_mem") {
        if (!r.addr || !r.size) return Error("invalid_request");
        Reply reply{"{\"ok\":true,\"size\":" + std::to_string(*r.size) + "}"};
        reply.payload.resize(*r.size);
        if (!memory::ReadMemory(*r.addr, reply.payload.data(), *r.size)) return Error("unreadable");
        return reply;
    }
    if (!r.reads) return Error("invalid_request");
    Reply reply{"{\"ok\":true,\"results\":["};
    std::string mask;
    size_t total = 0;
    for (const auto& span : *r.reads) total += span.second;
    reply.payload.resize(total);
    size_t used = 0;
    MEMORY_BASIC_INFORMATION region{};
    for (const auto& [at, size] : *r.reads) {
        const bool ok = memory::ReadMemory(at, reply.payload.data() + used, size, &region);
        if (!mask.empty()) { reply.header += ','; mask += ','; }
        reply.header += std::to_string(ok ? size : 0);
        mask += JsonBool(ok);
        if (ok) used += size;
    }
    reply.payload.resize(used);
    reply.header += "],\"okMask\":[" + mask + "]}";
    return reply;
#endif
}

bool PipeInstance::OneFrame() {
    uint32_t lengths[2];
    if (!Transfer(lengths, sizeof(lengths)) || !lengths[0] || lengths[0] > pipe::kMaxHeader ||
        lengths[1] > pipe::kMaxPayload) return false;
    std::string header(lengths[0], '\0');
    if (!Transfer(header.data(), header.size())) return false;
    Reply reply;
    if (lengths[1]) {
        // Version 1 has no request payloads. Drain the frame to preserve stream alignment.
        unsigned char discard[8192];
        for (size_t left = lengths[1]; left;) {
            const size_t n = std::min(left, sizeof(discard));
            if (!Transfer(discard, n)) return false;
            left -= n;
        }
        reply = Error("unexpected_payload");
    } else {
        try { reply = Dispatch(pipe::ParseRequest(header)); }
        catch (const std::invalid_argument&) { reply = Error("invalid_request"); }
    }
    if (reply.header.size() > pipe::kMaxPayload || reply.payload.size() > pipe::kMaxPayload)
        reply = Error("response_too_large");
    lengths[0] = static_cast<uint32_t>(reply.header.size());
    lengths[1] = static_cast<uint32_t>(reply.payload.size());
    return Transfer(lengths, sizeof(lengths), true) && Transfer(reply.header.data(), lengths[0], true) &&
           Transfer(reply.payload.data(), lengths[1], true);
}

DWORD WINAPI Serve(void* context) {
    auto& instance = *static_cast<PipeInstance*>(context);
    while (!Stopping()) {
        OVERLAPPED ov{};
        ov.hEvent = instance.ioEvent;
        ResetEvent(ov.hEvent);
        DWORD ignored = 0;
        if (instance.Complete(ConnectNamedPipe(instance.serverPipe, &ov), ov, ignored, true)) {
            try { while (!Stopping() && instance.OneFrame()) {} }
            catch (const std::exception&) { /* Drop this connection on allocation or command failure. */ }
        }
        DisconnectNamedPipe(instance.serverPipe);
    }
    return 0;
}

HANDLE PipeInstance::Start(const wchar_t* name, SECURITY_ATTRIBUTES& security, bool first) {
    DWORD access = PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED;
    if (first) access |= FILE_FLAG_FIRST_PIPE_INSTANCE;
    serverPipe = CreateNamedPipeW(name, access,
        PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
        kMaxClients, 65536, 65536, 0, &security);
    if (serverPipe == INVALID_HANDLE_VALUE) return nullptr;
    ioEvent = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    if (!ioEvent) return nullptr;
    return CreateThread(nullptr, 0, Serve, this, 0, nullptr);
}

PSECURITY_DESCRIPTOR PipeSecurityDescriptor() {
    std::wstring sddl = L"D:P";
    HANDLE token = nullptr;
    if (OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token)) {
        DWORD needed = 0;
        GetTokenInformation(token, TokenUser, nullptr, 0, &needed);
        if (needed) {
            std::vector<unsigned char> buffer(needed);
            if (GetTokenInformation(token, TokenUser, buffer.data(), needed, &needed)) {
                LPWSTR sid = nullptr;
                const auto* user = reinterpret_cast<const TOKEN_USER*>(buffer.data());
                if (ConvertSidToStringSidW(user->User.Sid, &sid)) {
                    sddl += L"(A;;GA;;;";
                    sddl += sid;
                    sddl += L")";
                    LocalFree(sid);
                }
            }
        }
        CloseHandle(token);
    }
    if (sddl == L"D:P") sddl += L"(A;;GA;;;OW)";
    sddl += L"(A;;GA;;;SY)";
    PSECURITY_DESCRIPTOR descriptor = nullptr;
    if (!ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl.c_str(), SDDL_REVISION_1, &descriptor, nullptr))
        return nullptr;
    return descriptor;
}

}  // namespace

bool StartPipeServer(const CoreHost& host, HANDLE stop, std::mutex& commands) {
    const auto name = L"\\\\.\\pipe\\ht-reload-" + std::to_wstring(GetCurrentProcessId());
    PSECURITY_DESCRIPTOR descriptor = PipeSecurityDescriptor();
    if (!descriptor) return false;
    SECURITY_ATTRIBUTES security{sizeof(SECURITY_ATTRIBUTES), descriptor, FALSE};
    pipeHost = host;
    stopEvent = stop;
    commandMutex = &commands;
    // A worker can answer ping before the full pool has started. Publish the
    // intended limit first and lower it if only part of the pool can run.
    threadCount = kMaxClients;
    for (DWORD i = 0; i < kMaxClients; ++i) {
        pipeThreads[i] = instances[i].Start(name.c_str(), security, i == 0);
        if (pipeThreads[i]) continue;
        const DWORD error = GetLastError();
        threadCount = i;
        instances[i].Close();
        Log("pipe: started %lu/%lu workers (error %lu)", i, kMaxClients, error);
        break;
    }
    LocalFree(descriptor);
    return threadCount != 0;
}

bool StopPipeServer() {
    // CoreStop may retry. Keep every handle valid until all pending I/O and commands have drained.
    const DWORD count = threadCount.load();
    for (DWORD i = 0; i < count; ++i) CancelIoEx(instances[i].serverPipe, nullptr);
    if (count && WaitForMultipleObjects(count, pipeThreads, TRUE, 100) != WAIT_OBJECT_0) return false;
    for (DWORD i = 0; i < count; ++i) {
        CloseHandle(pipeThreads[i]);
        pipeThreads[i] = nullptr;
        instances[i].Close();
    }
    threadCount = 0;
    stopEvent = nullptr;
    commandMutex = nullptr;
    return true;
}

}  // namespace ht
