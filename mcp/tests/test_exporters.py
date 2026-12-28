import io
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from ht_mcp.export_mesh import read_mesh
from ht_mcp.export_texture import decode_texture, export_texture
from ht_mcp.mesh_formats import Material, Mesh, Section, write_psk
from ht_mcp.pipe_client import FRAME, MAX_PAYLOAD, PipeClient, PipeError, WinPipe
from ht_mcp.tools import Tools
from ht_mcp.ue_reader import ITEM_SIZE, LayoutError
from test_ue_reader import Image as UEImage


POSITIONS = [(0., 2., 0.), (4., 2., 0.), (0., 6., 2.), (4., 6., 2.)]
UV0 = [(0., 0.), (1., 0.), (0., 1.), (1., 1.)]
UV1 = [(0.25, 0.5), (0.5, 0.25), (0.75, 0.5), (1., 0.25)]
RGBA = [(1, 2, 3, 4), (17, 32, 48, 119), (50, 0, 250, 255), (10, 31, 20, 90)]
NORMALS = [(0., 0., 1.), (0., 0., 1.), (0., -1., 0.), (0., -1., 0.)]


class ExportPeer(UEImage):
    """Byte-addressed reflection, two LODs and five suballocations in one GPU buffer."""

    def __init__(self, high=False, color=True):
        super().__init__()
        self.gpu = bytearray(b"pool prefix")
        self.buffer_wrapper, self.buffer_id = self.alloc(0xA0), self.alloc(8)
        self.put(self.buffer_wrapper + 0x20, "<Q", self.buffer_id)
        tex_class = self.type("Texture2D", self.base_cls, size=0x180)
        self.tex_class = tex_class
        self.tex = self.object("Grid", tex_class, self.pkg)
        self.alloc(0x60)  # Extend this fixture's UObject to its native Texture2D size.
        private, rhi, self.wrapper, self.tex_id = self.alloc(0x20), self.alloc(0xE0), self.alloc(0xA0), self.alloc(8)
        self.put(self.tex + 0x128, "<Q", private)
        self.put(private + 0x10, "<Q", rhi)
        self.put(rhi + 0xD0, "<Q", self.wrapper)
        self.put(self.wrapper + 0x20, "<Q", self.tex_id)
        self.put(self.wrapper + 0x58, "<I", 3)
        param = struct.unpack_from("<Q", self.data, self.mat + 0x68 - self.base)[0]
        self.put(param + 16, "<Q", self.tex)

        cls = self.type("StaticMesh", self.base_cls)
        slot_type = self.type("StaticMaterial", meta=self.script, size=16)
        self.fields(slot_type, [self.field("MaterialInterface", "ObjectProperty", 0, 8, self.base_mat),
                               self.field("MaterialSlotName", "NameProperty", 8, 8)])
        self.fields(cls, [self.field("StaticMaterials", "ArrayProperty", 0x80, 16,
                                     self.field("Item", "StructProperty", 0, 16, slot_type))])
        self.mesh = self.object("Panel", cls, self.pkg)
        slots = self.alloc(32)
        self.put(slots, "<QIIQII", self.mat, self.name("Paint"), 0, self.mat, self.name("Trim"), 0)
        self.put(self.mesh + 0x80, "<Qii", slots, 2, 2)
        render, lods, self.lod0, self.lod1 = self.alloc(16), self.alloc(16), self.alloc(0x200), self.alloc(0x200)
        self.put(self.mesh + 0xF0, "<Q", render)
        self.put(render, "<Qii", lods, 2, 2)
        self.put(lods, "<QQ", self.lod0, self.lod1)
        sections = self.alloc(64)
        self.put(sections, "<i4I12xi4I12x", 1, 6, 1, 1, 3, 0, 0, 1, 0, 2)
        self.put(self.lod0 + 0x08, "<Q", 1)
        self.put(self.lod0 + 0x30, "<Qii", sections, 2, 2)
        self.put(self.lod1 + 0x10, "<i4I12xQii", 0, 0, 1, 0, 2, 0, 1, 1)

        def buffer(at, data, stride):
            vb = self.alloc(0xB0)
            self.gpu.extend(b"\xE5" * (16 - len(self.gpu) % 16))
            self.put(vb + 0x20, "<II", len(data), stride)
            self.put(vb + 0x90, "<Q", self.buffer_wrapper)
            self.put(vb + 0xA8, "<I", len(self.gpu))
            self.gpu.extend(data)
            self.put(self.lod0 + at, "<Q", vb)
            self.put(self.lod1 + at, "<Q", vb)

        scale = 32767 if high else 127
        tangents = b"".join(struct.pack("<8h" if high else "<8b", scale, 0, 0, 0,
                                        *[int(x * scale) for x in normal], -scale - 1 if i % 2 else scale)
                            for i, normal in enumerate(NORMALS))
        buffer(0xB0, tangents, 0)
        buffer(0xC8, b"".join(struct.pack("<4f" if high else "<4e", *a, *b) for a, b in zip(UV0, UV1)), 0)
        buffer(0x128, b"".join(struct.pack("<3f4x" if high else "<3f", *p) for p in POSITIONS), 0)
        if color:
            buffer(0x168, b"".join(bytes((b, g, r, a)) for r, g, b, a in RGBA), 4)
        buffer(0x1A8, struct.pack("<9I" if high else "<9H", 0, 2, 1, 65535, 65535, 65535, 1, 2, 3), 4 if high else 2)
        for at in (self.lod0, self.lod1):
            self.put(at + 0x100, "<4I", 16 if high else 8, 8 if high else 4, 2, 4)
            self.put(at + 0x148, "<II", 16 if high else 12, 4)
            self.put(at + 0x1D0, "<i", 9)
        self.put(self.pool + 8, "<II", 0, self.cursor)

    def exchange(self, req):
        if req["op"] == "read_d3d12_buffer":
            self.calls.append(req)
            assert int(req["resource"], 16) == self.buffer_id
            start, n = req["offset"], req["size"]
            return dict(ok=True, size=n, resourceWidth=len(self.gpu)), bytes(self.gpu[start:start + n])
        if req["op"] == "read_d3d12_texture":
            self.calls.append(req)
            assert int(req["resource"], 16) == self.tex_id
            mip, layer = req["mip"], req["slice"]
            side = 2 >> mip
            raw = bytes([7, 123, 217, 50 + layer]) * (side * side)
            return dict(ok=True, size=len(raw), width=side, height=side, format=90, mip=mip, slice=layer,
                        mipLevels=2, arraySize=2, rowSize=side * 4, numRows=side), raw
        return super().exchange(req)


class TextureTests(unittest.TestCase):
    def check_png(self, fmt, raw, size, expected):
        with decode_texture(*size, fmt, raw) as img, io.BytesIO() as stream:
            img.save(stream, "PNG")
            stream.seek(0)
            with Image.open(stream) as png:
                self.assertEqual((png.format, png.size), ("PNG", size))
                self.assertEqual(list(png.get_flattened_data()), [expected] * (size[0] * size[1]))

    def test_raw_formats(self):
        for fmt in (27, 28, 29, 87, 90, 91, 88, 92, 93):
            pixel = (1, 2, 3, 4) if fmt < 87 else (3, 2, 1, 4)
            with self.subTest(fmt=fmt):
                self.check_png(fmt, bytes(pixel), (1, 1), (1, 2, 3) if fmt in (88, 92, 93) else (1, 2, 3, 4))
        self.check_png(61, b"\x8D", (1, 1), 141)
        self.check_png(56, b"\x34\x12", (1, 1), 0x1234)
        self.check_png(49, b"\x21\xF1", (1, 1), (33, 241, 0))
        for fmt, code in ((2, "f"), (10, "e")):
            self.check_png(fmt, struct.pack("<4" + code, float("inf"), float("nan"), 0.25, 0.5),
                           (1, 1), (255, 0, 136, 128))

    def test_block_formats(self):
        red = struct.pack("<HHI", 0xF800, 0, 0)
        alpha = lambda n: bytes([n, n]) + bytes(6)
        # Valid BC7 mode 6, two identical endpoints and zero interpolation indices.
        mode6 = (1 << 6) | (3 << 63)
        for i, component in enumerate((127, 127, 0, 0, 0, 0, 127, 127)):
            mode6 |= component << (7 + i * 7)
        for fmt, raw, pixel in [(71, red, (255, 0, 0, 255)), (73, b"\xff" * 8 + red, (255, 0, 0, 255)),
                                (77, alpha(65) + red, (255, 0, 0, 65)), (79, alpha(33), 33),
                                (83, alpha(42) + alpha(151), (42, 151, 0)),
                                (97, mode6.to_bytes(16, "little"), (255, 1, 1, 255)),
                                (94, bytes(16), (0, 0, 0)), (96, bytes(16), (0, 0, 0))]:
            with self.subTest(fmt=fmt):
                self.check_png(fmt, raw, (4, 4), pixel)
        self.check_png(72, red * 2, (5, 3), (255, 0, 0, 255))

    def test_bad_texture_layout(self):
        for args in [(4, 4, 98, bytes(15)), (1, 2, 28, bytes(4)), (1, 2, 0, b""), (0, 1, 61, b"")]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                decode_texture(*args)
        with self.assertRaisesRegex(ValueError, "row layout"):
            decode_texture(4, 4, 71, bytes(8), row_size=4, num_rows=2)


def psk_chunks(data):
    result = {}
    cursor = 0
    while cursor < len(data):
        name, flags, stride, count = struct.unpack_from("<20s3i", data, cursor)
        name = name.rstrip(b"\0").decode()
        assert name not in result
        cursor += 32
        raw = data[cursor:cursor + stride * count]
        assert len(raw) == stride * count
        result[name] = flags, stride, count, raw
        cursor += len(raw)
    assert cursor == len(data)
    return result


class Archive(io.BytesIO):
    def integer(self):
        return struct.unpack("<i", self.read(4))[0]

    def string(self):
        length = self.integer()
        assert length >= 0
        data = self.read(length)
        assert len(data) == length
        return data.decode()

    def chunks(self):
        result = {}
        while self.tell() < len(self.getbuffer()):
            name, count, size = self.string(), self.integer(), self.integer()
            raw = self.read(size)
            assert name not in result and len(raw) == size
            result[name] = count, raw
        return result


class ExporterTests(unittest.TestCase):
    def setUp(self):
        self.peer = ExportPeer()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.tools = Tools(self.folder, PipeClient(transport=self.peer))

    def export(self, **args):
        return self.tools.call("ht_export_mesh", dict(path="/Game/Test.Panel", out_dir=str(self.folder), **args))

    def test_psk_chunks(self):
        result = self.export(formats=["psk"])
        chunks = psk_chunks(Path(result["files"]["psk"]).read_bytes())
        self.assertEqual({k: (s, n) for k, (_, s, n, _) in chunks.items()}, {
            "ACTRHEAD": (0, 0), "PNTS0000": (12, 4), "VTXW0000": (16, 6), "FACE0000": (12, 2),
            "MATT0000": (88, 2), "REFSKELT": (120, 0), "RAWWEIGHTS": (12, 0), "EXTRAUVS0": (8, 6),
            "VERTEXCOLOR": (4, 6), "VTXNORMS": (12, 4)})
        self.assertEqual(chunks["ACTRHEAD"][0], 1999801)
        records = lambda name, fmt: list(struct.iter_unpack(fmt, chunks[name][3]))
        self.assertEqual(records("PNTS0000", "<3f"), [(x, -y, z) for x, y, z in POSITIONS])
        points, slots = [0, 1, 1, 2, 2, 3], [0, 0, 1, 0, 1, 1]
        self.assertEqual(records("VTXW0000", "<I2fB3x"), [(p, *UV0[p], s) for p, s in zip(points, slots)])
        self.assertEqual(records("FACE0000", "<3HBBI"), [(4, 2, 5, 1, 0, 1), (3, 0, 1, 0, 0, 1)])
        self.assertEqual([(v[0].rstrip(b"\0"), *v[1:]) for v in records("MATT0000", "<64s6i")],
                         [(b"Paint", 0, 0, 0, 0, 0, 0), (b"Trim", 1, 0, 0, 0, 0, 0)])
        self.assertEqual(records("EXTRAUVS0", "<2f"), [UV1[p] for p in points])
        self.assertEqual(records("VERTEXCOLOR", "<4B"), [RGBA[p] for p in points])
        self.assertEqual(records("VTXNORMS", "<3f"), [(x, -y, z) for x, y, z in NORMALS])

    def test_psk_all_uv_channels_by_wedge(self):
        mesh, _ = read_mesh(self.tools.ue, address=self.peer.mesh)
        mesh.uvs.extend(mesh.uvs[0] + i for i in range(2, 8))
        stream = io.BytesIO()
        write_psk(stream, mesh)
        chunks = psk_chunks(stream.getvalue())
        wedges = list(struct.iter_unpack("<I2fB3x", chunks["VTXW0000"][3]))
        self.assertEqual(len(wedges), 6)
        self.assertEqual([name for name in chunks if name.startswith("EXTRAUV")],
                         [f"EXTRAUVS{i}" for i in range(7)])
        for i, channel in enumerate(mesh.uvs):
            if i == 0:
                values = [(u, v) for _, u, v, _ in wedges]
            else:
                values = list(struct.iter_unpack("<2f", chunks[f"EXTRAUVS{i-1}"][3]))
            np.testing.assert_array_equal(values, channel[[w[0] for w in wedges]])

    def test_uemodel_archive(self):
        result = self.export(formats=["uemodel"])
        ar = Archive(Path(result["files"]["uemodel"]).read_bytes())
        self.assertEqual((ar.read(8), ar.string(), ar.read(1), ar.string(), ar.read(1)),
                         (b"UEFORMAT", "UEMODEL", b"\x08", "Panel", b"\0"))
        root = ar.chunks()
        self.assertEqual(list(root), ["LODS"])
        count, raw = root["LODS"]
        lod = Archive(raw)
        self.assertEqual((count, lod.string()), (1, "LOD0"))
        length = lod.integer()
        self.assertEqual(len(raw) - lod.tell(), length)
        chunks = lod.chunks()
        self.assertEqual({k: n for k, (n, _) in chunks.items()},
                         dict(VERTICES=4, INDICES=6, NORMALS=4, TANGENTS=4, TEXCOORDS=2, VERTEXCOLORS=1, MATERIALS=2))
        records = lambda name, fmt: list(struct.iter_unpack(fmt, chunks[name][1]))
        self.assertEqual(records("VERTICES", "<3f"), POSITIONS)
        self.assertEqual(records("INDICES", "<3I"), [(1, 2, 3), (0, 2, 1)])
        self.assertEqual(records("NORMALS", "<4f"), [((-1.) ** i, *n) for i, n in enumerate(NORMALS)])
        self.assertEqual(records("TANGENTS", "<3f"), [(1., 0., 0.)] * 4)
        uv = Archive(chunks["TEXCOORDS"][1])
        for expected in (UV0, UV1):
            self.assertEqual(uv.integer(), 4)
            self.assertEqual(list(struct.iter_unpack("<ff", uv.read(32))), expected)
        self.assertEqual(uv.read(), b"")
        colors = Archive(chunks["VERTEXCOLORS"][1])
        self.assertEqual((colors.string(), colors.integer()), ("COL0", 4))
        self.assertEqual(list(struct.iter_unpack("<4B", colors.read())), RGBA)
        mat = Archive(chunks["MATERIALS"][1])
        for name, first in (("Trim", 0), ("Paint", 3)):
            self.assertEqual((mat.string(), mat.string(), mat.integer(), mat.integer()), (name, "/Game/Test.Mat", first, 1))
        self.assertEqual(mat.read(), b"")

    def test_both_tools_and_texture_parameters(self):
        result = self.export(export_textures=True)
        self.assertEqual(result["sync_mode"], "zero_hook_best_effort")
        self.assertEqual(result["textures"][0]["sync_mode"], result["sync_mode"])
        self.assertEqual(set(result["files"]), {"psk", "uemodel"})
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["Grid.png", "Panel.psk", "Panel.uemodel"])
        self.assertEqual((result["vertices"], result["triangles"], result["uv_channels"]), (4, 2, 2))
        self.assertEqual(len(result["textures"]), 1)
        self.assertEqual(result["materials"][0]["interface"]["addr"], hex(self.peer.mat))
        reads = [r for r in self.peer.calls if r["op"] == "read_d3d12_buffer"]
        self.assertEqual(len(reads), 5)
        self.assertTrue(all(r["offset"] > 0 for r in reads))
        self.assertEqual(len({r["offset"] for r in reads}), 5)
        self.assertEqual(sum(r["op"] == "read_d3d12_texture" for r in self.peer.calls), 1)
        with Image.open(result["textures"][0]["path"]) as png:
            self.assertEqual((png.size, png.getpixel((1, 0))), ((2, 2), (217, 123, 7, 50)))
        result = self.tools.call("ht_export_texture", dict(address=hex(self.peer.tex), out_path=str(self.folder / "m.png"),
                                                           mip=1, slice=1))
        self.assertEqual(result["sync_mode"], "zero_hook_best_effort")
        with Image.open(result["path"]) as png:
            self.assertEqual((png.size, png.getpixel((0, 0))), ((1, 1), (217, 123, 7, 51)))
        with patch("ht_mcp.export_texture.EXPORTS", self.folder):
            self.assertEqual(self.tools.call("ht_export_texture", dict(path="/Game/Test.Grid"))["path"],
                             str(self.folder / "Grid.png"))

    def test_high_precision_inline_lod_and_missing_color(self):
        peer = ExportPeer(high=True, color=False)
        tools = Tools(self.folder, PipeClient(transport=peer))
        mesh, _ = read_mesh(tools.ue, address=peer.mesh, lod=1)
        np.testing.assert_array_equal(mesh.positions, POSITIONS)
        np.testing.assert_array_equal(mesh.normals, NORMALS)
        np.testing.assert_array_equal(mesh.tangents[:, 3], [1, -1, 1, -1])
        np.testing.assert_array_equal(mesh.uvs[1], UV1)
        np.testing.assert_array_equal(mesh.indices, [0, 2, 1])
        self.assertEqual(mesh.sections, [Section(0, 0, 1)])
        result = tools.call("ht_export_mesh", dict(address=peer.mesh, out_dir=str(self.folder), lod=1))
        self.assertEqual(Path(result["files"]["psk"]).name, "Panel_LOD1.psk")
        chunks = psk_chunks(Path(result["files"]["psk"]).read_bytes())
        self.assertNotIn("VERTEXCOLOR", chunks)
        self.assertEqual(chunks["VTXW0000"][2], 4)  # Includes the unused fourth render vertex.
        self.assertEqual(list(struct.iter_unpack("<2f", chunks["EXTRAUVS0"][3])), UV1)

    def test_wide_actorx_indices(self):
        n = 65538
        vectors = np.zeros((n, 3), dtype="<f4")
        mesh = Mesh("Wide", 0, vectors, vectors, np.zeros((n, 4), dtype="<f4"), [], None,
                    np.arange(n, dtype="<u4"), [Section(0, 0, n // 3)], [Material("M", None)])
        stream = io.BytesIO()
        write_psk(stream, mesh)
        chunks = psk_chunks(stream.getvalue())
        self.assertEqual(struct.unpack_from("<I", chunks["VTXW0000"][3], (n - 1) * 16), (65537,))
        self.assertEqual(chunks["FACE3200"][1:3], (18, n // 3))
        self.assertEqual(struct.unpack_from("<3IBBI", chunks["FACE3200"][3], -18), (65536, 65535, 65537, 0, 0, 1))

    def test_validation_and_no_partial_output(self):
        for kw in ({}, {"address": 1, "path": "mesh"}, {"address": 1, "formats": []},
                   {"address": 1, "formats": ["obj"]}, {"address": 1, "formats": ["psk", "psk"]}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.tools.call("ht_export_mesh", kw)
        with self.assertRaisesRegex(LayoutError, "expected StaticMesh"):
            self.tools.call("ht_export_mesh", {"address": self.peer.tex})
        with self.assertRaisesRegex(LayoutError, "LOD 2"):
            self.export(lod=2)
        self.peer.put(self.peer.wrapper + 0x58, "<I", 1)
        original = self.folder / "Panel.psk"
        original.write_bytes(b"prior export")
        with self.assertRaisesRegex(LayoutError, "dimension"):
            self.export(export_textures=True)
        self.assertEqual(list(self.folder.iterdir()), [original])
        self.assertEqual(original.read_bytes(), b"prior export")
        self.peer.put(self.peer.mesh + 0xF0, "<Q", 0x101)
        with self.assertRaisesRegex(LayoutError, "unaligned"):
            self.export()

    def test_pipe_validation_and_64_mib_frame(self):
        pipe = self.tools.client
        for args in ((1, 0, MAX_PAYLOAD + 1), (1, 0, 0), (1, 1 << 64, 1), (1, True, 1)):
            with self.assertRaises(ValueError):
                pipe.read_d3d12_buffer(*args)
        with self.assertRaises(ValueError):
            pipe.read_d3d12_texture(1, mip=-1)
        with patch.object(self.peer, "exchange", return_value=(dict(ok=True, resourceWidth=32, size=4), b"a")):
            with self.assertRaisesRegex(PipeError, "buffer response"):
                pipe.read_d3d12_buffer(1, 16, 4)
        with patch.object(self.peer, "exchange", return_value=(dict(ok=True), b"")):
            with self.assertRaisesRegex(PipeError, "texture response"):
                pipe.read_d3d12_texture(1)
        # Exercise WinPipe's response prefix without allocating 64 MiB in the test.
        transport = WinPipe(pid=1)
        transport.handle = 1
        with (patch("ht_mcp.pipe_client.kernel"), patch.object(transport, "_transfer") as write,
              patch.object(transport, "_read") as read):
            read.side_effect = [FRAME.pack(11, MAX_PAYLOAD), b'{"ok":true}', b"payload"]
            self.assertEqual(transport.exchange({"op": "ping"}), (dict(ok=True), b"payload"))
            self.assertEqual(read.call_args.args[0], MAX_PAYLOAD)
            self.assertTrue(all(c.args[-1] == write.call_args.args[-1] for c in read.call_args_list))
            read.side_effect = [FRAME.pack(11, MAX_PAYLOAD + 1)]
            with self.assertRaisesRegex(PipeError, "response lengths"):
                transport.exchange({"op": "ping"})

    def test_block_padded_mip_exports_logical_extent(self):
        exchange = self.peer.exchange
        def small_mip(req):
            if req["op"] != "read_d3d12_texture":
                return exchange(req)
            return (dict(ok=True, width=4, height=4, mipWidth=2, mipHeight=1, format=70, rowSize=8, numRows=1,
                         mip=2, slice=0, mipLevels=3, arraySize=1, size=8), struct.pack("<HHI", 0xF800, 0, 0))
        with patch.object(self.peer, "exchange", side_effect=small_mip):
            result = self.tools.call("ht_export_texture", dict(address=self.peer.tex, mip=2, out_path=str(self.folder / "tiny.png")))
        with Image.open(result["path"]) as png:
            self.assertEqual((png.size, png.getpixel((1, 0))), ((2, 1), (255, 0, 0, 255)))

    def test_streaming_and_release_flags_prevent_readback(self):
        img = self.peer
        flags = []
        for name, bit in (("bHasStreamingUpdatePending", 2), ("bAsyncResourceReleaseHasBeenStarted", 8)):
            field = img.field(name, "BoolProperty", 0x110, 1)
            img.put(field + 0x70, "<4B", 1, 0, bit, bit)
            flags.append(field)
        img.fields(img.tex_class, flags)
        img.put(img.pool + 12, "<I", img.cursor)
        target = self.folder / "Grid.png"
        for mask in (2, 8, 10):
            with self.subTest(mask=mask):
                img.put(img.tex + 0x110, "<B", mask)
                with self.assertRaisesRegex(LayoutError, "texture streaming or release in progress"):
                    export_texture(self.tools.ue, address=img.tex, out_path=target)
                self.assertFalse(target.exists())
                self.assertFalse(any(c["op"] == "read_d3d12_texture" for c in img.calls))
        img.put(img.tex + 0x110, "<B", 1)  # Unrelated packed flag.
        export_texture(self.tools.ue, address=img.tex, out_path=target)
        self.assertTrue(target.is_file())

    def test_cached_texture_path_migration_never_exports_replacement(self):
        img, reader = self.peer, self.tools.ue
        path, target = "/Game/Test.Grid", self.folder / "saved.png"
        target.write_bytes(b"old image")
        self.assertEqual(reader.resolve_object(path=path)[0], img.tex)
        img.put(img.tex + 24, "<I", img.name("Tint"))
        img.put(img.chunks[0] + img.slots[img.tex] * ITEM_SIZE + 16, "<i", 101)
        with self.assertRaisesRegex(LayoutError, "object not found"):
            export_texture(reader, path=path, out_path=target)
        self.assertEqual(target.read_bytes(), b"old image")
        self.assertFalse(any(c["op"] == "read_d3d12_texture" for c in img.calls))
        # Give the migrated texture its own resource. The peer rejects the old ID.
        moved = img.object("Grid", img.tex_class, img.pkg)
        img.alloc(0x60)
        private, rhi, wrapper, img.tex_id = img.alloc(0x20), img.alloc(0xE0), img.alloc(0xA0), img.alloc(8)
        img.put(moved + 0x128, "<Q", private)
        img.put(private + 0x10, "<Q", rhi)
        img.put(rhi + 0xD0, "<Q", wrapper)
        img.put(wrapper + 0x20, "<Q", img.tex_id)
        img.put(wrapper + 0x58, "<I", 3)
        result = export_texture(reader, path=path, out_path=target)
        self.assertEqual(result["object"], path)
        self.assertEqual(reader.resolve_object(path=path)[0], moved)
        with Image.open(target) as image:
            self.assertEqual(image.getpixel((0, 0)), (217, 123, 7, 50))

    def test_earlier_pool_allocation_moves_during_later_read(self):
        for field, during in ((0x128, 3), (0x128, 5), (0xB0, 5), (0xC8, 5), (0x168, 5), (0x1A8, 5)):
            with self.subTest(field=field, during=during):
                img = ExportPeer()
                tools = Tools(self.folder, PipeClient(transport=img))
                vb, = struct.unpack_from("<Q", img.data, img.lod0 + field - img.base)
                count = 0
                exchange = img.exchange

                def shift(req):
                    nonlocal count
                    if req["op"] == "read_d3d12_buffer":
                        count += 1
                        if count == during:
                            img.put(vb + 0xA8, "<I", 0)
                    return exchange(req)

                with patch.object(img, "exchange", side_effect=shift), self.assertRaisesRegex(
                        LayoutError, "buffer allocation changed"):
                    tools.ht_export_mesh(address=img.mesh, out_dir=self.folder)
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_mesh_publication_rechecks_session_and_objects(self):
        previous = {"Panel.psk": b"old mesh", "Panel.uemodel": b"old model", "Grid.png": b"old image"}
        for filename, data in previous.items():
            (self.folder / filename).write_bytes(data)
        for when in ("after_mesh", "after_texture"):
            for change in ("generation", "material", "mesh", "material_path", "both", "texture"):
                if change == "texture" and when == "after_mesh":
                    continue  # Texture references have not been read yet.
                with self.subTest(change=change, when=when):
                    img = ExportPeer()
                    tools = Tools(self.folder, PipeClient(transport=img))

                    def mutate():
                        if change in ("generation", "both"):
                            img.generation += 1
                        if change in ("mesh", "material", "both"):
                            addr = img.mesh if change == "mesh" else img.mat
                            img.put(img.chunks[0] + img.slots[addr] * ITEM_SIZE + 16, "<i", 99)
                        if change == "material_path":
                            img.put(img.mat + 24, "<I", img.name("Tint"))
                        if change == "texture":
                            img.put(img.chunks[0] + img.slots[img.tex] * ITEM_SIZE + 16, "<i", 99)

                    original = write_psk if when == "after_mesh" else export_texture

                    def change_after(*args, **kwargs):
                        result = original(*args, **kwargs)
                        mutate()
                        return result

                    with (patch("ht_mcp.export_mesh." + original.__name__, side_effect=change_after) as changed,
                          patch("ht_mcp.export_mesh.publish_files") as publish, self.assertRaises(LayoutError)):
                        tools.ht_export_mesh(address=img.mesh, out_dir=self.folder, export_textures=True)
                    changed.assert_called_once()
                    publish.assert_not_called()
                    self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir()}, previous)

    def test_streaming_change_and_locked_destination(self):
        original = self.folder / "Panel.psk"
        original.write_bytes(b"previous")
        replace = Path.replace
        replaced = []
        def fail_second(path, dest):
            if Path(dest).parent == self.folder and path.parent.name != ".previous":
                replaced.append(Path(dest))
                if len(replaced) == 2:
                    raise PermissionError("locked output")
            return replace(path, dest)
        with patch.object(Path, "replace", fail_second), self.assertRaisesRegex(PermissionError, "locked output"):
            self.export()
        self.assertEqual(list(self.folder.iterdir()), [original])
        self.assertEqual(original.read_bytes(), b"previous")

        exchange = self.peer.exchange
        def stream_out(req):
            if req["op"] == "read_d3d12_buffer":
                self.peer.put(self.peer.lod0 + 0x128, "<Q", 0)
            return exchange(req)
        with patch.object(self.peer, "exchange", side_effect=stream_out), self.assertRaisesRegex(LayoutError, "changed"):
            self.export()
        self.assertEqual(original.read_bytes(), b"previous")
