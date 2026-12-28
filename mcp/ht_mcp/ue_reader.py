"""HT shipping layouts. Each reader belongs to one core generation."""

from dataclasses import dataclass
import math
import re
import struct
import uuid

from .pipe_client import MAX_READ, MAX_SPANS, PipeError, UnreadableError, address as parse_address


PAGE = 65536
ITEM_SIZE = 24
UOBJECT = struct.Struct("<QIiQIIQ")
TARRAY = struct.Struct("<Qii")
FNAME = struct.Struct("<II")


class LayoutError(ValueError):
    pass


def read_batches(client, spans):
    """Yield data or None in request order, respecting both protocol limits."""
    batch, total = [], 0
    for addr, size in spans:
        if batch and (len(batch) == MAX_SPANS or total + size > MAX_READ):
            yield from client.read_batch(batch)
            batch, total = [], 0
        batch.append((addr, size))
        total += size
    if batch:
        yield from client.read_batch(batch)


class NamePoolReader:
    def __init__(self, client, pool):
        self.client, self.pool = client, pool
        self.blocks, self.pages, self.entries = {}, {}, {}
        self.update_cursor()

    def update_cursor(self):
        self.current, self.cursor = FNAME.unpack(self.client.read_mem(self.pool + 8, 8))
        if self.current >= 8192 or self.cursor > 2 * PAGE:
            raise LayoutError("invalid FNamePool cursor")

    def _bytes(self, block, offset, length, live=False):
        if block >= 8192 or offset + length > 2 * PAGE:
            raise LayoutError("invalid FNameEntry offset")
        if block > self.current or (block == self.current and offset + length > self.cursor):
            self.update_cursor()
        end = self.cursor if block == self.current else 2 * PAGE
        if block > self.current or offset + length > end:
            raise LayoutError("FNameEntry beyond allocation cursor")
        if live or block not in self.blocks:
            addr, = struct.unpack("<Q", self.client.read_mem(self.pool + 0x10 + block * 8, 8))
            if not 0 < addr < 1 << 63:
                raise LayoutError("invalid FName block")
            self.blocks[block] = addr
        if live:
            return self.client.read_mem(self.blocks[block] + offset, length)
        result = bytearray()
        while length:
            page_no, pos = divmod(offset, PAGE)
            key = (block, page_no)
            n = min(length, PAGE - pos)
            page = self.pages.get(key, b"")
            if pos + n > len(page):
                # Freeze only published bytes. The active allocator page can grow between calls.
                available = min(PAGE, end - page_no * PAGE)
                page = self.client.read_mem(self.blocks[block] + page_no * PAGE, available)
                self.pages[key] = page
            result.extend(page[pos:pos + n])
            offset += n
            length -= n
        return bytes(result)

    def decode(self, comparison, number=0, *, live=False):
        if live or comparison not in self.entries:
            block, units = divmod(comparison, PAGE)
            offset = units * 2
            header, = struct.unpack("<H", self._bytes(block, offset, 2, live))
            length, wide = header >> 6, header & 1
            if not length:
                raise LayoutError("empty FNameEntry")
            raw = self._bytes(block, offset + 2, length * (1 + wide), live)
            self.entries[comparison] = raw.decode("utf-16-le" if wide else "latin-1")
        name = self.entries[comparison]
        return f"{name}_{number - 1}" if number else name

    def fname(self, data, offset=0):
        return self.decode(*FNAME.unpack_from(data, offset))


@dataclass(frozen=True, slots=True)
class ObjectHead:
    vtable: int
    flags: int
    index: int
    cls: int
    comparison: int
    number: int
    outer: int


class ObjectReader:
    def __init__(self, client, names, objects, item_size=ITEM_SIZE, packed=False):
        if (item_size, packed) not in {(24, False), (16, True), (32, False), (40, False)}:
            raise LayoutError("unsupported FUObjectItem layout")
        self.item_size, self.packed = item_size, packed
        self.client, self.names = client, names
        self.objects = objects
        self.refresh()

    def refresh(self):
        table, _, maximum, self.count, capacity, chunks = struct.unpack("<QQ4i", self.client.read_mem(self.objects, 32))
        if not (table and 1 <= chunks <= capacity <= 0x7FFF and maximum == capacity * PAGE
                and 0 <= self.count <= chunks * PAGE):
            raise LayoutError("invalid GUObjectArray header")
        self.table = struct.unpack(f"<{chunks}Q", self.client.read_mem(table, chunks * 8))
        self.chunks, self.headers = {}, {}
        self.by_leaf = {}
        self.lookup_walk = self.walk()

    def chunk(self, n):
        if n not in self.chunks:
            length = min(PAGE, self.count - n * PAGE)
            self.chunks[n] = self.client.read_mem(self.table[n], length * self.item_size)
        return self.chunks[n]

    def pointer(self, data, offset):
        if self.packed:
            low, flags = struct.unpack_from("<II", data, offset)
            return ((flags & 0x3FFF) << 35) | (low << 3)
        return struct.unpack_from("<Q", data, offset)[0]

    def slot(self, index):
        if not 0 <= index < self.count:
            raise LayoutError("object index out of range")
        n, i = divmod(index, PAGE)
        raw = self.client.read_mem(self.table[n] + i * self.item_size, self.item_size)
        serial, = struct.unpack_from("<i", raw, 12 if self.packed else 16)
        return self.pointer(raw, 0), serial

    def header(self, addr, live=False):
        if not addr or addr & 7:
            raise LayoutError("invalid UObject address")
        if live or addr not in self.headers:
            head = ObjectHead(*UOBJECT.unpack(self.client.read_mem(addr, UOBJECT.size)))
            if not head.cls or not 0 <= head.index < self.count:
                raise LayoutError("invalid UObject header")
            self.headers[addr] = head
        return self.headers[addr]

    def checked(self, addr):
        head = self.header(addr, live=True)
        ptr, serial = self.slot(head.index)
        if ptr != addr:
            raise LayoutError("object slot was replaced")
        return head, serial

    def walk(self):
        """Sparse slots retain their real InternalIndex, including across chunk boundaries."""
        for n in range((self.count + PAGE - 1) // PAGE):
            data = self.chunk(n)
            count = min(PAGE, self.count - n * PAGE)
            for start in range(0, count, MAX_SPANS):
                slots = []
                for i in range(start, min(start + MAX_SPANS, count)):
                    addr = self.pointer(data, i * self.item_size)
                    if addr and not addr & 7:
                        slots.append((n * PAGE + i, addr))
                missing = [addr for _, addr in slots if addr not in self.headers]
                if missing:
                    for addr, raw in zip(missing, self.client.read_batch([(a, UOBJECT.size) for a in missing])):
                        if raw is not None:
                            self.headers[addr] = ObjectHead(*UOBJECT.unpack(raw))
                for i, addr in slots:
                    head = self.headers.get(addr)
                    if head and head.index == i and head.cls:
                        yield addr, head

    def name(self, addr):
        head = self.header(addr)
        return self.names.decode(head.comparison, head.number)

    def live_path(self, addr):
        return self.path(addr, live=True)[0]

    def path(self, addr, *, live=False):
        chain, seen = [], set()
        while addr:
            if addr in seen or len(chain) == 128:
                raise LayoutError("cyclic or oversized outer chain")
            seen.add(addr)
            head = self.header(addr, live=live)
            chain.append(self.names.decode(head.comparison, head.number, live=live))
            addr = head.outer
        chain.reverse()
        # UE inserts ':' between a top-level asset and its first subobject.
        path = ".".join(chain[:2])
        if len(chain) > 2:
            path += ":" + ".".join(chain[2:])
        return path, chain[:-1]

    def reference(self, addr):
        if not addr:
            return None
        head, _ = self.checked(addr)
        return {"addr": hex(addr), "class": self.name(head.cls), "path": self.path(addr)[0]}

    def by_path(self, path):
        leaf = re.split(r"[.:]", path)[-1].casefold()
        wanted = path.casefold()

        def matches(addr):
            try:
                return self.path(addr)[0].casefold() == wanted
            except (LayoutError, UnicodeError, UnreadableError):
                return False

        for addr in self.by_leaf.get(leaf, ()):
            if matches(addr):
                return addr
        # Continue the same table walk across path lookups, including unresolved soft references.
        for addr, head in self.lookup_walk:
            try:
                key = self.names.decode(head.comparison, head.number).casefold()
            except (LayoutError, UnicodeError, UnreadableError):
                continue
            self.by_leaf.setdefault(key, []).append(addr)
            if key == leaf and matches(addr):
                return addr
        return None


@dataclass(frozen=True, slots=True)
class StructHead:
    super: int
    children: int
    properties: int
    size: int
    alignment: int


@dataclass(slots=True)
class Property:
    addr: int
    name: str
    kind: str
    next: int
    dim: int
    size: int
    flags: int
    offset: int
    field_class: int
    owner: int
    field_flags: int
    rep_index: int
    extra: dict
    payload_offset: int = 0x70


PAYLOAD = {
    "ObjectProperty": ("property_class",), "ClassProperty": ("property_class", "meta_class"),
    "WeakObjectProperty": ("property_class",), "SoftObjectProperty": ("property_class",),
    "SoftClassProperty": ("property_class", "meta_class"), "LazyObjectProperty": ("property_class",),
    "InterfaceProperty": ("property_class",), "StructProperty": ("struct",), "ArrayProperty": ("inner",),
    "MapProperty": ("key", "value"), "SetProperty": ("element",), "ByteProperty": ("enum",),
    "EnumProperty": ("underlying", "enum"), "OptionalProperty": ("value",),
}
SHIFTABLE = {"ArrayProperty", "SetProperty", "MapProperty", "EnumProperty", "OptionalProperty"}
CHILD_FIELDS = {"inner", "key", "value", "element", "underlying"}


def field_pointer(ptr):
    return 0 < ptr < 1 << 63 and not ptr & 7


class ClassReader:
    def __init__(self, client, objects, globals_=None):
        self.client, self.objects = client, objects
        self.offsets = {}
        for kind, key in (("ArrayProperty", "innerOffset"), ("StructProperty", "structOffset")):
            offset = (globals_ or {}).get(key, 0)
            if offset:
                if offset not in range(0x48, 0xC0, 8):
                    raise LayoutError(f"invalid reflected {key}")
                self.offsets[kind] = offset
        self.structs, self.fields, self.kinds, self.chains = {}, {}, {}, {}

    def cache_struct(self, addr, data):
        head = StructHead(*struct.unpack("<QQQii", data))
        if head.size < 0 or head.alignment < 0 or (head.super and not field_pointer(head.super)):
            raise LayoutError("invalid UStruct layout")
        self.structs[addr] = head

    def struct(self, addr):
        if addr not in self.structs:
            if not field_pointer(addr):
                raise LayoutError("invalid UStruct address")
            self.cache_struct(addr, self.client.read_mem(addr + 0x40, 32))
        return self.structs[addr]

    def lineage(self, addr):
        seen = set()
        while addr:
            if addr in seen or len(seen) >= 128:
                raise LayoutError("cyclic or oversized UStruct hierarchy")
            seen.add(addr)
            yield addr
            addr = self.struct(addr).super

    def field_header(self, addr, data, tolerant=False):
        cls, owner, nxt = struct.unpack_from("<QQQ", data, 8)
        field_flags, = struct.unpack_from("<I", data, 0x28)
        dim, size, flags, rep_index = struct.unpack_from("<iiQH", data, 0x30)
        offset, = struct.unpack_from("<i", data, 0x44)
        if dim < 1 or size < 1 or offset < 0:
            raise LayoutError("invalid FProperty dimensions")
        name = self.objects.names.fname(data, 0x20)
        try:
            if not field_pointer(cls):
                raise LayoutError("invalid FFieldClass address")
            if cls not in self.kinds:
                self.kinds[cls] = self.objects.names.fname(self.client.read_mem(cls, 8))
            kind = self.kinds[cls]
        except (LayoutError, UnreadableError, UnicodeError):
            if not tolerant:
                raise
            kind = "Unknown"
        # Validate container payloads before following them. Some builds shift Inner by eight bytes.
        return Property(addr, name, kind, nxt, dim, size, flags, offset, cls, owner, field_flags, rep_index,
                        {}, self.offsets.get(kind, 0x70))

    def field_payload(self, p, raw=None):
        if p.kind == "BoolProperty":
            keys = ("field_size", "byte_offset", "byte_mask", "field_mask")
            fmt = "<4B"
        elif keys := PAYLOAD.get(p.kind):
            fmt = f"<{len(keys)}Q"
        else:
            return {}
        if raw is None:
            raw = self.client.read_mem(p.addr + p.payload_offset, struct.calcsize(fmt))
        return dict(zip(keys, struct.unpack_from(fmt, raw)))

    def valid_payload(self, p, fields=None):
        """Validate one level only. A child may point back to its parent in damaged metadata."""
        try:
            for key in PAYLOAD[p.kind]:
                ptr = p.extra.get(key, 0)
                if not field_pointer(ptr) or ptr == p.addr:
                    return False
                if key == "enum":
                    if "Enum" not in self.chain_names(self.objects.header(ptr).cls):
                        return False
                    self.objects.name(ptr)
                else:
                    child = (self.fields if fields is None else fields).get(ptr)
                    if child is None and fields is None:
                        child = self.field_header(ptr, self.client.read_mem(ptr, 0x48))
                    if child is None or not child.kind.endswith("Property"):
                        return False
            return True
        except (LayoutError, UnreadableError, UnicodeError):
            return False

    def field(self, addr):
        if addr not in self.fields:
            if not field_pointer(addr):
                raise LayoutError("invalid FProperty address")
            p = self.field_header(addr, self.client.read_mem(addr, 0x48))
            try:
                p.extra = self.field_payload(p)
            except UnreadableError:
                if p.kind not in SHIFTABLE:
                    raise
            if p.kind in SHIFTABLE and not self.valid_payload(p):
                p.payload_offset = 0x78
                p.extra = self.field_payload(p)
                if not self.valid_payload(p):
                    raise LayoutError(f"invalid {p.kind} payload")
            self.fields[addr] = p
        return self.fields[addr]

    def chain_names(self, addr):
        if addr not in self.chains:
            self.chains[addr] = [self.objects.name(p) for p in self.lineage(addr)]
        return self.chains[addr]

    def properties(self, addr, inherited=True):
        for owner in self.lineage(addr):
            at, seen = self.struct(owner).properties, set()
            while at:
                if at in seen or len(seen) >= 8192:
                    raise LayoutError("cyclic or oversized property list")
                seen.add(at)
                prop = self.field(at)
                yield owner, prop
                at = prop.next
            if not inherited:
                break

    def describe_field(self, owner, p):
        result = dict(name=p.name, type=p.kind, owner=self.objects.name(owner), address=hex(p.addr),
                      offset=p.offset, element_size=p.size, array_dim=p.dim, flags=hex(p.flags),
                      field_class=hex(p.field_class), tagged_owner=hex(p.owner), field_flags=hex(p.field_flags),
                      rep_index=p.rep_index)
        if p.kind == "BoolProperty":
            result.update(p.extra)
        else:
            for key, ptr in p.extra.items():
                result[key] = hex(ptr) if ptr else None
                if ptr:
                    if key in CHILD_FIELDS:
                        result[key + "_type"] = self.field(ptr).kind
                    else:
                        result[key + "_name"] = self.objects.name(ptr)
        return result


# Scalar and math structures store components inline in shipping builds.
SCALARS = {
    "Int8Property": "b", "Int16Property": "h", "IntProperty": "i", "Int32Property": "i",
    "Int64Property": "q", "ByteProperty": "B", "UInt8Property": "B", "UInt16Property": "H",
    "UInt32Property": "I", "UInt64Property": "Q", "FloatProperty": "f", "DoubleProperty": "d",
}
COMPONENTS = {
    "Vector": ("x", "y", "z"), "Vector2D": ("x", "y"), "Rotator": ("pitch", "yaw", "roll"),
    "Quat": ("x", "y", "z", "w"), "LinearColor": ("r", "g", "b", "a"), "Color": ("b", "g", "r", "a"),
}


def finite(value):
    return str(value) if isinstance(value, float) and not math.isfinite(value) else value


def array_header(raw):
    ptr, n, capacity = TARRAY.unpack_from(raw)
    if n < 0 or n > capacity or (n and not ptr):
        raise LayoutError("invalid TArray header")
    return ptr, n


class PropertyDecoder:
    def __init__(self, classes, max_depth=2, max_array_items=32):
        self.classes, self.objects = classes, classes.objects
        self.client = classes.client
        self.depth, self.items = max_depth, max_array_items
        self.remaining = 65536  # Bound expansion across all fields of one inspection.

    def string(self, raw):
        ptr, n = array_header(raw)
        if not n:
            return ""
        if n * 2 > MAX_READ:
            raise LayoutError("oversized FString")
        data = self.client.read_mem(ptr, n * 2)
        if data[-2:] != b"\0\0":
            raise LayoutError("unterminated FString")
        return data[:-2].decode("utf-16-le")

    def weak(self, raw):
        index, serial = struct.unpack_from("<ii", raw)
        if serial <= 0 or not 0 <= index < self.objects.count:
            return None
        obj, current = self.objects.slot(index)
        if not obj or current != serial:
            return None
        value = self.objects.reference(obj)
        return value if self.objects.slot(index) == (obj, serial) else None

    def soft(self, raw):
        value = self.weak(raw)
        if value:
            return value
        names = self.objects.names
        package, asset = names.fname(raw, 8), names.fname(raw, 16)
        if package == "None":
            return None
        sub = self.string(raw[24:])
        path = package + ("." + asset if asset != "None" else "") + (":" + sub if sub else "")
        obj = self.objects.by_path(path)
        if obj:
            return self.objects.reference(obj)
        return {"addr": None, "class": None, "path": path}

    def compact(self, name, raw):
        if name == "Guid" and len(raw) == 16:
            digits = "".join(f"{word:08x}" for word in struct.unpack("<4I", raw))
            return str(uuid.UUID(hex=digits))
        keys = COMPONENTS.get(name)
        if keys is None:
            return None
        code = "B" if name == "Color" else {4: "f", 8: "d"}.get(len(raw) // len(keys))
        if code is None or struct.calcsize("<" + code) * len(keys) != len(raw):
            raise LayoutError(f"invalid {name} size")
        return dict(zip(keys, map(finite, struct.unpack("<" + code * len(keys), raw))))

    def one(self, p, raw, depth, trail=()):
        if self.remaining <= 0:
            raise LayoutError("property expansion limit reached")
        self.remaining -= 1
        kind = p.kind
        if kind in SCALARS:
            return finite(struct.unpack_from("<" + SCALARS[kind], raw)[0])
        if kind == "BoolProperty":
            return bool(raw[p.extra["byte_offset"]] & p.extra["byte_mask"])
        if kind == "NameProperty":
            return self.objects.names.fname(raw)
        if kind == "StrProperty":
            return self.string(raw)
        if kind in {"ObjectProperty", "ClassProperty", "InterfaceProperty", "ObjectPtrProperty"}:
            return self.objects.reference(struct.unpack_from("<Q", raw)[0])
        if kind in {"WeakObjectProperty", "LazyObjectProperty"}:
            return self.weak(raw)
        if kind in {"SoftObjectProperty", "SoftClassProperty"}:
            return self.soft(raw)
        if kind == "StructProperty":
            addr = p.extra["struct"]
            name = self.objects.name(addr)
            value = self.compact(name, raw)
            if value is not None:
                return value
            if depth >= self.depth:
                return {"struct": name, "truncated": True}
            return self.values(addr, 0, buffer=raw, depth=depth + 1)
        if p.addr in trail or len(trail) >= 32:
            raise LayoutError("cyclic property metadata")
        if kind == "EnumProperty":
            return self.one(self.classes.field(p.extra["underlying"]), raw, depth, (*trail, p.addr))
        if kind == "ArrayProperty":
            ptr, n = array_header(raw)
            inner = self.classes.field(p.extra["inner"])
            count = min(n, self.items, self.remaining, MAX_READ // inner.size)
            data = memoryview(self.client.read_mem(ptr, count * inner.size)) if count else b""
            items = [self.one(inner, data[i * inner.size:(i + 1) * inner.size], depth, (*trail, p.addr))
                     for i in range(count)]
            return {"count": n, "items": items, "truncated": count < n}
        return {"type": kind, "error": "unsupported_property"}

    def values(self, cls, base, pattern=None, inherited=True, buffer=None, depth=0):
        result, pending = {}, []
        total = 0
        extent = self.classes.struct(cls).size
        if buffer is not None:
            extent = min(extent, len(buffer))

        def decode(p, data):
            try:
                if data is None:
                    raise LayoutError("unreadable")
                if p.dim == 1:
                    value = self.one(p, data, depth)
                else:
                    items = [self.one(p, data[i:i + p.size], depth) for i in range(0, len(data), p.size)]
                    value = dict(count=p.dim, items=items, truncated=len(items) < p.dim)
                result[p.name] = value
            except (LayoutError, UnreadableError, UnicodeError, struct.error, IndexError) as exc:
                result[p.name] = {"error": str(exc)}

        def flush():
            spans = [(base + p.offset, n) for p, n in pending]
            for (p, _), data in zip(pending, self.client.read_batch(spans)):
                decode(p, data)
            pending.clear()

        for _, p in self.classes.properties(cls, inherited):
            if pattern and not pattern.search(p.name):
                continue
            if p.name in result:
                continue
            result[p.name] = None
            n = p.size * (1 if p.dim == 1 else min(p.dim, self.items))
            if p.offset + p.size * p.dim > extent or n > MAX_READ:
                result[p.name] = {"error": "property outside struct or read limit"}
            elif not n:
                decode(p, b"")
            elif buffer is not None:
                decode(p, buffer[p.offset:p.offset + n])
            else:
                if len(pending) == MAX_SPANS or total + n > MAX_READ:
                    flush()
                    total = 0
                pending.append((p, n))
                total += n
        if pending:
            flush()
        return result


class UEReader:
    def __init__(self, client):
        self.client = client
        self.identity = None

    def prepare(self, refresh=False):
        ping = self.client.ping()
        identity = ping["pid"], ping["generation"]
        if identity != self.identity or refresh:
            self.identity = None
            globals_ = self.client.ue_globals(refresh=refresh)
            if not globals_["ok"]:
                raise PipeError(globals_.get("error", "UE globals unavailable"))
            self.names = NamePoolReader(self.client, parse_address(globals_["gNames"]))
            self.objects = ObjectReader(self.client, self.names, parse_address(globals_["gObjects"]),
                                        globals_.get("itemSize", ITEM_SIZE), globals_.get("itemPacked", False))
            self.classes = ClassReader(self.client, self.objects, globals_)
            self.identity = identity

    def describe(self, addr, head):
        path, outers = self.objects.path(addr)
        classes = self.classes.chain_names(head.cls)
        return dict(address=hex(addr), index=head.index, name=self.names.decode(head.comparison, head.number),
                    class_name=classes[0], class_address=hex(head.cls), outer_chain=outers,
                    full_path=path, super_chain=classes[1:])

    def find_objects(self, class_name=None, include_subclasses=True, name_regex=None, path_regex=None,
                     package_filter=None, refresh=False, offset=0, limit=50):
        if offset < 0 or limit < 1:
            raise ValueError("offset must be nonnegative and limit positive")
        name_re = re.compile(name_regex, re.I) if name_regex else None
        path_re = re.compile(path_regex, re.I) if path_regex else None
        self.prepare(refresh)
        matches, skipped = [], 0
        for addr, head in self.objects.walk():
            try:
                if name_re and not name_re.search(self.names.decode(head.comparison, head.number)):
                    continue
                if class_name:
                    names = self.classes.chain_names(head.cls) if include_subclasses else [self.objects.name(head.cls)]
                    if not any(n.casefold() == class_name.casefold() for n in names):
                        continue
                info = self.describe(addr, head)
            except (LayoutError, UnreadableError, UnicodeError):
                continue  # Slot was collected, replaced or is unreadable in this snapshot.
            if path_re and not path_re.search(info["full_path"]):
                continue
            package = info["outer_chain"][0] if info["outer_chain"] else info["name"]
            if package_filter and package_filter.casefold() not in package.casefold():
                continue
            if skipped < offset:
                skipped += 1
            elif len(matches) == limit:
                return dict(objects=matches, count=limit, next_offset=offset + limit)
            else:
                matches.append(info)
        return dict(objects=matches, count=len(matches), next_offset=None)

    def resolve_object(self, address=None, path=None):
        if (address is None) == (path is None):
            raise ValueError("supply one of address or path")
        self.prepare()
        if path is not None:
            wanted = path.casefold()
            for attempt in range(2):
                if attempt:
                    # Rebuild the slot snapshot and both lookup caches once. The
                    # original path may now occupy a previously empty slot.
                    self.objects.refresh()
                addr = self.objects.by_path(path)
                if not addr:
                    continue
                try:
                    head, serial = self.objects.checked(addr)
                    if (self.objects.live_path(addr).casefold() == wanted
                            and self.objects.checked(addr) == (head, serial)):
                        return addr, head, serial
                except (LayoutError, UnreadableError, UnicodeError):
                    pass
            raise LayoutError("object not found")
        addr = parse_address(address)
        if not addr:
            raise LayoutError("object not found")
        head, serial = self.objects.checked(addr)
        return addr, head, serial

    def inspect_object(self, address=None, path=None, property_filter=None, max_depth=2,
                       max_array_items=32, include_inherited=True):
        if not 0 <= max_depth <= 16 or not 0 <= max_array_items <= 65536:
            raise ValueError("invalid reflection limits")
        pattern = re.compile(property_filter, re.I) if property_filter else None
        addr, head, serial = self.resolve_object(address, path)
        info = self.describe(addr, head)
        decoder = PropertyDecoder(self.classes, max_depth, max_array_items)
        info["properties"] = decoder.values(head.cls, addr, pattern, include_inherited)
        if self.objects.checked(addr) != (head, serial):
            raise LayoutError("object changed during inspection")
        return info

    def inspect_class(self, name=None, address=None, include_inherited=True):
        if (address is None) == (name is None):
            raise ValueError("supply one of name or address")
        self.prepare()

        def is_struct(head):
            return any(n in {"Class", "ScriptStruct"} for n in self.classes.chain_names(head.cls))

        if address is not None:
            addr = parse_address(address)
        elif "/" in name:
            addr = self.objects.by_path(name)
        else:
            addr = None
            for candidate, head in self.objects.walk():
                try:
                    match = self.objects.name(candidate).casefold() == name.casefold() and is_struct(head)
                except (LayoutError, UnreadableError, UnicodeError):
                    continue
                if match:
                    if addr is not None:
                        raise ValueError("ambiguous class name, supply its full path or address")
                    addr = candidate
        if not addr:
            raise LayoutError("class not found")
        head, _ = self.objects.checked(addr)
        if not is_struct(head):
            raise LayoutError("expected a UClass or UScriptStruct")
        layout = self.classes.struct(addr)
        return dict(address=hex(addr), name=self.objects.name(addr), full_path=self.objects.path(addr)[0],
                    super_chain=self.classes.chain_names(addr)[1:], properties_size=layout.size,
                    super_struct=hex(layout.super), children=hex(layout.children), child_properties=hex(layout.properties),
                    min_alignment=layout.alignment, properties=[
                        self.classes.describe_field(owner, p)
                        for owner, p in self.classes.properties(addr, include_inherited)])
