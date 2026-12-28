"""Read resident Neverness to Everness static mesh LODs and export ActorX or UEFormat."""

from contextlib import ExitStack
from pathlib import Path
from shutil import copy2
import struct
from tempfile import TemporaryDirectory

import numpy as np

from .export_common import EXPORTS, SYNC_MODE, AssetSnapshot, asset, filename, pointer, read_pointer
from .export_texture import export_texture
from .mesh_formats import Material, Mesh, Section, write_psk, write_uemodel
from .pipe_client import MAX_PAYLOAD, MAX_READ
from .ue_reader import LayoutError, array_header


def reflected_items(reader, addr, field):
    info = reader.inspect_object(address=addr, property_filter=f"^{field}$", max_depth=2, max_array_items=65536)
    value = info["properties"].get(field)
    if (not isinstance(value, dict) or not isinstance(value.get("items"), list) or value.get("truncated")
            or len(value["items"]) != value.get("count")
            or any(not isinstance(item, dict) or "error" in item for item in value["items"])):
        raise LayoutError(f"could not read complete {field} on {info['full_path']}")
    return value["items"]


def materials(reader, addr):
    result = []
    for i, item in enumerate(reflected_items(reader, addr, "StaticMaterials")):
        if "MaterialInterface" not in item:
            raise LayoutError(f"missing MaterialInterface in StaticMaterials[{i}]")
        ref = item["MaterialInterface"]
        if ref is not None and (not isinstance(ref, dict) or not ref.get("addr") or not ref.get("path")):
            raise LayoutError(f"invalid MaterialInterface in StaticMaterials[{i}]")
        name = item.get("MaterialSlotName")
        if name is None or name == "None" or name == "":
            name = f"MaterialSlot_{i}"
        if not isinstance(name, str):
            raise LayoutError(f"invalid MaterialSlotName in StaticMaterials[{i}]")
        result.append(Material(name, ref))
    return result


def lod_address(client, mesh, lod):
    render = read_pointer(client, mesh + 0xF0, "FStaticMeshRenderData")
    array = client.read_mem(render, 16)
    _, count = array_header(array)
    if not 0 <= lod < count:
        raise LayoutError(f"LOD {lod} outside {count} mesh LODs")
    table = pointer(array, label="LODResources")
    return read_pointer(client, table + lod * 8, "FStaticMeshLODResources")


def allocation(client, vb):
    # One FD3D12Buffer frequently occupies only part of a pooled ID3D12Resource.
    data = client.read_mem(vb + 0x20, 0x8C)
    size, stride = struct.unpack_from("<II", data)
    resource = read_pointer(client, pointer(data, 0x70, "FD3D12Resource") + 0x20, "ID3D12Resource")
    offset, = struct.unpack_from("<I", data, 0x88)
    return vb, resource, offset, size, stride


def gpu_buffer(client, before, count, element_size, label):
    vb, resource, offset, size, stride = before
    if element_size is None:  # FRawStaticIndexBuffer uses its RHI stride.
        if stride not in (2, 4):
            raise LayoutError(f"invalid index buffer stride {stride}")
        element_size = stride
    if size != count * element_size:
        raise LayoutError(f"{label} buffer has {size} bytes, expected {count * element_size}")
    data = b"".join(client.read_d3d12_buffer(resource, offset + pos, min(MAX_PAYLOAD, size - pos))
                    for pos in range(0, size, MAX_PAYLOAD))
    if allocation(client, vb) != before:
        raise LayoutError(f"{label} buffer allocation changed during readback")
    return data, element_size


def section_ranges(client, lod_data):
    heap, count, capacity = struct.unpack_from("<Qii", lod_data, 0x30)
    if not 1 <= count <= capacity or count * 32 > MAX_READ:
        raise LayoutError("invalid mesh section array")
    if heap or count > 1:
        table = pointer(lod_data, 0x30, "mesh section array")
        raw = client.read_mem(table, count * 32)
    else:
        raw = lod_data[0x10:0x30]
    return list(struct.iter_unpack("<i4I12x", raw))


def read_mesh(reader, address=None, path=None, lod=0, *, snapshots=None):
    client = reader.client
    with asset(reader, "StaticMesh", address, path) as (mesh_snapshot, info):
        addr = mesh_snapshot.addr
        slots = materials(reader, addr)
        if snapshots is not None:
            snapshots.append(mesh_snapshot)
            seen = set()
            for slot in slots:
                ref = slot.interface
                if not ref or ref["addr"] in seen:
                    continue
                seen.add(ref["addr"])
                mat, head, serial = reader.resolve_object(address=ref["addr"])
                material = AssetSnapshot(mesh_snapshot.identity, mat, head, serial, ref["path"])
                material.verify(reader)
                snapshots.append(material)
        at = lod_address(client, addr, lod)
        data = client.read_mem(at, 0x1D4)
        ranges = section_ranges(client, data)
        tangent_stride, uv_size, channels, verts = struct.unpack_from("<4I", data, 0x100)
        pos_stride, pos_count = struct.unpack_from("<2I", data, 0x148)
        index_count, = struct.unpack_from("<i", data, 0x1D0)
        if not verts or verts != pos_count or pos_stride < 12 or pos_stride % 4 or index_count <= 0:
            raise LayoutError("invalid position or index buffer metadata")
        if tangent_stride not in (8, 16) or channels > 8 or (channels and uv_size not in (4, 8)):
            raise LayoutError("invalid static mesh tangent or UV metadata")

        allocations = {}

        def stream(offset, count, stride, name):
            before = allocation(client, pointer(data, offset, name))
            allocations[name] = before
            return gpu_buffer(client, before, count, stride, name)

        raw, _ = stream(0x128, verts, pos_stride, "position")
        positions = np.ndarray((verts, 3), dtype="<f4", buffer=raw, strides=(pos_stride, 4))
        raw, _ = stream(0xB0, verts, tangent_stride, "tangent")
        packed = np.frombuffer(raw, dtype="i1" if tangent_stride == 8 else "<i2").reshape(verts, 8)
        basis = np.maximum(packed.astype(np.float32) / (127 if tangent_stride == 8 else 32767), -1)
        normals, tangents = basis[:, 4:7], basis[:, [0, 1, 2, 7]]
        uvs = []
        if channels:
            raw, _ = stream(0xC8, verts * channels, uv_size, "UV")
            coords = np.frombuffer(raw, dtype="<f2" if uv_size == 4 else "<f4").reshape(verts, channels, 2)
            uvs = [coords[:, i, :].astype("<f4", copy=False) for i in range(channels)]
        if not np.isfinite(positions).all() or any(not np.isfinite(uv).all() for uv in uvs):
            raise LayoutError("non-finite position or texture coordinate")
        colors = None
        if struct.unpack_from("<Q", data, 0x168)[0]:
            raw, _ = stream(0x168, verts, 4, "color")
            colors = np.frombuffer(raw, dtype="u1").reshape(verts, 4)[:, [2, 1, 0, 3]]
        raw, stride = stream(0x1A8, index_count, None, "index")
        indices = np.frombuffer(raw, dtype="<u2" if stride == 2 else "<u4")
        parts, sections = [], []
        cursor = 0
        for slot, first, triangles, low, high in ranges:
            if first + 3 * triangles > index_count or slot < 0:
                raise LayoutError("mesh section outside index or material range")
            if not slots and slot == 0:
                slots.append(Material("MaterialSlot_0", None))
            if slot >= len(slots):
                raise LayoutError(f"section refers to missing material slot {slot}")
            part = indices[first:first + 3 * triangles]
            if triangles and (high >= verts or int(part.min()) < low or int(part.max()) > high):
                raise LayoutError("mesh section index outside vertex range")
            parts.append(part)
            sections.append(Section(slot, cursor, triangles))
            cursor += len(part)
        if not cursor:
            raise LayoutError("LOD contains no section triangles")
        # Streaming can replace the buffer slots while retaining the LOD object.
        latest = client.read_mem(at, len(data))
        fields = ((0xB0, 8), (0xC8, 8), (0x100, 16), (0x128, 8), (0x148, 8),
                  (0x168, 8), (0x1A8, 8), (0x1D0, 4))
        if (lod_address(client, addr, lod) != at or section_ranges(client, latest) != ranges
                or any(latest[i:i + n] != data[i:i + n] for i, n in fields)):
            raise LayoutError("mesh LOD changed during readback")
        for label, before in allocations.items():
            if allocation(client, before[0]) != before:
                raise LayoutError(f"{label} buffer allocation changed during readback")
        mesh = Mesh(info["name"], lod, positions, normals, tangents, uvs, colors,
                    np.concatenate(parts), sections, slots)
    return mesh, info["full_path"]


def material_textures(reader, snapshots):
    seen_textures = set()
    for material in snapshots:
        material.verify(reader)
        if "MaterialInstance" not in reader.classes.chain_names(material.head.cls):
            continue
        for item in reflected_items(reader, material.addr, "TextureParameterValues"):
            if "ParameterValue" not in item:
                raise LayoutError(f"missing ParameterValue on {material.path}")
            texture = item["ParameterValue"]
            if texture is None:
                continue
            if not isinstance(texture, dict) or not texture.get("addr"):
                raise LayoutError(f"unreadable texture parameter on {material.path}")
            if texture["addr"] in seen_textures:
                continue
            at, head, serial = reader.resolve_object(address=texture["addr"])
            snapshot = AssetSnapshot(material.identity, at, head, serial, texture.get("path"))
            snapshot.verify(reader)
            seen_textures.add(texture["addr"])
            if "Texture2D" in reader.classes.chain_names(head.cls):
                yield snapshot, reader.objects.name(at)


def publish_files(stage, folder):
    # Keep old files available until each replacement succeeds. Restore this
    # export's earlier replacements if a later destination is locked.
    outputs = list(stage.iterdir())
    previous = stage / ".previous"
    previous.mkdir()
    with ExitStack() as rollback:
        for file in outputs:
            dest = folder / file.name
            saved = previous / file.name
            exists = dest.exists() or dest.is_symlink()
            if exists:
                if dest.is_dir():
                    raise IsADirectoryError(str(dest))
                try:
                    saved.hardlink_to(dest)
                except OSError:  # Filesystems without hard links.
                    copy2(dest, saved, follow_symlinks=False)
            file.replace(dest)
            if exists:
                rollback.callback(saved.replace, dest)
            else:
                rollback.callback(dest.unlink, missing_ok=True)
        rollback.pop_all()


def export_mesh(reader, address=None, path=None, out_dir=None, formats=("psk", "uemodel"), lod=0, export_textures=False):
    """Best-effort readback requires quiescent resident resources. No producer fence is observed."""
    writers = {"psk": write_psk, "uemodel": write_uemodel}
    if not formats or any(fmt not in writers for fmt in formats) or len(set(formats)) != len(formats):
        raise ValueError("formats must contain one or both of psk and uemodel, each once")
    snapshots = []
    mesh, object_path = read_mesh(reader, address, path, lod, snapshots=snapshots if export_textures else None)
    folder = (Path(out_dir) if out_dir is not None else EXPORTS).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    stem = filename(mesh.name) + (f"_LOD{lod}" if lod else "")
    files = {fmt: str(folder / f"{stem}.{fmt}") for fmt in formats}
    textures = []
    # Finish GPU reads and serialization before replacing an earlier export.
    with TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp)
        for fmt in formats:
            with (stage / f"{stem}.{fmt}").open("wb") as stream:
                writers[fmt](stream, mesh)
        if export_textures:
            for texture, name in material_textures(reader, snapshots[1:]):
                snapshots.append(texture)
                base = filename(name)
                file = stage / (base + ".png")
                suffix = 1
                while file.exists():
                    suffix += 1
                    file = stage / f"{base}_{suffix}.png"
                result = export_texture(reader, address=texture.addr, out_path=file)
                textures.append({**result, "path": str(folder / file.name)})
            reader.prepare()
            for snapshot in snapshots:
                snapshot.verify(reader)
        publish_files(stage, folder)
    return dict(object=object_path, lod=lod, vertices=len(mesh.positions), triangles=len(mesh.indices) // 3,
                uv_channels=len(mesh.uvs), materials=[dict(name=s.name, interface=s.interface) for s in mesh.materials],
                files=files, textures=textures, sync_mode=SYNC_MODE)
