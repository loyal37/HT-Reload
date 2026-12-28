"""Static mesh writers. Mesh arrays use Unreal coordinates and render-vertex indices."""

from contextlib import contextmanager
from dataclasses import dataclass
import struct

import numpy as np


@dataclass
class Material:
    name: str
    interface: dict | None


@dataclass
class Section:
    material: int
    first_index: int
    num_faces: int


@dataclass
class Mesh:
    name: str
    lod: int
    positions: np.ndarray
    normals: np.ndarray
    tangents: np.ndarray  # TangentX.xyz and TangentZ.w (binormal sign)
    uvs: list[np.ndarray]
    colors: np.ndarray | None  # RGBA8
    indices: np.ndarray  # Section ranges packed consecutively
    sections: list[Section]
    materials: list[Material]


def write_psk(stream, mesh):
    def header(name, size, count, flags=0):
        stream.write(struct.pack("<20s3i", name.encode("ascii"), flags, size, count))

    def array(name, data):
        header(name, data.dtype.itemsize * (data.shape[1] if data.ndim == 2 else 1), len(data))
        stream.write(np.ascontiguousarray(data))

    def mirror(vectors):
        result = vectors.astype("<f4", copy=True)
        result[:, 1] *= -1
        return result

    header("ACTRHEAD", 0, 0, 1999801)
    array("PNTS0000", mirror(mesh.positions))

    # A point shared across material boundaries needs one wedge per material.
    # Keep normals indexed by point and UVs/colors indexed by wedge.
    face_slots = np.repeat([s.material for s in mesh.sections], [s.num_faces for s in mesh.sections])
    if face_slots.size and face_slots.max() > 255:
        raise ValueError("ActorX face material indices must fit in one byte")
    keys = (mesh.indices.astype(np.uint64) << 8) | np.repeat(face_slots, 3).astype(np.uint64)
    used = np.zeros(len(mesh.positions), dtype=bool)
    used[mesh.indices] = True
    if not used.all():
        # Retain UVs and colors for render vertices outside all section ranges.
        keys = np.concatenate((keys, np.flatnonzero(~used).astype(np.uint64) << 8))
    unique, wedge_indices = np.unique(keys, return_inverse=True)
    points = (unique >> 8).astype(np.uint32)
    wedges = np.zeros(len(points), dtype=[("point", "<u4"), ("uv", "<f4", 2), ("material", "u1"), ("pad", "V3")])
    wedges["point"], wedges["material"] = points, unique & 255
    if mesh.uvs:
        wedges["uv"] = mesh.uvs[0][points]
    # UModel and the Blender PSK importer use VTXW0000 with a 32-bit point
    # index in both cases. FACE3200 widens triangle-to-wedge indices.
    array("VTXW0000", wedges)
    wide = len(points) > 65536
    faces = np.zeros(len(face_slots), dtype=[("wedge", "<u4" if wide else "<u2", 3), ("slot", "u1"),
                                               ("aux", "u1"), ("smooth", "<u4")])
    faces["wedge"] = wedge_indices[:len(mesh.indices)].reshape(-1, 3)[:, [1, 0, 2]]
    faces["slot"], faces["smooth"] = face_slots, 1
    array("FACE3200" if wide else "FACE0000", faces)
    header("MATT0000", 88, len(mesh.materials))
    for index, material in enumerate(mesh.materials):
        # Leave a terminator and keep the last UTF-8 character complete.
        name = material.name.encode("utf-8")[:63].decode("utf-8", "ignore").encode("utf-8")
        stream.write(struct.pack("<64s6i", name, index, 0, 0, 0, 0, 0))
    header("REFSKELT", 120, 0)
    header("RAWWEIGHTS", 12, 0)
    for i, uv in enumerate(mesh.uvs[1:]):
        array(f"EXTRAUVS{i}", uv[points].astype("<f4", copy=False))
    if mesh.colors is not None:
        array("VERTEXCOLOR", mesh.colors[points])
    array("VTXNORMS", mirror(mesh.normals))


def _string(stream, value):
    raw = value.encode("utf-8")
    stream.write(struct.pack("<i", len(raw)))
    stream.write(raw)


@contextmanager
def _sized(stream):
    pos = stream.tell()
    stream.write(bytes(4))
    yield
    end = stream.tell()
    stream.seek(pos)
    stream.write(struct.pack("<i", end - pos - 4))
    stream.seek(end)


def write_uemodel(stream, mesh):
    # UEFormat v8 (PreserveOriginalTransforms), supported by both the original
    # LOD-chunk reader and the current addon's legacy reader.
    stream.write(b"UEFORMAT")
    _string(stream, "UEMODEL")
    stream.write(bytes([8]))
    _string(stream, mesh.name)
    stream.write(b"\0")  # IsCompressed. No compression-format string follows.

    def chunk(name, count):
        _string(stream, name)
        stream.write(struct.pack("<i", count))
        return _sized(stream)

    def vectors(name, values, dtype):
        with chunk(name, len(values)):
            stream.write(np.ascontiguousarray(values, dtype=dtype))

    with chunk("LODS", 1):
        _string(stream, f"LOD{mesh.lod}")
        with _sized(stream):
            vectors("VERTICES", mesh.positions, "<f4")
            vectors("INDICES", mesh.indices, "<u4")
            vectors("NORMALS", np.column_stack((mesh.tangents[:, 3], mesh.normals)), "<f4")
            vectors("TANGENTS", mesh.tangents[:, :3], "<f4")
            with chunk("TEXCOORDS", len(mesh.uvs)):
                for channel in mesh.uvs:
                    stream.write(struct.pack("<i", len(channel)))
                    stream.write(np.ascontiguousarray(channel, dtype="<f4"))
            if mesh.colors is not None:
                with chunk("VERTEXCOLORS", 1):
                    _string(stream, "COL0")
                    stream.write(struct.pack("<i", len(mesh.colors)))
                    stream.write(np.ascontiguousarray(mesh.colors))
            with chunk("MATERIALS", len(mesh.sections)):
                for section in mesh.sections:
                    material = mesh.materials[section.material]
                    _string(stream, material.name)
                    _string(stream, material.interface["path"] if material.interface else "")
                    stream.write(struct.pack("<ii", section.first_index, section.num_faces))
