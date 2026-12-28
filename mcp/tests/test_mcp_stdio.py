import ctypes
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from ht_mcp.mcp_stdio import serve
from ht_mcp.pipe_client import FRAME, INVALID_HANDLE, PREFIX, PipeClient, PipeError, kernel
from ht_mcp.tools import Tools
from test_pak_inspector import pak_bytes, utoc
from test_ue_reader import Image


MCP = Path(__file__).resolve().parents[1]


def request(ident, method, **params):
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params}


def call(ident, name, **args):
    return request(ident, "tools/call", name=name, arguments=args)


def lines(messages):
    return b"".join((json.dumps(m) + "\n").encode() for m in messages)


def replies(raw):
    return {r["id"]: r for r in map(json.loads, raw.splitlines())}


def output(reply):
    result = reply["result"]
    assert not result["isError"], result
    assert result["content"][0]["type"] == "text"
    return json.loads(result["content"][0]["text"])


INIT = request(1, "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "test", "version": "1"})
READY = {"jsonrpc": "2.0", "method": "notifications/initialized"}


class StdioTests(unittest.TestCase):
    def test_offline_discovery_without_mod_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            paks = Path(tmp) / "Content/Paks"
            folder = paks / "AuroraMods/MOD/ashley"
            folder.mkdir(parents=True)
            pak = folder / "ashley_100_P.pak"
            pak.with_suffix(".ucas").write_bytes(b"sample")
            pak.with_suffix(".utoc").write_bytes(utoc() + bytes(3 * 24))
            pak.write_bytes(pak_bytes("../../../", []))
            sink = BytesIO()
            tools = Tools(Path(tmp) / "Binaries/Win64", PipeClient(4294967295))
            serve(tools, BytesIO(lines([INIT, call(2, "ht_status"), call(3, "ht_mods"),
                                        call(4, "ht_inspect_mod_files")])), sink)
            result = replies(sink.getvalue())
            for key in (2, 3, 4):
                data = output(result[key])
                self.assertTrue(data["exists"])
                self.assertEqual(data["mod_dir"], str(paks / "MOD"))
                self.assertEqual(data["discovery_root"], str(paks))
                if key != 4:
                    self.assertFalse(data["online"])
                if key != 2:
                    self.assertEqual([m["relPath"] for m in data["mods"]], ["AuroraMods/MOD/ashley/ashley_100_P.pak"])
                    self.assertNotIn("mounted", data["mods"][0])
            self.assertFalse((paks / "MOD").exists())

    def test_offline_cli_and_protocol_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "Content/Paks/MOD"
            mod_dir.mkdir(parents=True)
            (mod_dir / "Item.ucas").write_bytes(b"payload")
            data = lines([INIT, READY, request(2, "ping"), request(3, "tools/list"),
                          call(4, "ht_status"), call(5, "ht_mods"), call(6, "ht_inspect_mod_files"),
                          call(7, "ht_find_objects"), call(8, "unknown"), call(9, "ht_inspect_object"),
                          request(10, "missing"), call(11, "ht_read_memory", address=1, size=True)])
            process = subprocess.run([sys.executable, "-B", str(MCP / "run_server.py"), "--pid", "4294967295",
                                      "--game-dir", tmp], input=data + b"{bad}\n", capture_output=True,
                                     cwd=tmp, timeout=10, check=True)
        self.assertEqual(process.stderr, b"")
        r = replies(process.stdout)
        self.assertEqual(r[1]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(r[2]["result"], {})
        self.assertEqual(len(r[3]["result"]["tools"]), 12)
        self.assertEqual({t["name"] for t in r[3]["result"]["tools"]},
                         {"ht_status", "ht_mods", "ht_pkgs",
                          "ht_inspect_mod_files", "ht_find_objects", "ht_inspect_object", "ht_inspect_class",
                          "ht_read_memory", "ht_export_mesh", "ht_export_texture", "ht_dump_usmap", "ht_custom_versions"})
        self.assertFalse(output(r[4])["online"])
        self.assertFalse(output(r[5])["mods"][0]["complete"])
        self.assertEqual(output(r[6])["conflicts"], [])
        for i in (7, 9, 11):
            self.assertTrue(r[i]["result"]["isError"])
        self.assertEqual([r[i]["error"]["code"] for i in (8, 10, None)], [-32602, -32601, -32700])
        self.assertEqual(len(process.stdout.splitlines()), 12)

    def test_fake_live_tools_and_pagination(self):
        img = Image()
        data = lines([INIT, READY, call(2, "ht_status"), call(3, "ht_mods"),
                      call(5, "ht_pkgs", filter="a", offset=1, limit=1),
                      call(8, "ht_find_objects", class_name="MaterialInstance"),
                      call(9, "ht_inspect_class", address=hex(img.mi), include_inherited=False),
                      call(10, "ht_inspect_object", path="/Game/Test.Mat", property_filter="Weight"),
                      call(11, "ht_read_memory", address=img.blocks[0] + 2, size=4, format="ascii"),
                      call(12, "ht_read_memory", address=img.pool + 16, size=9, format="u64"),
                      call(13, "ht_read_memory", address="0xffffffffffffffff"), call(14, "ht_find_objects", name_regex="[")])
        sink = BytesIO()
        serve(Tools(".", PipeClient(transport=img)), BytesIO(data), sink)
        r = replies(sink.getvalue())
        self.assertEqual(output(r[2])["globals"]["gObjects"], img.array)
        self.assertTrue(output(r[3])["online"])
        self.assertEqual((output(r[5])["paks"], output(r[5])["next_offset"]), (["b"], 2))
        self.assertEqual(output(r[8])["count"], 2)
        self.assertTrue(all(p["owner"] == "MaterialInstance" for p in output(r[9])["properties"]))
        self.assertEqual(output(r[10])["properties"], {"Weight": 1.25})
        self.assertEqual(output(r[11])["data"], "None")
        self.assertEqual(int(output(r[12])["data"][0], 16), img.blocks[0])
        self.assertEqual(len(output(r[12])["trailing_hex"]), 2)
        self.assertTrue(r[13]["result"]["isError"] and r[14]["result"]["isError"])

    def test_no_reload_commands_are_exposed(self):
        img = Image()
        calls = ["ht_mount", "ht_unmount", "ht_rescan", "ht_reload_pak",
                 "ht_set_pak_enabled", "ht_set_character_mods_enabled"]
        sink = BytesIO()
        serve(Tools(".", PipeClient(transport=img)), BytesIO(lines([INIT] + [
            call(i, name) for i, name in enumerate(calls, 2)])), sink)
        self.assertEqual([replies(sink.getvalue())[i]["error"]["code"] for i in range(2, 8)], [-32602] * 6)
        self.assertFalse(img.calls)

    @unittest.skipUnless(os.name == "nt", "requires Windows named pipes")
    def test_stalled_pipe_deadline_and_next_offline_call(self):
        from ctypes import wintypes as w
        from unittest.mock import patch

        dll = kernel()
        create = dll.CreateNamedPipeW
        create.restype = w.HANDLE
        create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, ctypes.c_void_p]
        for stall in ("header", "body", "payload", "write"):
            with self.subTest(stall=stall), tempfile.TemporaryDirectory() as tmp:
                server = create(PREFIX + f"ht-reload-{os.getpid()}", 3, 0, 1, 1024, 1024, 0, None)
                self.assertNotEqual(server, INVALID_HANDLE)
                client = PipeClient(os.getpid(), timeout=0.20)
                try:
                    client.transport.connect()
                    # Preload an incomplete byte stream. Keep the server open without
                    # completing it (or reading a request larger than the pipe quota).
                    header = b'{"ok":true}'
                    partial = {"header": FRAME.pack(len(header), 0)[:4],
                               "body": FRAME.pack(len(header), 0) + header[:5],
                               "payload": FRAME.pack(len(header), 8) + header + b"half"}
                    if stall in partial:
                        data = partial[stall]
                        written = w.DWORD()
                        self.assertTrue(dll.WriteFile(server, data, len(data), ctypes.byref(written), None))
                        self.assertEqual(written.value, len(data))
                    action = call(2, "ht_pkgs", filter="a" * 65536 if stall == "write" else "")
                    sink = BytesIO()
                    start = time.monotonic()
                    with patch.object(client.transport, "exchange", wraps=client.transport.exchange) as exchange:
                        serve(Tools(tmp, client), BytesIO(lines([INIT, action, call(3, "ht_inspect_mod_files")])), sink)
                        self.assertEqual(exchange.call_count, 1)
                    elapsed = time.monotonic() - start
                    self.assertLess(elapsed, 2)
                    self.assertGreaterEqual(elapsed, 0.15)
                    result = replies(sink.getvalue())
                    self.assertTrue(result[2]["result"]["isError"])
                    self.assertEqual(result[2]["result"]["content"][0]["text"], "pipe request timed out")
                    self.assertIsNone(client.transport.handle)
                    self.assertEqual(output(result[3])["mods"], [])
                finally:
                    client.close()
                    dll.CloseHandle(server)

    def test_content_length_bridge(self):
        body = json.dumps(INIT).encode()
        sink = BytesIO()
        serve(Tools("."), BytesIO(f"Content-Length: {len(body)}\r\n\r\n".encode() + body), sink)
        head, data = sink.getvalue().split(b"\r\n\r\n")
        self.assertEqual(int(head.split(b":")[1]), len(data))
        self.assertEqual(json.loads(data)["id"], 1)

    def test_diagnostic_calls(self):
        from test_diagnostics import DiagnosticsImage
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dump.usmap"
            data = lines([INIT, READY, call(2, "ht_dump_usmap", out_path=str(path)),
                          call(3, "ht_custom_versions"), call(4, "ht_dump_usmap", usmap_version=1),
                          call(5, "ht_custom_versions", refresh=1)])
            sink = BytesIO()
            serve(Tools(tmp, PipeClient(transport=DiagnosticsImage())), BytesIO(data), sink)
            results = replies(sink.getvalue())
            self.assertEqual(output(results[2])["size_bytes"], path.stat().st_size)
            self.assertEqual(output(results[3])["matched_vanilla_count"], 1)
            self.assertTrue(results[4]["result"]["isError"] and results[5]["result"]["isError"])

    def test_reconnect_and_session_change(self):
        class Broken(Image):
            broken = None

            def exchange(self, req):
                if self.broken == req["op"]:
                    self.broken = None
                    self.generation += 1
                    raise BrokenPipeError()
                return super().exchange(req)

        img = Broken()
        pipe = PipeClient(transport=img)
        pipe.ping()
        img.broken = "read_mem"
        with self.assertRaisesRegex(PipeError, "session changed"):
            pipe.read_mem(img.pool, 8)
        self.assertEqual(pipe.read_mem(img.pool, 8), bytes(8))
        img.broken = "command"
        with self.assertRaisesRegex(PipeError, "outcome unknown"):
            pipe.command("mods")
        self.assertFalse(any(r["op"] == "command" for r in img.calls))
        img.broken = "ping"
        self.assertEqual(pipe.ping()["generation"], 3)

    def test_batch_validates_partial_responses(self):
        img = Image()
        pipe = PipeClient(transport=img)
        self.assertEqual(pipe.read_batch([(img.pool, 8), (0, 3), (img.blocks[0] + 2, 4)]), [bytes(8), None, b"None"])
        img.exchange = lambda req: (dict(ok=True, okMask=[True], results=[1]), b"")
        with self.assertRaisesRegex(PipeError, "payload length"):
            pipe.read_batch([(0, 1)])
