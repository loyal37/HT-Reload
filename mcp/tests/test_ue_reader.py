import struct
import unittest

from ht_mcp.pipe_client import PipeClient
from ht_mcp.ue_reader import ITEM_SIZE, PAGE, LayoutError, UEReader


class Image:
    """A sparse UObject table, two real-sized item chunks and byte-addressed UE allocations."""

    base = 0x140000000

    def __init__(self):
        self.data = bytearray(4 << 20)
        self.pos, self.generation, self.calls = 8, 0, []
        self.pool = self.alloc(128)
        self.blocks = [self.alloc(2 * PAGE, PAGE), self.alloc(2 * PAGE, PAGE)]
        self.put(self.pool + 16, "<QQ", *self.blocks)
        self.cursor, self.ids = 0, {}
        self.name("None")
        self.name("ByteProperty")
        self.chunks = [self.alloc(ITEM_SIZE * PAGE), self.alloc(ITEM_SIZE * PAGE)]
        table = self.alloc(16)
        self.put(table, "<QQ", *self.chunks)
        self.array = self.alloc(32)
        self.put(self.array, "<QQ4i", table, 0, 2 * PAGE, PAGE + 2, 2, 2)
        self.next_slot, self.slots, self.kinds = 0, {}, {}
        self.root = self.object("/Script/CoreUObject", 0, 0)
        self.meta = self.object("Class", 0, self.root)
        self.put(self.meta + 16, "<Q", self.meta)
        self.base_cls = self.type("Object")
        self.package_cls = self.type("Package", self.base_cls)
        self.put(self.root + 16, "<Q", self.package_cls)
        self.script = self.type("ScriptStruct", self.base_cls)
        self.base_mat = self.type("MaterialInterface", self.base_cls)
        self.mi = self.type("MaterialInstance", self.base_mat)
        self.mic = self.type("MaterialInstanceConstant", self.mi)
        self.pkg = self.object("/Game/Test", self.package_cls, 0)
        self.texture = self.object("Albedo", self.base_cls, self.pkg)
        self.mat = self.object("Mat", self.mi, self.pkg)
        self.child = self.object("Part", self.mic, self.mat, slot=PAGE + 1)
        self.fields(self.base_mat, [self.field("Inherited", "Int16Property", 0x28, 2)])
        param = self.type("MaterialParameterInfo", meta=self.script, size=16)
        self.fields(param, [self.field("Name", "NameProperty", 0, 8), self.field("Index", "IntProperty", 8, 4)])
        color = self.type("LinearColor", meta=self.script, size=16)
        self.texture_value = self.type("TextureParameterValue", meta=self.script, size=24)
        self.scalar_value = self.type("ScalarParameterValue", meta=self.script, size=24)
        self.vector_value = self.type("VectorParameterValue", meta=self.script, size=32)
        for owner, prop in (
            (self.texture_value, self.field("ParameterValue", "ObjectProperty", 16, 8, self.base_cls)),
            (self.scalar_value, self.field("ParameterValue", "FloatProperty", 16, 4)),
            (self.vector_value, self.field("ParameterValue", "StructProperty", 16, 16, color)),
        ):
            self.fields(owner, [self.field("ParameterInfo", "StructProperty", 0, 16, param), prop])
        self.bool_field = self.field("Enabled", "BoolProperty", 0x2C, 2)
        self.put(self.bool_field + 0x70, "<4B", 2, 1, 4, 4)
        props = [self.bool_field, self.field("Count", "IntProperty", 0x30, 4),
                 self.field("Weight", "FloatProperty", 0x34, 4), self.field("Label", "NameProperty", 0x38, 8),
                 self.field("Title", "StrProperty", 0x40, 16),
                 self.field("Texture", "ObjectProperty", 0x50, 8, self.base_cls),
                 self.field("Numbers", "ArrayProperty", 0x58, 16, self.field("Item", "IntProperty", 0, 4)),
                 self.field("Weak", "WeakObjectProperty", 0x78, 8, self.base_cls),
                 self.field("Soft", "SoftObjectProperty", 0x80, 40, self.base_cls),
                 self.field("Class", "ClassProperty", 0xD0, 8, self.meta, self.base_cls)]
        for owner, key, at, size in ((self.texture_value, "Texture", 0x68, 24),
                                     (self.scalar_value, "Scalar", 0xA8, 24),
                                     (self.vector_value, "Vector", 0xB8, 32)):
            props.append(self.field(key + "ParameterValues", "ArrayProperty", at, 16,
                                    self.field("Item", "StructProperty", 0, size, owner)))
            item = self.alloc(size)
            self.put(item, "<IIi", self.name("Tint"), 0, -1)
            if key == "Texture":
                self.put(item + 16, "<Q", self.texture)
            elif key == "Scalar":
                self.put(item + 16, "<f", 2.5)
            else:
                self.put(item + 16, "<4f", 0.25, 0.5, 0.75, 1.0)
            self.put(self.mat + at, "<Qii", item, 1, 1)
        self.fields(self.mi, props)
        self.put(self.mat + 0x28, "<h", -23)
        self.put(self.mat + 0x2C, "<2B", 0, 0x84)
        self.put(self.mat + 0x30, "<if", -17, 1.25)
        self.put(self.mat + 0x38, "<II", self.name("银宫", wide=True), 3)
        self.fstring(self.mat + 0x40, "palette 🟩")
        self.put(self.mat + 0x50, "<Q", self.texture)
        nums = self.alloc(12)
        self.put(nums, "<3i", 11, 12, 13)
        self.put(self.mat + 0x58, "<Qii", nums, 3, 3)
        self.put(self.mat + 0x78, "<ii", self.slots[self.texture], 77)
        self.put(self.mat + 0x80, "<iiIIII", -1, 0, self.name("/Game/Test"), 0, self.name("Albedo"), 0)
        self.put(self.mat + 0xD0, "<Q", self.mi)
        self.put(self.pool + 8, "<II", 0, self.cursor)

    def alloc(self, n, alignment=8):
        self.pos = (self.pos + alignment - 1) & -alignment
        addr = self.base + self.pos
        self.pos += n
        assert self.pos <= len(self.data)
        return addr

    def put(self, addr, fmt, *values):
        struct.pack_into(fmt, self.data, addr - self.base, *values)

    def write(self, addr, raw):
        i = addr - self.base
        self.data[i:i + len(raw)] = raw

    def name(self, text, wide=False):
        if text not in self.ids:
            raw = text.encode("utf-16-le" if wide else "ascii")
            self.ids[text] = self.cursor // 2
            self.put(self.blocks[0] + self.cursor, "<H", (len(raw) // (1 + wide) << 6) | wide)
            self.write(self.blocks[0] + self.cursor + 2, raw)
            self.cursor += (len(raw) + 3) & ~1
        return self.ids[text]

    def fstring(self, addr, text):
        raw = (text + "\0").encode("utf-16-le")
        ptr = self.alloc(len(raw))
        self.write(ptr, raw)
        self.put(addr, "<Qii", ptr, len(raw) // 2, len(raw) // 2)

    def object(self, name, cls, outer, slot=None):
        if slot is None:
            slot = self.next_slot
            self.next_slot += 1
        addr = self.alloc(0x120)
        self.put(addr, "<QIiQIIQ", self.base, 0, slot, cls, self.name(name), 0, outer)
        self.put(self.chunks[slot // PAGE] + slot % PAGE * ITEM_SIZE, "<Qiii", addr, 0, -1, 77)
        self.slots[addr] = slot
        return addr

    def type(self, name, super_=0, meta=None, size=0x120):
        addr = self.object(name, meta or self.meta, self.root)
        self.put(addr + 0x40, "<QQQii", super_, 0, 0, size, 8)
        return addr

    def field(self, name, kind, offset, size, *payload):
        if kind not in self.kinds:
            self.kinds[kind] = self.alloc(0x28)
            self.put(self.kinds[kind], "<II", self.name(kind), 0)
        addr = self.alloc(0x80)
        self.put(addr + 8, "<QQQII", self.kinds[kind], self.mi | 1, 0, self.name(name), 0)
        self.put(addr + 0x30, "<iiQ", 1, size, 0x100000001)
        self.put(addr + 0x44, "<i", offset)
        if kind == "ArrayProperty" and payload:
            self.put(addr + 0x70, "<Q", 0x6800001900)
            self.put(addr + 0x78, "<Q", payload[0])
        else:
            for i, value in enumerate(payload):
                self.put(addr + 0x70 + 8 * i, "<Q", value)
        return addr

    def fields(self, addr, fields):
        self.put(addr + 0x50, "<Q", fields[0])
        for a, b in zip(fields, fields[1:]):
            self.put(a + 0x18, "<Q", b)

    def span(self, at, n):
        pos = int(at, 16) - self.base
        return bytes(self.data[pos:pos + n]) if 0 <= pos <= len(self.data) - n else None

    def exchange(self, req):
        self.calls.append(req)
        op = req["op"]
        if op == "ping":
            return dict(ok=True, pid=62, generation=self.generation, protocol=1, abi=1, probeEnabled=True), b""
        if op == "ue_globals":
            return dict(ok=True, gNames=self.pool, gObjects=self.array, numElements=PAGE + 2), b""
        if op == "read_mem":
            data = self.span(req["addr"], req["size"])
            if data is None:
                return dict(ok=False, error="unreadable"), b""
            return dict(ok=True, size=len(data)), data
        if op == "read_batch":
            data = [self.span(at, n) for at, n in req["reads"]]
            return (dict(ok=True, results=[len(d or b"") for d in data], okMask=[d is not None for d in data]),
                    b"".join(d for d in data if d is not None))
        if op == "command":
            if req["line"].startswith("pkgs"):
                return dict(ok=True, result=dict(ok=True, total=3, paks=["a", "b", "c"])), b""
            return dict(ok=True, result=dict(ok=True, cmd=req["line"])), b""
        raise AssertionError(req)

    def close(self):
        pass


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.image = Image()
        self.ue = UEReader(PipeClient(transport=self.image))

    def test_core_item_layouts_and_packed_serial(self):
        for stride, packed in [(16, True), (24, False), (32, False), (40, False)]:
            with self.subTest(stride=stride):
                class HighImage(Image):
                    base = 0x120140000000

                img = HighImage()
                img.data.extend(bytes(3 << 20))
                new = [img.alloc(stride * PAGE), img.alloc(stride * 2)]
                table = img.alloc(16)
                img.put(table, "<QQ", *new)
                img.put(img.array, "<Q", table)
                for addr, slot in img.slots.items():
                    block, i = divmod(slot, PAGE)
                    at = new[block] + i * stride
                    if packed:
                        img.put(at, "<IIii", (addr >> 3) & 0xFFFFFFFF, 0x80000000 | (addr >> 35), -1, 77)
                    else:
                        img.put(at, "<Qiii", addr, 0, -1, 77)
                exchange = img.exchange

                def query(request):
                    data, payload = exchange(request)
                    if request["op"] == "ue_globals":
                        data.update(itemSize=stride, itemPacked=packed)
                    return data, payload

                img.exchange = query
                reader = UEReader(PipeClient(transport=img))
                result = reader.find_objects(class_name="MaterialInstance")
                self.assertEqual(result["count"], 2)
                self.assertEqual(reader.objects.slot(PAGE + 1), (img.child, 77))
                self.assertEqual(reader.objects.slot(img.slots[img.mat]), (img.mat, 77))

    def test_array_with_unshifted_inner(self):
        img = self.image
        inner = img.field("Value", "IntProperty", 0, 4)
        array = img.field("Values", "ArrayProperty", 8, 16, inner)
        img.put(array + 0x70, "<QQ", inner, 0)
        img.put(img.pool + 12, "<I", img.cursor)
        self.ue.prepare()
        self.assertEqual(self.ue.classes.field(array).payload_offset, 0x70)

    def test_names_blocks_growth_and_number(self):
        self.ue.prepare()
        names, img = self.ue.names, self.image
        self.assertEqual(names.decode(0), "None")
        self.assertEqual(names.decode(3), "ByteProperty")
        self.assertEqual(names.decode(img.ids["银宫"], 1), "银宫_0")
        i = img.name("Added")
        img.put(img.pool + 12, "<I", img.cursor)
        self.assertEqual(names.decode(i), "Added")
        # A name straddles a 64 KiB cache page inside a block of 16-bit offsets.
        img.put(img.pool + 8, "<II", 1, PAGE + 4)
        img.put(img.blocks[1] + PAGE - 2, "<H4s", 4 << 6, b"Edge")
        self.assertEqual(names.decode(PAGE + PAGE // 2 - 1), "Edge")

    def test_walk_inheritance_filter_pagination_and_refresh(self):
        kw = dict(class_name="MaterialInstance", package_filter="/game/test", name_regex="Mat|Part",
                  path_regex=r"Test\.Mat", limit=1)
        first = self.ue.find_objects(**kw)
        self.assertEqual(first["objects"][0]["full_path"], "/Game/Test.Mat")
        second = self.ue.find_objects(**kw, offset=first["next_offset"])
        child = second["objects"][0]
        self.assertEqual((child["index"], child["outer_chain"], child["full_path"]),
                         (PAGE + 1, ["/Game/Test", "Mat"], "/Game/Test.Mat:Part"))
        self.assertIn("MaterialInstance", child["super_chain"])
        self.assertIsNone(second["next_offset"])
        self.assertEqual(self.ue.find_objects(**kw, include_subclasses=False)["next_offset"], None)
        self.image.put(self.image.chunks[1] + ITEM_SIZE, "<Q", 0)
        self.assertEqual(self.ue.find_objects(**kw, refresh=True)["next_offset"], None)
        self.image.put(self.image.chunks[1] + ITEM_SIZE, "<Q", self.image.child)
        self.image.generation += 1
        self.assertEqual(self.ue.find_objects(**kw)["next_offset"], 1)
        self.assertTrue(any(q["op"] == "read_batch" and len(q["reads"]) > 2 for q in self.image.calls))

    def test_class_layout_and_live_values(self):
        info = self.ue.inspect_class(name="MaterialInstance")
        fields = {p["name"]: p for p in info["properties"]}
        self.assertEqual((fields["Enabled"]["offset"], fields["Enabled"]["byte_offset"], fields["Enabled"]["byte_mask"]),
                         (0x2C, 1, 4))
        self.assertEqual(fields["Texture"]["property_class_name"], "Object")
        self.assertEqual(fields["Class"]["meta_class_name"], "Object")
        self.assertEqual(fields["Numbers"]["inner_type"], "IntProperty")
        self.assertEqual(fields["Inherited"]["owner"], "MaterialInterface")
        result = self.ue.inspect_object(path="/Game/Test.Mat", max_array_items=2)["properties"]
        self.assertIs(result["Enabled"], True)
        self.assertEqual([result[k] for k in ("Count", "Weight", "Label", "Title", "Inherited")],
                         [-17, 1.25, "银宫_2", "palette 🟩", -23])
        texture = dict(addr=hex(self.image.texture), path="/Game/Test.Albedo")
        texture["class"] = "Object"
        for key in ("Texture", "Weak", "Soft"):
            self.assertEqual(result[key], texture)
        self.assertEqual(result["Numbers"], dict(count=3, items=[11, 12], truncated=True))
        for key in ("Texture", "Scalar", "Vector"):
            item = result[key + "ParameterValues"]["items"][0]
            self.assertEqual(item["ParameterInfo"], dict(Name="Tint", Index=-1))
            expected = {"Texture": texture, "Scalar": 2.5, "Vector": dict(r=0.25, g=0.5, b=0.75, a=1.0)}
            self.assertEqual(item["ParameterValue"], expected[key])
        self.image.put(self.image.mat + 0x2D, "<B", 0x80)
        self.image.put(self.image.mat + 0x78 + 4, "<i", 76)
        props = self.ue.inspect_object(address=hex(self.image.mat), include_inherited=False,
                                       property_filter="Enabled|Weak|Inherited")["properties"]
        self.assertEqual(props, dict(Enabled=False, Weak=None))

    def test_cached_path_rejects_live_changes(self):
        for change in ("rename", "outer", "package_name", "reuse", "slot", "cycle", "name_entry"):
            with self.subTest(change=change):
                img = Image()
                ue = UEReader(PipeClient(transport=img))
                path = "/Game/Test.Mat"
                self.assertEqual(ue.resolve_object(path=path.upper())[0], img.mat)
                slot = img.chunks[0] + img.slots[img.mat] * ITEM_SIZE
                if change == "rename":
                    img.put(img.mat + 24, "<I", img.name("Tint"))
                elif change == "outer":
                    img.put(img.mat + 32, "<Q", img.root)
                elif change == "package_name":
                    img.put(img.pkg + 24, "<I", img.name("Object"))
                elif change == "reuse":
                    img.put(slot + 16, "<i", 78)
                    img.put(img.mat + 16, "<QII", img.base_cls, img.name("Label"), 0)
                elif change == "slot":
                    img.put(slot, "<Q", img.texture)
                elif change == "cycle":
                    img.put(img.pkg + 32, "<Q", img.mat)
                else:
                    img.write(img.blocks[0] + img.name("Mat") * 2 + 2, b"New")
                img.calls.clear()
                with self.assertRaisesRegex(LayoutError, "^object not found$"):
                    ue.resolve_object(path=path)
                self.assertEqual(sum(c["op"] == "read_mem" and c["addr"] == hex(img.array)
                                     for c in img.calls), 1)

    def test_migrated_path_and_live_outers(self):
        img = self.image
        path = "/Game/Test.Mat:Part"
        self.assertEqual(self.ue.resolve_object(path=path)[0], img.child)
        img.put(img.child + 32, "<Q", img.root)
        new = img.object("Part", img.mic, img.mat)
        self.assertEqual(self.ue.resolve_object(path=path)[0], new)
        self.assertEqual(self.ue.objects.live_path(img.child), "/Script/CoreUObject.Part")
        self.assertEqual(self.ue.objects.live_path(new), path)

    def test_limits_cycles_and_replaced_slots(self):
        img = self.image
        result = self.ue.inspect_object(address=img.mat, max_depth=1, property_filter="^TextureParameter")["properties"]
        self.assertTrue(result["TextureParameterValues"]["items"][0]["ParameterInfo"]["truncated"])
        img.put(img.mat + 0x58, "<Qii", 1, 20, 1)
        self.assertIn("error", self.ue.inspect_object(address=img.mat)["properties"]["Numbers"])
        img.put(img.bool_field + 0x18, "<Q", img.bool_field)
        self.ue.prepare(refresh=True)
        with self.assertRaisesRegex(LayoutError, "cyclic"):
            self.ue.inspect_class(address=img.mi)
        img.put(img.chunks[0] + img.slots[img.mat] * ITEM_SIZE, "<Q", img.texture)
        with self.assertRaisesRegex(LayoutError, "replaced"):
            self.ue.inspect_object(address=img.mat)
