#pragma once

#include <filesystem>
#include <map>
#include <string>

struct CoreHost;

namespace ht {

// The watcher publishes a snapshot. Queries never hold a lock across a game-thread job.
void PublishPaks(const std::map<std::wstring, int>& mounted);
class Diagnostics {
public:
    Diagnostics(const CoreHost& host, void* stop, const std::filesystem::path& paksDir, const char* version);
    ~Diagnostics();
    Diagnostics(const Diagnostics&) = delete;
    Diagnostics& operator=(const Diagnostics&) = delete;
};

std::string JsonQuote(const std::string& text);
inline const char* JsonBool(bool value) { return value ? "true" : "false"; }

// The pipe is independent of the command file. Only diagnostic queries are supported.
std::string Query(const std::string& line);

}  // namespace ht
