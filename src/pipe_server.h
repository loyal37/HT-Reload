#pragma once

#include <mutex>
#include <windows.h>
#include "host.h"

namespace ht {

bool StartPipeServer(const CoreHost& host, HANDLE stopEvent, std::mutex& commandMutex);
// Caller signals stopEvent first. False keeps the DLL mapped while an active command drains.
bool StopPipeServer();

}  // namespace ht
