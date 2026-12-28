"""Exercise the actual core through its local pipe, using test/host.cpp only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
import json
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp"))
from ht_mcp.export_usmap import parse_usmap
from ht_mcp.pipe_client import PipeClient, PipeError, discover
from ht_mcp.tools import Tools


def check(pid, generation):
    assert pid in discover()
    client = PipeClient(pid)
    tools = Tools(ROOT / "build/test/HT", client)
    status = tools.call("ht_status", {})
    assert status["online"] and status["generation"] == generation, status
    assert status["status"]["watcherReady"]
    layout = status["globals"]
    assert layout["ok"] and layout["numElements"] >= 1500 and layout["itemSize"] == 24, layout
    assert not layout["itemPacked"]
    assert layout["innerOffset"] == layout["structOffset"] == 0x88, layout
    sample = tools.call("ht_inspect_object", {"path": "/Script/CoreUObject.Sample"})
    assert sample["properties"]["Materials"]["items"] == [{"Slot": 7}, {"Slot": 19}], sample
    assert client.transport.handle is None
    entries = tools.call("ht_mods", {})["mods"]
    assert any(p["relPath"].endswith("base_P.pak") and p["source"] == "startup_assumption" for p in entries)
    if generation == 0:
        # Watcher publishes at the end of a poll, after its game thread work.
        hot = tools.call("ht_pkgs", {"filter": "HOT_1_P"})["paks"]
        assert len(hot) == 1 and hot[0]["source"] == "mount_returned_success", hot
    found = tools.call("ht_find_objects", {"class_name": "Texture2D", "package_filter": "/Characters/Test/"})
    obj, = found["objects"]
    assert obj["full_path"] == "/Game/Characters/Test/T_Body.T_Body", obj
    by_path = tools.call("ht_inspect_object", {"path": obj["full_path"]})
    assert by_path["address"] == obj["address"]
    assert tools.call("ht_inspect_class", {"name": "Texture2D"})["address"] == obj["class_address"]
    assert tools.call("ht_read_memory", {"address": obj["address"], "size": 8, "format": "u64"})["data"]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "standin.usmap"
        result = tools.call("ht_dump_usmap", {"out_path": str(path)})
        parsed = parse_usmap(path.read_bytes())
        assert not result["warnings"] and result["struct_count"] > 0, result
        assert {"Texture2D", "SkeletalMesh", "Materials", "SkeletalMaterial", "Slot"} <= set(parsed["names"])
    with closing(client):
        for line in ("unmount", "rescan", "mount x.pak -1", "reload x.pak", "disable-pak x.pak", "gc"):
            assert client.command(line) == {"ok": False, "error": "unknown_query"}
        assert client.read_batch([(1, 8), (layout["gObjects"], 8)])[0] is None
        assert client.ue_custom_versions()["error"] == "not_found"

    def session(index):
        requests = [{"id": 1, "method": "initialize", "params": {}},
                    {"id": 2, "method": "tools/call", "params": {"name": "ht_find_objects",
                     "arguments": {"name_regex": "^T_Body$", "limit": index + 1}}}]
        data = "".join(json.dumps(dict(req, jsonrpc="2.0")) + "\n" for req in requests)
        proc = subprocess.run([sys.executable, "-B", str(ROOT / "mcp/run_server.py"), "--pid", str(pid)],
                              input=data.encode(), capture_output=True, timeout=20, check=True)
        reply = json.loads(proc.stdout.splitlines()[-1])["result"]
        assert not reply["isError"] and json.loads(reply["content"][0]["text"])["objects"] == [obj], reply

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(session, range(4)))
    with ExitStack() as stack:
        peers = [stack.enter_context(closing(PipeClient(pid, timeout=3))) for _ in range(status["maxClients"])]
        for peer in peers:
            assert peer.ping()["generation"] == generation
        with closing(PipeClient(pid, timeout=0.20)) as surplus:
            try:
                surplus.ping()
            except PipeError as error:
                assert "timed out" in str(error), error
            else:
                raise AssertionError("unexpected pipe capacity")
            peers.pop().close()
            assert surplus.ping()["generation"] == generation
    print(f"HT MCP generation {generation} passed, found {obj['full_path']}")


if __name__ == "__main__":
    check(int(sys.argv[1]), int(sys.argv[2]))
