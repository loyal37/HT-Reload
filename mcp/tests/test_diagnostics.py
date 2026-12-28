import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ht_mcp import export_common
from ht_mcp.custom_versions import VANILLA_UE56
from ht_mcp.export_usmap import parse_usmap
from ht_mcp.pipe_client import MAX_READ, MAX_SPANS, PipeClient, PipeError, UnreadableError
from ht_mcp.tools import Tools
from test_ue_reader import Image


CORE = "375EC13C-06E4-48FB-B500-84F0262A717E"
MAIN = "697DD581-E64F-41AB-AA4A-51ECBEB7B628"
STUDIO = "A1B2C3D4-5678-9ABC-CAFE-1234DEADBEEF"


class DiagnosticsImage(Image):
    def __init__(self):
        super().__init__()
        self.enum_cls = self.type("Enum", self.base_cls)
        self.mode = self.enum("EMode", [("EMode::Low", -17), ("High", 2**40 + 11), ("EMode::高", 6)])
        self.enum("EEmpty", [])
        self.lod = self.type("SkeletalMeshLODInfo", meta=self.script, size=24)
        self.fields(self.lod, [self.field("Weight", "DoubleProperty", 0, 8)])
        texture = self.type("Texture", self.base_cls)
        self.fields(texture, [self.field("Base", "NameProperty", 0x28, 8)])
        self.tex = self.type("Texture2D", texture, size=512)
        flags = self.field("Flags", "ByteProperty", 48, 1, 0)
        self.put(flags + 0x30, "<i", 3)
        self.inner = self.field("Item", "StructProperty", 0, 24, self.lod)
        self.key = self.field("Key", "NameProperty", 0, 8)
        self.number = self.field("Number", "Int16Property", 0, 2)
        elements = self.field("Elements", "SetProperty", 0, 80, self.inner)
        self.props = [
            flags, self.field("Mode", "ByteProperty", 51, 1, self.mode),
            self.field("Explicit", "EnumProperty", 52, 2, self.number, self.mode),
            self.field("LOD", "StructProperty", 56, 24, self.lod),
            self.field("LODs", "ArrayProperty", 80, 16, self.inner),
            self.field("Lookup", "MapProperty", 96, 80, self.key, elements),
            self.field("Tags", "SetProperty", 176, 80, self.key),
            self.field("Maybe", "OptionalProperty", 256, 32, self.inner),
            self.field("Mystery", "StudioProperty", 288, 4),
            self.field("End", "Int32Property", 292, 4),
        ]
        self.fields(self.tex, self.props)
        self.versions = dict(ok=True, fileVersion="5.6.1.0", productVersion="5.6.1-studio", fileVersionString="5.6.1",
                             tableAddress="0xABCD", stride=48, count=3, hasFriendlyName=True, versions=[
                                 dict(guid=guid, version=version, referenceCount=1, validator="0x0",
                                      friendlyNameComparison=self.name(name), friendlyNameNumber=number)
                                 for guid, version, name, number in [
                                     (CORE, 4, "Dev-Core", 0), (MAIN.lower(), 117, "UE5-Main", 0),
                                     (STUDIO, 72, "Studio", 2)]])
        self.globals_error = None
        self.publish()

    def publish(self):
        self.put(self.pool + 12, "<I", self.cursor)

    def enum(self, name, entries, meta=None):
        addr = self.object(name, meta or self.enum_cls, self.root)
        self.fstring(addr + 0x30, name)
        ptr = self.alloc(16 * len(entries)) if entries else 0
        self.put(addr + 0x40, "<Qii", ptr, len(entries), len(entries))
        for i, (entry, value) in enumerate(entries):
            self.put(ptr + 16 * i, "<IIq", self.name(entry, wide=not entry.isascii()), 0, value)
        return addr

    def shifted(self, name, kind, *payload):
        ptr = self.field(name, kind, 0, 8)
        if len(payload) == 2:
            self.alloc(8)
        self.put(ptr + 0x70, "<Q", self.base_cls)  # aligned and readable, but not an FProperty
        self.put(ptr + 0x78, "<" + "Q" * len(payload), *payload)
        return ptr

    def exchange(self, req):
        if req["op"] == "ue_custom_versions":
            self.calls.append(req)
            return self.versions, b""
        if req["op"] == "ue_globals" and self.globals_error:
            return dict(ok=False, error=self.globals_error), b""
        return super().exchange(req)


class UsmapTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.target = self.folder / "test.usmap"
        self.img = DiagnosticsImage()
        self.tools = Tools(".", PipeClient(transport=self.img))

    def dump(self, **args):
        return self.tools.call("ht_dump_usmap", dict(out_path=str(self.target), **args))

    def test_explicit_and_ordinal_enums_and_schema_bytes(self):
        sidecar = self.folder / "sub" / "schema.json"
        for version in (4, 3):
            with self.subTest(version=version):
                result = self.dump(usmap_version=version, schema_json_path=str(sidecar), refresh=True)
                self.assertEqual(result, json.loads(sidecar.read_text(encoding="utf-8")))
                raw = self.target.read_bytes()
                self.assertEqual(raw[:8], bytes((0xC4, 0x30, version, 0, 0, 0, 0, 0)))
                self.assertEqual(struct.unpack_from("<II", raw, 8), (len(raw) - 16,) * 2)
                self.assertEqual(result["size_bytes"], len(raw))
                parsed = parse_usmap(raw)
                names = parsed["names"]
                self.assertEqual(len(set(names)), len(names))
                self.assertEqual(result["name_count"], len(names))
                self.assertEqual(result["struct_count"], len(parsed["structs"]))
                self.assertEqual(result["enum_count"], 2)
                self.assertEqual(parsed["version"], version)
                self.assertEqual(names[:5], ["EMode", "Low", "High", "高", "EEmpty"])
                values = [-17, 2**40 + 11, 6] if version == 4 else range(3)
                self.assertEqual(parsed["enums"], [dict(name="EMode", entries=list(zip(values, names[1:4]))),
                                                    dict(name="EEmpty", entries=[])])
                # Check the physical representation independently of the round-trip reader.
                table = b"".join(struct.pack("<H", len(b)) + b for b in (n.encode() for n in names))
                enums = struct.pack("<IiH", 2, 0, 3)
                enums += b"".join(struct.pack("<qi", v, i) if version == 4 else struct.pack("<i", i)
                                  for i, v in enumerate(values, 1))
                enums += struct.pack("<iHI", 4, 0, result["struct_count"])
                self.assertTrue(raw[16:].startswith(struct.pack("<I", len(names)) + table + enums))
                structs = {s["name"]: s for s in parsed["structs"]}
                tex = structs["Texture2D"]
                self.assertEqual((tex["super"], tex["prop_count"], tex["serializable_prop_count"]), ("Texture", 12, 10))
                self.assertIsNone(structs["Object"]["super"])
                props = tex["properties"]
                self.assertEqual([p["schema_idx"] for p in props], [0, *range(3, 12)])
                self.assertEqual([p["ptype"] for p in props], [0, 26, 26, 9, 8, 24, 25, 28, 255, 2])
                self.assertEqual(props[0]["array_dim"], 3)
                self.assertEqual([p["underlying"]["ptype"] for p in props[1:3]], [0, 22])
                self.assertEqual([p["enum_name"] for p in props[1:3]], ["EMode"] * 2)
                lod = dict(ptype=9, struct_name="SkeletalMeshLODInfo")
                self.assertEqual(props[3]["struct_name"], lod["struct_name"])
                self.assertEqual(props[4]["inner"], lod)
                self.assertEqual((props[5]["key"], props[5]["value"]), (dict(ptype=5), dict(ptype=25, inner=lod)))
                self.assertEqual(props[6]["inner"], dict(ptype=5))
                self.assertEqual(props[7]["inner"], lod)
                self.assertEqual(structs["SkeletalMeshLODInfo"]["properties"][0]["ptype"], 7)
                ref = struct.pack("<i", names.index("SkeletalMeshLODInfo"))
                encoded = [b"\0", b"\x1a\0" + bytes(4), b"\x1a\x16" + bytes(4), b"\x09" + ref, b"\x08\x09" + ref,
                           b"\x18\x05\x19\x09" + ref, b"\x19\x05", b"\x1c\x09" + ref, b"\xff", b"\x02"]
                expected = struct.pack("<iiHH", names.index("Texture2D"), names.index("Texture"), 12, 10)
                for i, (prop, code) in enumerate(zip(props, encoded)):
                    expected += struct.pack("<HBi", i + 2 if i else 0, 1 if i else 3, names.index(prop["name"])) + code
                self.assertIn(expected, raw)
                core = result["core_classes"]["Texture2D"]
                self.assertEqual(core["properties_size"], 512)
                self.assertEqual(core["super_chain"], ["Texture", "Object"])
                self.assertEqual(len(core["properties"]), 10)
                self.assertEqual(core["properties"][0], dict(schema_idx=0, name="Flags", type="ByteProperty",
                                                             offset=48, element_size=1, array_dim=3))
                self.assertEqual(core["properties"][1]["enum_name"], "EMode")
                self.assertEqual(core["properties"][3]["struct_name"], "SkeletalMeshLODInfo")
                self.assertEqual(core["properties"][4]["inner_struct_name"], "SkeletalMeshLODInfo")
                self.assertEqual(core["properties"][4]["inner_type"], "StructProperty")
                self.assertEqual(core["properties"][4]["inner_name"], "Item")
                self.assertEqual(len(result["warnings"]), 1)
                self.assertIn("StudioProperty", result["warnings"][0])
                self.assertIn("255", result["warnings"][0])
                self.assertTrue(any(q["op"] == "ue_globals" and q["refresh"] for q in self.img.calls))

    def test_shifted_and_invalid_payloads(self):
        img = self.img
        wrong_enum = img.shifted("Enumeration", "EnumProperty", img.number, img.mode)
        img.put(wrong_enum + 0x70, "<Q", img.key)  # valid child, but +0x78 is a field, not an enum
        props = [wrong_enum, img.shifted("Mapping", "MapProperty", img.key, img.number),
                 img.shifted("Members", "SetProperty", img.inner),
                 img.shifted("Possible", "OptionalProperty", img.key),
                 img.field("Broken", "MapProperty", 0, 8, 1, 0),
                 img.field("Cycle", "ArrayProperty", 0, 8, 0),
                 img.field("Missing", "StructProperty", 0, 8, img.mat),
                 img.field("Tail", "BoolProperty", 0, 1)]
        img.put(props[5] + 0x78, "<Q", props[5])
        img.fields(img.tex, props)
        img.publish()
        result = self.dump()
        warnings = "\n".join(result["warnings"])
        for kind in ("EnumProperty", "MapProperty", "SetProperty", "OptionalProperty"):
            self.assertIn(f"shifted {kind} payload at +0x78", warnings)
        self.assertEqual(warnings.count("Unknown (255)"), 3)
        tex = next(s for s in parse_usmap(self.target.read_bytes())["structs"] if s["name"] == "Texture2D")
        self.assertEqual([p["ptype"] for p in tex["properties"]], [26, 24, 25, 28, 255, 255, 255, 1])
        self.assertEqual(tex["properties"][1]["value"], {"ptype": 22})
        self.assertEqual(tex["properties"][3]["inner"], {"ptype": 5})
        for addr in props[:4]:
            self.assertEqual(self.tools.ue.classes.field(addr).payload_offset, 0x78)
        self.assertEqual(self.tools.ue.classes.field(props[3]).extra, {"value": img.key})

    def test_enum_validation_large_names_and_batching(self):
        img = self.img
        img.data.extend(bytes(2 << 20))
        enum_sub = img.type("UserDefinedEnum", img.enum_cls)
        long_name = "高" * 130
        img.enum("EBig", [(long_name, -2**63)] + [("Same", i) for i in range(299)], enum_sub)
        for i, header in enumerate([(0, 2, 2), (img.pool + 1, 1, 1), (img.pool, -1, 0), (img.pool, 2, 1),
                                    (0, 0, 65537), (img.pool, 65536, 65536)]):
            img.put(img.enum(f"EBad{i}", []) + 0x40, "<Qii", *header)
        broken = img.enum("EInvalidName", [("Good", 0), ("Bad", 1)])
        data, = struct.unpack_from("<Q", img.data, broken + 0x40 - img.base)
        img.put(data + 16, "<I", 0xffffffff)
        for i in range(6):
            img.put(img.enum(f"EUnreadable{i}", []) + 0x40, "<Qii", 0x10000, 65535, 65536)
        for i in range(MAX_SPANS + 4):
            img.enum(f"E{i}", [])
            img.type(f"S{i}", meta=img.script)
        img.publish()
        result = self.dump()
        enums = {e["name"]: e["entries"] for e in parse_usmap(self.target.read_bytes())["enums"]}
        self.assertEqual(len(enums), MAX_SPANS + 7)
        self.assertEqual(enums["EBig"][0], (-2**63, long_name))
        self.assertEqual(len(enums["EBig"]), 300)
        self.assertEqual(sum("Skipping enum" in w for w in result["warnings"]), 13)
        batches = [r["reads"] for r in img.calls if r["op"] == "read_batch"]
        for size in (16, 32):
            self.assertTrue(any(len(b) == MAX_SPANS and all(n == size for _, n in b) for b in batches))
        self.assertTrue(any(len(b) > 4 and all(n == 0x80 for _, n in b) for b in batches))
        self.assertTrue(all(len(b) <= MAX_SPANS and sum(n for _, n in b) <= MAX_READ for b in batches))

    def test_remaining_property_codes_and_aliases(self):
        img = self.img
        codes = {"ObjectPtr": 4, "Class": 4, "Delegate": 6, "Str": 10, "Text": 11, "Interface": 12,
                 "MulticastDelegate": 13, "MulticastInlineDelegate": 13, "MulticastSparseDelegate": 13,
                 "WeakObject": 14, "LazyObject": 15, "AssetObject": 16, "SoftObject": 17, "SoftClass": 17,
                 "UInt64": 18, "UInt32": 19, "UInt16": 20, "Int64": 21, "Int8": 23, "FieldPath": 27,
                 "Utf8Str": 29, "AnsiStr": 30, "Int": 2, "Float": 3, "Object": 4}
        img.fields(img.tex, [img.field(kind, kind + "Property", i, 1) for i, kind in enumerate(codes)])
        img.publish()
        self.assertEqual(self.dump()["warnings"], [])
        tex = next(s for s in parse_usmap(self.target.read_bytes())["structs"] if s["name"] == "Texture2D")
        self.assertEqual({p["name"]: p["ptype"] for p in tex["properties"]}, codes)

    def test_corrupt_field_and_nested_unknown_keep_schema_positions(self):
        img = self.img
        custom = img.field("Odd", "StudioProperty", 0, 1)
        nested = img.field("Nested", "ArrayProperty", 0, 16, custom)
        missing = img.field("UnreadableName", "IntProperty", 16, 4)
        img.put(missing + 0x20, "<I", 0xffffffff)
        img.put(missing + 0x30, "<i", 3)
        large = img.field("Large", "ByteProperty", 24, 1)
        img.put(large + 0x30, "<i", 256)
        tail = img.field("Tail", "IntProperty", 280, 4)
        img.fields(img.tex, [nested, missing, large, tail])
        img.put(tail + 0x18, "<Q", nested)
        img.publish()
        result = self.dump()
        tex = next(s for s in parse_usmap(self.target.read_bytes())["structs"] if s["name"] == "Texture2D")
        self.assertEqual((tex["prop_count"], tex["serializable_prop_count"]), (261, 2))
        self.assertEqual(tex["properties"][0]["inner"], dict(ptype=255))
        self.assertEqual(tex["properties"][1]["schema_idx"], 260)
        self.assertEqual(len(result["warnings"]), 4)

    def test_default_output_json_options_and_atomic_failure(self):
        sidecar = self.folder / "schema.json"
        with patch.object(export_common, "EXPORTS", self.folder):
            result = self.tools.call("ht_dump_usmap", dict(include_core_schemas=False, schema_json_path=str(sidecar)))
        self.assertNotIn("core_classes", result)
        self.assertIn("Texture2D", json.loads(sidecar.read_text(encoding="utf-8"))["core_classes"])
        self.assertEqual(Path(result["path"]), self.folder / "HT.usmap")
        self.assertEqual(parse_usmap(Path(result["path"]).read_bytes())["version"], 4)
        self.target.write_bytes(b"previous")
        before = {p: p.read_bytes() for p in self.folder.iterdir()}
        with patch.object(Path, "replace", side_effect=PermissionError("locked")), self.assertRaises(PermissionError):
            self.dump(schema_json_path=str(sidecar))
        self.assertEqual({p: p.read_bytes() for p in self.folder.iterdir()}, before)
        with self.assertRaises(ValueError):
            self.dump(schema_json_path=str(self.target))
        for bad in (2, 5, True, "4"):
            with self.assertRaises(ValueError):
                self.dump(usmap_version=bad)
        self.img.globals_error = "probe_disabled"
        with self.assertRaisesRegex(PipeError, "probe_disabled"):
            self.dump(refresh=True)
        self.assertEqual(self.target.read_bytes(), b"previous")

    def test_parser_rejects_malformed_lengths_and_indices(self):
        self.dump()
        raw = self.target.read_bytes()
        for i in (0, 2, 3, 7, 8, 12):
            changed = bytearray(raw)
            changed[i] ^= 0x80
            with self.assertRaises(ValueError):
                parse_usmap(changed)
        for invalid in (raw[:10], raw + b"x", raw[:-1], raw[:-1] + b"\xfe"):
            with self.assertRaises(ValueError):
                parse_usmap(invalid)
        for data in (raw[16:] + b"x", raw[16:-1], struct.pack("<IIiH", 0, 1, -1, 0)):
            with self.assertRaises(ValueError):
                parse_usmap(struct.pack("<HBIBII", 0x30C4, 4, 0, 0, len(data), len(data)) + data)


class CustomVersionTests(unittest.TestCase):
    def setUp(self):
        self.img = DiagnosticsImage()
        self.tools = Tools(".", PipeClient(transport=self.img))

    def inspect(self, **kwargs):
        return self.tools.call("ht_custom_versions", kwargs)

    def test_vanilla_changed_and_unknown_guids(self):
        result = self.inspect()
        self.assertEqual((result["file_version"], result["product_version"]), ("5.6.1.0", "5.6.1-studio"))
        self.assertEqual(result["file_version_string"], "5.6.1")
        self.assertEqual((result["table_address"], result["stride"], result["total_count"]), ("0xABCD", 48, 3))
        self.assertEqual(result["matched_vanilla_count"], 1)
        self.assertNotIn("matched_vanilla", result)
        custom, = result["custom_guids"]
        self.assertEqual((custom["guid"], custom["friendly_name"], custom["version"]), (STUDIO, "Studio_1", 72))
        diff, = result["version_diffs"]
        self.assertEqual((diff["guid"], diff["name"], diff["friendly_name"]), (MAIN, "UE5MainStreamObjectVersion", "UE5-Main"))
        self.assertEqual((diff["expected_ue56"], diff["actual"], diff["delta"]), (121, 117, -4))
        self.assertEqual(self.img.calls[0], dict(op="ue_custom_versions", refresh=False))
        exact, = self.inspect(refresh=True, include_vanilla=True)["matched_vanilla"]
        self.assertEqual((exact["name"], exact["friendly_name"], exact["version"]), ("CoreObjectVersion", "Dev-Core", 4))
        self.assertIn(dict(op="ue_custom_versions", refresh=True), self.img.calls)
        self.assertIn(dict(op="ue_globals", refresh=True), self.img.calls)
        self.assertEqual(VANILLA_UE56["12F88B9F-8875-4AFC-A67C-D90C383ABD29"], ("RenderingObjectVersion", 49))
        self.assertEqual(VANILLA_UE56["D78A4A00-E858-4697-BAA8-19B5487D46B4"], ("SkeletalMeshCustomVersion", 18))

    def test_missing_names_and_error_propagation(self):
        self.img.globals_error = "not_found"
        self.assertIsNone(self.inspect()["custom_guids"][0]["friendly_name"])
        self.img.globals_error = None
        self.img.versions["versions"][2]["friendlyNameComparison"] = 0xffffffff
        self.assertIsNone(self.inspect()["custom_guids"][0]["friendly_name"])
        with patch.object(self.tools.ue.names, "decode", side_effect=UnreadableError("unreadable")):
            self.assertIsNone(self.inspect()["version_diffs"][0]["friendly_name"])
        self.img.versions["hasFriendlyName"] = False
        self.assertIsNone(self.inspect(include_vanilla=True)["matched_vanilla"][0]["friendly_name"])
        for error in ("probe_disabled", "not_found"):
            self.img.versions = dict(ok=False, error=error)
            with self.assertRaisesRegex(PipeError, error):
                self.inspect()
        with self.assertRaises(ValueError):
            self.inspect(include_vanilla=1)
