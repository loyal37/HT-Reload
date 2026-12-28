"""Protocol 1 byte stream. The transport can be replaced by an in-memory peer."""

import ctypes
from ctypes import wintypes as w
from functools import cache
import json
import math
import os
import re
import struct
import time


MAX_READ = 4 << 20
MAX_PAYLOAD = 64 << 20
MAX_SPANS = 512
PREFIX = "\\\\.\\pipe\\"
FRAME = struct.Struct("<II")
INVALID_HANDLE = ctypes.c_void_p(-1).value
FILE_FLAG_OVERLAPPED = 0x40000000
ERROR_SEM_TIMEOUT = 121
ERROR_PIPE_BUSY = 231
ERROR_IO_PENDING = 997
WAIT_TIMEOUT = 258


class Overlapped(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("Offset", w.DWORD), ("OffsetHigh", w.DWORD), ("hEvent", w.HANDLE)]


class PipeError(RuntimeError):
    pass


class OfflineError(PipeError):
    pass


class UnreadableError(PipeError):
    pass


def address(value):
    if isinstance(value, str) and re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]{1,16}", value):
        value = int(value, 16)
    if type(value) is not int or not 0 <= value < 1 << 64:
        raise ValueError("address must be a uint64 or hexadecimal string")
    return value


@cache
def kernel():
    if os.name != "nt":
        raise OfflineError("Windows named pipes are unavailable")
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    ptr = ctypes.c_void_p
    count = ctypes.POINTER(w.DWORD)
    find_data = ctypes.POINTER(w.WIN32_FIND_DATAW)
    functions = {
        "CreateFileW": (w.HANDLE, [w.LPCWSTR, w.DWORD, w.DWORD, ptr, w.DWORD, w.DWORD, w.HANDLE]),
        "WaitNamedPipeW": (w.BOOL, [w.LPCWSTR, w.DWORD]),
        "GetNamedPipeServerProcessId": (w.BOOL, [w.HANDLE, count]),
        "ReadFile": (w.BOOL, [w.HANDLE, ptr, w.DWORD, count, ptr]),
        "WriteFile": (w.BOOL, [w.HANDLE, ptr, w.DWORD, count, ptr]),
        "CreateEventW": (w.HANDLE, [ptr, w.BOOL, w.BOOL, w.LPCWSTR]),
        "WaitForSingleObject": (w.DWORD, [w.HANDLE, w.DWORD]),
        "CancelIoEx": (w.BOOL, [w.HANDLE, ptr]),
        "GetOverlappedResult": (w.BOOL, [w.HANDLE, ptr, count, w.BOOL]),
        "CloseHandle": (w.BOOL, [w.HANDLE]),
        "FindFirstFileW": (w.HANDLE, [w.LPCWSTR, find_data]),
        "FindNextFileW": (w.BOOL, [w.HANDLE, find_data]),
        "FindClose": (w.BOOL, [w.HANDLE]),
    }
    for name, (restype, args) in functions.items():
        fn = getattr(dll, name)
        fn.restype, fn.argtypes = restype, args
    return dll


def discover():
    dll = kernel()
    data = w.WIN32_FIND_DATAW()
    handle = dll.FindFirstFileW(PREFIX + "*", ctypes.byref(data))
    if handle == INVALID_HANDLE:
        error = ctypes.get_last_error()
        if error in (2, 3):
            return []
        raise ctypes.WinError(error)
    pids = set()
    try:
        while True:
            match = re.fullmatch(r"ht-reload-([1-9][0-9]{0,9})", data.cFileName, re.I)
            if match:
                pids.add(int(match[1]))
            if not dll.FindNextFileW(handle, ctypes.byref(data)):
                error = ctypes.get_last_error()
                if error != 18:  # ERROR_NO_MORE_FILES
                    raise ctypes.WinError(error)
                break
    finally:
        dll.FindClose(handle)
    return sorted(pids)


class WinPipe:
    def __init__(self, pid=None, *, timeout=15, long_timeout=30):
        if any(not math.isfinite(t) or t <= 0 for t in (timeout, long_timeout)):
            raise ValueError("pipe timeouts must be positive finite seconds")
        self.timeout, self.long_timeout = timeout, long_timeout
        self.pid = pid
        self.handle = None

    @staticmethod
    def _remaining(deadline):
        ms = math.ceil((deadline - time.monotonic()) * 1000)
        if ms <= 0:
            raise PipeError("pipe request timed out")
        return min(ms, 0xfffffffe)

    def connect(self, deadline=None):
        if deadline is None:
            deadline = time.monotonic() + self.timeout
        dll = kernel()
        pid = self.pid
        if pid is None:
            candidates = discover()
            if not candidates:
                raise OfflineError("no HT Reload pipe")
            if len(candidates) != 1:
                raise PipeError(f"multiple core PIDs {candidates}, select one with --pid")
            pid = candidates[0]
        path = PREFIX + f"ht-reload-{pid}"
        while True:
            self._remaining(deadline)
            # SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION
            handle = dll.CreateFileW(path, 0xC0000000, 0, None, 3, 0x110000 | FILE_FLAG_OVERLAPPED, None)
            if handle != INVALID_HANDLE:
                actual = w.DWORD()
                if not dll.GetNamedPipeServerProcessId(handle, ctypes.byref(actual)) or actual.value != pid:
                    dll.CloseHandle(handle)
                    raise PipeError("pipe server PID mismatch")
                self.handle = handle
                return
            error = ctypes.get_last_error()
            if error == ERROR_PIPE_BUSY:
                # Availability isn't a reservation. Another session may win the
                # next CreateFileW, so keep the original request deadline.
                if dll.WaitNamedPipeW(path, self._remaining(deadline)):
                    continue
                error = ctypes.get_last_error()
                if error == ERROR_SEM_TIMEOUT:
                    raise PipeError(f"pipe request timed out (core PID {pid}: all connections busy)")
            if error in (2, 3):
                raise OfflineError(f"core PID {pid} is offline")
            raise ctypes.WinError(error)

    def close(self):
        if self.handle is not None:
            kernel().CloseHandle(self.handle)
            self.handle = None

    def _transfer(self, operation, buf, size, event, deadline):
        dll = kernel()
        done = 0
        while done < size:
            self._remaining(deadline)
            overlap = Overlapped(hEvent=event)
            ov = ctypes.byref(overlap)
            count = w.DWORD()
            if not operation(self.handle, ctypes.byref(buf, done), size - done, None, ov):
                error = ctypes.get_last_error()
                if error != ERROR_IO_PENDING:
                    raise ctypes.WinError(error)
                try:
                    wait = dll.WaitForSingleObject(event, self._remaining(deadline))
                    if wait == WAIT_TIMEOUT:
                        raise PipeError("pipe request timed out")
                    if wait != 0:
                        raise ctypes.WinError(ctypes.get_last_error())
                except BaseException:
                    # Cancellation is asynchronous. Keep the buffer, event and
                    # OVERLAPPED alive until the kernel has finished with them.
                    dll.CancelIoEx(self.handle, ov)
                    dll.GetOverlappedResult(self.handle, ov, ctypes.byref(count), True)
                    raise
            if not dll.GetOverlappedResult(self.handle, ov, ctypes.byref(count), False):
                raise ctypes.WinError(ctypes.get_last_error())
            if not count.value:
                raise BrokenPipeError("pipe closed during transfer")
            done += count.value

    def _read(self, size, event, deadline):
        if not size:
            return b""
        buf = ctypes.create_string_buffer(size)
        self._transfer(kernel().ReadFile, buf, size, event, deadline)
        return buf.raw

    def exchange(self, request):
        slow = request["op"] in ("read_d3d12_buffer", "read_d3d12_texture", "ue_custom_versions")
        deadline = time.monotonic() + (self.long_timeout if slow else self.timeout)
        header = json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode()
        if len(header) > 1 << 20:
            raise ValueError("request header exceeds 1 MiB")
        if self.handle is None:
            self.connect(deadline)
        dll = kernel()
        event = dll.CreateEventW(None, True, False, None)
        if not event:
            raise ctypes.WinError(ctypes.get_last_error())

        try:
            frame = FRAME.pack(len(header), 0) + header
            self._transfer(dll.WriteFile, ctypes.create_string_buffer(frame), len(frame), event, deadline)
            head_size, data_size = FRAME.unpack(self._read(FRAME.size, event, deadline))
            if not 0 < head_size <= MAX_PAYLOAD or data_size > MAX_PAYLOAD:
                raise PipeError("invalid response lengths")
            raw, payload = self._read(head_size, event, deadline), self._read(data_size, event, deadline)
            try:
                return json.loads(raw.decode("utf-8")), payload
            except (ValueError, RecursionError) as exc:
                raise PipeError("invalid response JSON") from exc
        except BaseException:
            self.close()
            raise
        finally:
            dll.CloseHandle(event)


class PipeClient:
    def __init__(self, pid=None, transport=None, *, timeout=15, long_timeout=30):
        self.transport = WinPipe(pid, timeout=timeout, long_timeout=long_timeout) if transport is None else transport
        self.identity = None

    def close(self):
        self.transport.close()
        self.identity = None

    def _exchange(self, request):
        try:
            reply, payload = self.transport.exchange(request)
        except PipeError:
            self.close()
            raise
        except OSError as exc:
            previous = self.identity
            self.close()
            if not isinstance(exc, (BrokenPipeError, ConnectionResetError)) and getattr(
                    exc, "winerror", None) not in (6, 109, 230, 232, 233):
                raise PipeError(str(exc)) from exc
            if request["op"] == "command":
                raise PipeError("connection lost, command outcome unknown") from exc
            if request["op"] != "ping":
                self.ping()
                if previous != self.identity:
                    raise PipeError("core session changed during request") from exc
            try:
                reply, payload = self.transport.exchange(request)
            except PipeError:
                self.close()
                raise
            except OSError as retry:
                self.close()
                raise OfflineError(str(retry)) from retry
        if not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
            raise PipeError("invalid response header")
        return reply, payload

    @staticmethod
    def _check(reply):
        if not reply["ok"]:
            error = reply.get("error", "pipe request failed")
            if error == "unreadable":
                raise UnreadableError(error)
            raise PipeError(error)
        return reply

    def ping(self):
        header, _ = self._exchange({"op": "ping"})
        self._check(header)
        if (header.get("protocol") != 1 or type(header.get("pid")) is not int
                or type(header.get("generation")) is not int):
            raise PipeError("incompatible core handshake")
        self.identity = header["pid"], header["generation"]
        return header

    def command(self, line):
        head, _ = self._exchange({"op": "command", "line": line})
        return self._check(head)["result"]

    def ue_globals(self, refresh=False):
        return self._exchange({"op": "ue_globals", "refresh": refresh})[0]

    def ue_custom_versions(self, refresh=False):
        return self._exchange({"op": "ue_custom_versions", "refresh": refresh})[0]

    def read_mem(self, addr, size):
        if type(size) is not int or not 1 <= size <= MAX_READ:
            raise ValueError("read size must be 1..4194304")
        head, data = self._exchange({"op": "read_mem", "addr": hex(address(addr)), "size": size})
        if self._check(head).get("size") != size or len(data) != size:
            raise PipeError("incomplete memory response")
        return data

    def read_batch(self, spans):
        reads = [[hex(address(a)), n] for a, n in spans]
        if (len(reads) > MAX_SPANS or any(type(n) is not int or not 1 <= n <= MAX_READ for _, n in reads)
                or sum(n for _, n in reads) > MAX_READ):
            raise ValueError("batch exceeds span or byte limits")
        head, data = self._exchange({"op": "read_batch", "reads": reads})
        sizes, mask = self._check(head).get("results"), head.get("okMask")
        if not isinstance(sizes, list) or not isinstance(mask, list) or len(sizes) != len(reads) or len(mask) != len(reads):
            raise PipeError("invalid batch result count")
        result, pos = [], 0
        for (_, requested), n, ok in zip(reads, sizes, mask):
            if type(ok) is not bool or type(n) is not int or n != (requested if ok else 0):
                raise PipeError("invalid batch span")
            result.append(data[pos:pos + n] if ok else None)
            pos += n
        if pos != len(data):
            raise PipeError("invalid batch payload length")
        return result

    def read_d3d12_buffer(self, resource, offset, size):
        if type(size) is not int or not 1 <= size <= MAX_PAYLOAD:
            raise ValueError("GPU buffer read size must be between 1 byte and 64 MiB")
        if type(offset) is not int or offset < 0 or offset + size >= 1 << 64:
            raise ValueError("invalid GPU buffer offset")
        head, data = self._exchange(dict(op="read_d3d12_buffer", resource=hex(address(resource)), offset=offset, size=size))
        self._check(head)
        width = head.get("resourceWidth")
        if (type(width) is not int or not offset + size <= width < 1 << 64
                or type(head.get("size")) is not int or head["size"] != size or len(data) != size):
            raise PipeError("invalid GPU buffer response")
        return data

    def read_d3d12_texture(self, resource, mip=0, slice=0):
        if any(type(n) is not int or not 0 <= n < 1 << 32 for n in (mip, slice)):
            raise ValueError("invalid GPU texture subresource")
        head, data = self._exchange(dict(op="read_d3d12_texture", resource=hex(address(resource)), mip=mip, slice=slice))
        self._check(head)
        fields = ("width", "height", "format", "rowSize", "numRows", "size", "mipLevels", "arraySize")
        if (any(type(head.get(k)) is not int or head[k] <= 0 for k in fields)
                or type(head.get("mip")) is not int or head["mip"] != mip or mip >= head["mipLevels"]
                or type(head.get("slice")) is not int or head["slice"] != slice or slice >= head["arraySize"]
                or head["rowSize"] * head["numRows"] != head["size"]
                or len(data) != head["size"] or len(data) > MAX_PAYLOAD):
            raise PipeError("invalid GPU texture response")
        return head, data
