"""HT reflection snapshot to uncompressed, unversioned .usmap v3/v4."""

import json
from pathlib import Path
import struct

from . import export_common
from .pipe_client import UnreadableError
from .ue_reader import CHILD_FIELDS, PAYLOAD, SHIFTABLE, TARRAY, LayoutError, field_pointer, read_batches


HEADER = struct.Struct("<HBIBII")
MAGIC = 0x30C4
ENUM_ENTRY = struct.Struct("<IIq")
CORE_CLASSES = {
    "Texture2D", "Texture", "StaticMesh", "SkeletalMesh", "SkinnedAsset", "Skeleton", "MorphTarget",
    "SkeletalMeshLODInfo", "Material", "MaterialInstance", "MaterialInstanceConstant", "AnimSequence",
}
# EPropertyType, including the aliases used by the v3/v4 exporters.
PROPERTY_TYPES = {
    "ByteProperty": 0, "BoolProperty": 1, "IntProperty": 2, "Int32Property": 2, "FloatProperty": 3,
    "ObjectProperty": 4, "ObjectPtrProperty": 4, "ClassProperty": 4, "NameProperty": 5, "DelegateProperty": 6,
    "DoubleProperty": 7, "ArrayProperty": 8, "StructProperty": 9, "StrProperty": 10, "TextProperty": 11,
    "InterfaceProperty": 12, "MulticastDelegateProperty": 13, "MulticastInlineDelegateProperty": 13,
    "MulticastSparseDelegateProperty": 13, "WeakObjectProperty": 14, "LazyObjectProperty": 15,
    "AssetObjectProperty": 16, "SoftObjectProperty": 17, "SoftClassProperty": 17, "UInt64Property": 18,
    "UInt32Property": 19, "UInt16Property": 20, "Int64Property": 21, "Int16Property": 22, "Int8Property": 23,
    "MapProperty": 24, "SetProperty": 25, "EnumProperty": 26, "FieldPathProperty": 27,
    "OptionalProperty": 28, "Utf8StrProperty": 29, "AnsiStrProperty": 30,
}
READ_ERRORS = (LayoutError, UnicodeError, UnreadableError)


def _name(text):
    if not text or not text.isprintable():
        raise LayoutError("invalid reflected name")
    return text


def _struct_headers(reader, addresses):
    classes = reader.classes
    missing = [a for a in addresses if a not in classes.structs and field_pointer(a)]
    for addr, raw in zip(missing, read_batches(reader.client, ((a + 0x40, 32) for a in missing))):
        if raw is not None:
            try:
                classes.cache_struct(addr, raw)
            except LayoutError:
                pass  # A malformed layout stays out of the cache.


def _types(reader, warnings):
    # Classify once per metaclass, including BlueprintGeneratedClass and UserDefinedEnum.
    groups = {}
    for addr, head in reader.objects.walk():
        groups.setdefault(head.cls, []).append(addr)
    _struct_headers(reader, groups)
    structs, enums = {}, {}
    for cls, objects in groups.items():
        try:
            lineage = reader.classes.chain_names(cls)
        except READ_ERRORS:
            continue
        if "Enum" in lineage:
            target = enums
        elif "Class" in lineage or "ScriptStruct" in lineage:
            target = structs
        else:
            continue
        for addr in objects:
            try:
                target[addr] = _name(reader.objects.name(addr))
            except READ_ERRORS as exc:
                warnings.append(f"Skipping type at {addr:#x}: {exc}")
    _struct_headers(reader, structs)
    for addr in structs.keys() - reader.classes.structs.keys():
        warnings.append(f"Skipping {structs.pop(addr)}: unreadable UStruct header")
    return structs, enums


def _enums(reader, enums, warnings):
    # UField + FString CppType puts Names at 0x40. A 65536-entry allocation
    # is legal, but a completely full one cannot be represented by uint16.
    pending = []
    headers = read_batches(reader.client, ((a + 0x40, 16) for a in enums))
    for (addr, name), raw in zip(enums.items(), headers):
        if raw is None:
            warnings.append(f"Skipping enum {name}: unreadable Names header")
            continue
        ptr, count, capacity = TARRAY.unpack(raw)
        if not 0 <= count <= capacity <= 65536 or count > 65535 or (count and not field_pointer(ptr)):
            warnings.append(f"Skipping enum {name}: invalid Names array")
            continue
        pending.append((addr, name, ptr, count))
    spans = ((ptr, count * ENUM_ENTRY.size) for _, _, ptr, count in pending if count)
    payloads = read_batches(reader.client, spans)
    for addr, name, _, count in pending:
        raw = next(payloads) if count else b""
        try:
            if raw is None:
                raise LayoutError("unreadable Names data")
            entries = []
            for comparison, number, value in ENUM_ENTRY.iter_unpack(raw):
                if number > 0x7fffffff:
                    raise LayoutError("invalid FName number")
                entry = _name(reader.names.decode(comparison, number))
                entries.append((value, _name(entry.rsplit("::", 1)[-1])))
            yield addr, name, entries
        except READ_ERRORS as exc:
            warnings.append(f"Skipping enum {name}: {exc}")


def _fields(reader, structs):
    """Read linked lists breadth first. Validate container pointers after their children arrive."""
    classes = reader.classes
    fields, failed = {}, {}
    pending = {classes.structs[a].properties for a in structs}
    check = []

    def enqueue_children(p):
        for key, ptr in p.extra.items():
            if key in CHILD_FIELDS:
                pending.add(ptr)

    for _ in range(8192):
        current = sorted(a for a in pending if field_pointer(a) and a not in fields and a not in failed)
        pending.clear()
        if not current:
            # Retry only failed standard layouts. A shifted two-pointer payload
            # extends beyond the 0x80 bytes we normally need from a property.
            retry = [p for p in check if not classes.valid_payload(p, fields)]
            check.clear()
            if not retry:
                break
            spans = ((p.addr + 0x78, 8 * len(PAYLOAD[p.kind])) for p in retry)
            for p, raw in zip(retry, read_batches(reader.client, spans)):
                p.payload_offset = 0x78
                p.extra = classes.field_payload(p, raw) if raw is not None else {}
                enqueue_children(p)
            continue

        size = max(0x80, max(classes.offsets.values(), default=0) + 8)
        for addr, raw in zip(current, read_batches(reader.client, ((a, size) for a in current))):
            try:
                # A short scalar FProperty can end exactly at a page boundary.
                if raw is None:
                    raw = reader.client.read_mem(addr, 0x48)
                p = classes.field_header(addr, raw, tolerant=True)
                _name(p.name)
            except READ_ERRORS as exc:
                # An unreadable name need not hide later properties. Keep a gap
                # only if we can account for its slots and know the next link.
                nxt = dim = 0
                if raw is not None:
                    nxt, = struct.unpack_from("<Q", raw, 0x18)
                    dim, = struct.unpack_from("<i", raw, 0x30)
                    if 1 <= dim <= 65535:
                        pending.add(nxt)
                    else:
                        nxt = dim = 0
                failed[addr] = str(exc), nxt, dim
                continue
            fields[addr] = p
            pending.add(p.next)
            if p.kind in SHIFTABLE:
                check.append(p)
            if p.kind in SHIFTABLE or p.kind in {"ByteProperty", "StructProperty"}:
                try:
                    p.extra = classes.field_payload(p, raw[p.payload_offset:] or None)
                except UnreadableError:
                    pass  # Preserve the header, next pointer and schema slots.
                enqueue_children(p)
    return fields, failed


class _Writer:
    def __init__(self, reader, version, warnings):
        self.reader, self.version, self.warnings = reader, version, warnings
        self.names, self.enum_names = {}, {}
        self.records = bytearray()
        self.structs, enums = _types(reader, warnings)
        self.fields, self.failed = _fields(reader, self.structs)
        self._write_enums(enums)

    def index(self, name):
        return self.names.setdefault(name, len(self.names))

    def _write_enums(self, enums):
        self.records.extend(bytes(4))
        for addr, name, entries in _enums(self.reader, enums, self.warnings):
            self.enum_names[addr] = name
            self.records.extend(struct.pack("<iH", self.index(name), len(entries)))
            for value, entry in entries:
                if self.version == 4:
                    self.records.extend(struct.pack("<qi", value, self.index(entry)))
                else:
                    self.records.extend(struct.pack("<i", self.index(entry)))
        struct.pack_into("<I", self.records, 0, len(self.enum_names))

    def _property_data(self, p, label, summary, trail=()):
        if p.addr in trail or len(trail) >= 32:
            raise LayoutError("cyclic or oversized property metadata")
        code = PROPERTY_TYPES.get(p.kind)
        if code is None:
            self.warnings.append(f"{label}: unsupported {p.kind}, wrote Unknown (255)")
            return b"\xff"
        if p.kind in SHIFTABLE:
            if not self.reader.classes.valid_payload(p, self.fields):
                raise LayoutError(f"invalid {p.kind} payload at +0x70 and +0x78")
            # Both array layouts are common. Report unusual shifts on the other containers.
            if p.payload_offset == 0x78 and p.kind != "ArrayProperty":
                self.warnings.append(f"{label}: shifted {p.kind} payload at +0x78")
        if code == 0:
            if "enum" not in p.extra:
                raise LayoutError("unreadable byte enum pointer")
            if p.extra["enum"]:
                code = 26
        data = bytearray([code])
        if code == 9:
            name = self.structs.get(p.extra.get("struct"))
            if not name:
                raise LayoutError("invalid UScriptStruct pointer")
            data.extend(struct.pack("<i", self.index(name)))
            if summary is not None:
                summary["struct_name"] = name
        if code in (8, 24, 25, 26, 28):
            if p.kind == "ByteProperty":
                data.append(0)
            for key in PAYLOAD[p.kind]:
                if key not in CHILD_FIELDS:
                    continue
                child = self.fields.get(p.extra.get(key))
                if child is None:
                    raise LayoutError(f"invalid {key} property")
                details = {} if summary is not None else None
                data.extend(self._property_data(child, label + "." + key, details, (*trail, p.addr)))
                if summary is not None:
                    summary[key + "_type"] = child.kind
                    summary[key + "_name"] = child.name
                    summary.update({key + "_" + k: v for k, v in details.items()})
            if code == 26:
                name = self.enum_names.get(p.extra.get("enum"))
                if not name:
                    raise LayoutError("missing or malformed UEnum")
                data.extend(struct.pack("<i", self.index(name)))
                if summary is not None:
                    summary["enum_name"] = name
        return data

    def _write_struct(self, addr, name, core):
        head = self.reader.classes.structs[addr]
        parent = self.structs.get(head.super)
        if head.super and not parent:
            self.warnings.append(f"{name}: missing super at {head.super:#x}")
        props, seen = [], set()
        at, slots = head.properties, 0
        while at:
            if at in seen or len(seen) >= 8192:
                self.warnings.append(f"{name}: cyclic or oversized property list")
                break
            seen.add(at)
            p = self.fields.get(at)
            if p is None:
                error, nxt, dim = self.failed.get(at, ("invalid FProperty", 0, 0))
                self.warnings.append(f"{name}: {error} at {at:#x}")
            else:
                nxt, dim = p.next, p.dim
            if slots + dim > 65535:
                self.warnings.append(f"Skipping {name}: schema exceeds 65535 slots")
                return False
            if p and dim <= 255:
                props.append((slots, p))
            elif p:
                self.warnings.append(f"{name}.{p.name}: ArrayDim {dim} exceeds uint8, reserving slots")
            slots += dim
            at = nxt

        self.records.extend(struct.pack("<iiHH", self.index(name), self.index(parent) if parent else -1,
                                        slots, len(props)))
        details = None
        if core is not None and name in CORE_CLASSES:
            try:
                chain = self.reader.classes.chain_names(addr)[1:]
            except READ_ERRORS as exc:
                self.warnings.append(f"{name}: cannot resolve super chain: {exc}")
                chain = []
            details = []
            core[name] = dict(properties_size=head.size, super_chain=chain, properties=details)
        for idx, p in props:
            self.records.extend(struct.pack("<HBi", idx, p.dim, self.index(p.name)))
            summary = None
            if details is not None:
                summary = dict(schema_idx=idx, name=p.name, type=p.kind, offset=p.offset,
                               element_size=p.size, array_dim=p.dim)
                details.append(summary)
            label = f"{name}.{p.name}"
            try:
                self.records.extend(self._property_data(p, label, summary))
            except LayoutError as exc:
                # Append only a complete type tree, never a partial map/enum prefix.
                self.records.append(255)
                self.warnings.append(f"{label} ({p.kind}): {exc}, wrote Unknown (255)")
        return True

    def finish(self, core):
        start = len(self.records)
        self.records.extend(bytes(4))
        count = sum(self._write_struct(addr, name, core) for addr, name in self.structs.items())
        struct.pack_into("<I", self.records, start, count)
        table = bytearray(struct.pack("<I", len(self.names)))
        for name in self.names:
            raw = name.encode("utf-8")
            table.extend(struct.pack("<H", len(raw)))
            table.extend(raw)
        size = len(table) + len(self.records)
        # FArchive serializes bHasVersioning as a four-byte bool.
        header = HEADER.pack(MAGIC, self.version, 0, 0, size, size)
        return b"".join((header, table, self.records)), count


def dump_usmap(ue_reader, out_path=None, usmap_version=4, include_core_schemas=True,
               schema_json_path=None, refresh=False):
    if type(usmap_version) is not int or usmap_version not in (3, 4):
        raise ValueError("usmap_version must be 3 or 4")
    target = (Path(out_path) if out_path is not None else export_common.EXPORTS / "HT.usmap").resolve()
    schema = Path(schema_json_path).resolve() if schema_json_path is not None else None
    if target == schema:
        raise ValueError("schema_json_path and out_path must be different")
    ue_reader.prepare(refresh=refresh)
    warnings = []
    writer = _Writer(ue_reader, usmap_version, warnings)
    core = {} if include_core_schemas or schema else None
    data, count = writer.finish(core)
    result = dict(path=str(target), usmap_version=usmap_version, size_bytes=len(data), name_count=len(writer.names),
                  enum_count=len(writer.enum_names), struct_count=count, warnings=warnings)
    with export_common.output_file(target) as stream:
        stream.write(data)
        if schema:
            result["schema_json_path"] = str(schema)
            with export_common.output_file(schema) as sidecar:
                sidecar.write(json.dumps(dict(result, core_classes=core), ensure_ascii=False, indent=2).encode("utf-8"))
    if include_core_schemas:
        result["core_classes"] = core
    return result


def parse_usmap(data: bytes):
    """Strict round-trip reader for the two uncompressed layouts emitted here."""
    at = 0

    def read(fmt):
        nonlocal at
        try:
            values = struct.unpack_from("<" + fmt, data, at)
        except struct.error as exc:
            raise ValueError(f"truncated usmap at byte {at}") from exc
        at += struct.calcsize("<" + fmt)
        return values[0] if len(values) == 1 else values

    magic, version, versioned, compression, compressed, size = read("HBIBII")
    if magic != MAGIC or version not in (3, 4) or versioned or compression:
        raise ValueError("unsupported usmap header")
    if compressed != size or len(data) != at + size:
        raise ValueError("usmap body length mismatch")

    names = []
    for _ in range(read("I")):
        length = read("H")
        if at + length > len(data):
            raise ValueError("truncated name")
        names.append(data[at:at + length].decode("utf-8"))
        at += length

    def name(nullable=False):
        index = read("i")
        if nullable and index == -1:
            return None
        if not 0 <= index < len(names):
            raise ValueError("invalid usmap name index")
        return names[index]

    def property_data(depth=0):
        if depth > 32:
            raise ValueError("oversized usmap property tree")
        code = read("B")
        result = dict(ptype=code)
        if code == 9:
            result["struct_name"] = name()
        elif code in (8, 25, 28):
            result["inner"] = property_data(depth + 1)
        elif code == 24:
            result["key"] = property_data(depth + 1)
            result["value"] = property_data(depth + 1)
        elif code == 26:
            result["underlying"] = property_data(depth + 1)
            result["enum_name"] = name()
        elif code > 30 and code != 255:
            raise ValueError(f"unsupported property type {code}")
        return result

    enums, structs = [], []
    for _ in range(read("I")):
        enum_name = name()
        entries = [(read("q") if version == 4 else i, name()) for i in range(read("H"))]
        enums.append(dict(name=enum_name, entries=entries))
    for _ in range(read("I")):
        struct_name, parent = name(), name(nullable=True)
        slots, count = read("HH")
        props, end = [], 0
        for _ in range(count):
            idx, dim = read("HB")
            if not dim or idx < end or idx + dim > slots:
                raise ValueError("invalid usmap schema index or dimension")
            end = idx + dim
            props.append(dict(schema_idx=idx, array_dim=dim, name=name(), **property_data()))
        structs.append(dict(name=struct_name, super=parent, prop_count=slots,
                            serializable_prop_count=count, properties=props))
    if at != len(data):
        raise ValueError("trailing bytes in usmap")
    return dict(magic=magic, version=version, has_versioning=versioned, compression_method=compression,
                compressed_size=compressed, decompressed_size=size, names=names, enums=enums, structs=structs)
