"""JSON-RPC 2.0 over UTF-8 stdio. stdout is reserved for protocol messages."""

import json
import re

from .pipe_client import PipeError
from .tools import SCHEMAS, TOOLS


VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
MAX_MESSAGE = 4 << 20


def error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class Server:
    def __init__(self, tools):
        self.tools = tools
        self.initialized = False

    def dispatch(self, request):
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            return error(None, -32600, "Invalid Request")
        if "id" not in request:
            # Includes notifications/initialized and notifications/cancelled.
            return None
        ident, method = request["id"], request["method"]
        if type(ident) not in (int, str):
            return error(None, -32600, "Invalid request ID")
        params = request.get("params", {})
        if not isinstance(params, dict):
            return error(ident, -32602, "Expected named parameters")
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in VERSIONS else VERSIONS[-1]
            result = {"protocolVersion": version, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "ht-reload", "version": "1.0"}}
            self.initialized = True
        elif method == "ping":
            result = {}
        elif method not in {"tools/list", "tools/call"}:
            return error(ident, -32601, "Method not found")
        elif not self.initialized:
            return error(ident, -32002, "Server not initialized")
        elif method == "tools/list":
            result = {"tools": TOOLS}
        else:
            name = params.get("name")
            if not isinstance(name, str) or name not in SCHEMAS:
                return error(ident, -32602, "Unknown tool")
            try:
                value = self.tools.call(name, params.get("arguments", {}))
                failed = False
                text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            except (ValueError, OSError, PipeError, re.error) as exc:
                text, failed = str(exc), True
            result = {"content": [{"type": "text", "text": text}], "isError": failed}
        return {"jsonrpc": "2.0", "id": ident, "result": result}


def _constant(value):
    raise ValueError(f"invalid JSON number {value}")


def serve(tools, source, sink):
    server = Server(tools)
    while line := source.readline(MAX_MESSAGE + 1):
        framed = line.lower().startswith(b"content-length:")
        if framed:
            # Some desktop bridges use LSP-style framing. Reply on the same framing.
            try:
                size = int(line.split(b":", 1)[1].strip())
                if not 0 < size <= MAX_MESSAGE:
                    return
            except ValueError:
                return
            for _ in range(16):
                header = source.readline(8192)
                if header in {b"\r\n", b"\n"}:
                    break
                if not header or not header.endswith(b"\n"):
                    return
            else:
                return
            line = source.read(size)
            if len(line) != size:
                return
        elif not line.strip():
            continue
        try:
            if len(line) > MAX_MESSAGE:
                while not line.endswith(b"\n") and line:
                    line = source.readline(MAX_MESSAGE)
                raise ValueError("oversized message")
            message = json.loads(line.decode("utf-8"), parse_constant=_constant)
        except (ValueError, RecursionError):
            reply = error(None, -32700, "Parse error")
        else:
            try:
                reply = server.dispatch(message)
            except Exception:
                ident = message.get("id") if isinstance(message, dict) else None
                reply = error(ident, -32603, "Internal error")
        if reply is not None:
            # ASCII escaping also represents unpaired surrogates from malformed client strings.
            data = json.dumps(reply, separators=(",", ":"), allow_nan=False).encode("ascii")
            if framed:
                sink.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data)
            else:
                sink.write(data + b"\n")
            sink.flush()
