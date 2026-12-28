"""Export a Neverness to Everness UTexture2D subresource as a PNG."""

import io
from pathlib import Path
import struct

from .export_common import EXPORTS, SYNC_MODE, asset, filename, output_file, read_pointer
from .ue_reader import LayoutError


# Pillow's DX10 reader accepts the concrete BC1-3 UNORM codes. sRGB variants
# use the same block encoding and retain their original channel bytes in the PNG.
BC_FORMATS = {70: 71, 71: 71, 72: 71, 73: 74, 74: 74, 75: 74,
              76: 77, 77: 77, 78: 77, 79: 80, 80: 80, 82: 83, 83: 83, 84: 84,
              94: 95, 95: 95, 96: 96, 97: 98, 98: 98, 99: 99}
RAW_FORMATS = {27: ("RGBA", "RGBA"), 28: ("RGBA", "RGBA"), 29: ("RGBA", "RGBA"),
               87: ("RGBA", "BGRA"), 90: ("RGBA", "BGRA"), 91: ("RGBA", "BGRA"),
               88: ("RGB", "BGRX"), 92: ("RGB", "BGRX"), 93: ("RGB", "BGRX")}
BPP = {**dict.fromkeys(RAW_FORMATS, 4), 61: 1, 56: 2, 49: 2, 10: 8, 2: 16}


def make_dds(width, height, fmt, data):
    # DDS_HEADER with DDSD_LINEARSIZE, DDS_PIXELFORMAT with DDPF_FOURCC,
    # DDSCAPS_TEXTURE, and a single TEXTURE2D in DDS_HEADER_DXT10.
    return (b"DDS " + struct.pack("<7I44x", 124, 0x81007, height, width, len(data), 0, 1)
            + struct.pack("<II4s20x", 32, 4, b"DX10") + struct.pack("<I16x", 0x1000)
            + struct.pack("<5I", fmt, 3, 0, 1, 0) + data)


def decode_texture(width, height, fmt, data, *, row_size=None, num_rows=None):
    from PIL import Image

    if any(type(n) is not int or not 1 <= n <= 16384 for n in (width, height)):
        raise ValueError("invalid Texture2D dimensions")
    if fmt in BC_FORMATS:
        block_size = 8 if BC_FORMATS[fmt] in (71, 80) else 16
        pitch, rows = ((width + 3) // 4) * block_size, (height + 3) // 4
    elif fmt in BPP:
        pitch, rows = width * BPP[fmt], height
    else:
        raise ValueError(f"unsupported DXGI texture format {fmt}")
    if (len(data) != pitch * rows or row_size not in (None, pitch) or num_rows not in (None, rows)):
        raise ValueError("texture size or row layout disagrees with DXGI format")
    size = width, height
    if fmt in BC_FORMATS:
        with Image.open(io.BytesIO(make_dds(width, height, BC_FORMATS[fmt], data))) as image:
            return image.copy()
    if fmt in RAW_FORMATS:
        mode, raw = RAW_FORMATS[fmt]
        return Image.frombytes(mode, size, data, "raw", raw)
    if fmt == 61:  # R8_UNORM
        return Image.frombytes("L", size, data)
    if fmt == 56:  # R16_UNORM, lossless 16-bit grayscale
        return Image.frombytes("I;16", size, data, "raw", "I;16")

    import numpy as np

    if fmt == 49:  # R8G8_UNORM
        rg = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 2)
        rgb = np.zeros((height, width, 3), dtype=np.uint8)
        rgb[:, :, :2] = rg
        return Image.fromarray(rgb)
    rgba = np.frombuffer(data, dtype="<f2" if fmt == 10 else "<f4").reshape(height, width, 4).astype(np.float32)
    np.nan_to_num(rgba, copy=False)
    np.clip(rgba, 0, 1, out=rgba)
    rgba[..., :3] **= 1 / 2.2
    return Image.fromarray(np.rint(rgba * 255).astype(np.uint8))


def texture_resource(client, addr):
    private = read_pointer(client, addr + 0x128, "FTexture2DResource")
    rhi = read_pointer(client, private + 0x10, "FD3D12Texture")
    wrapper = read_pointer(client, rhi + 0xD0, "FD3D12Resource")
    dimension, = struct.unpack("<I", client.read_mem(wrapper + 0x58, 4))
    if dimension != 3:
        raise LayoutError(f"expected a Texture2D resource descriptor, got dimension {dimension}")
    return read_pointer(client, wrapper + 0x20, "ID3D12Resource")


def export_texture(reader, address=None, path=None, out_path=None, mip=0, slice=0):
    """Best-effort readback requires a quiescent resident texture and no outstanding producer work."""
    with asset(reader, "Texture2D", address, path) as (snapshot, info):
        addr = snapshot.addr
        flags = reader.inspect_object(
            address=addr, property_filter="^(bHasStreamingUpdatePending|bAsyncResourceReleaseHasBeenStarted)$"
        )["properties"]
        if any(value is True for value in flags.values()):
            raise LayoutError("texture streaming or release in progress")
        snapshot.verify(reader)
        resource = texture_resource(reader.client, addr)
        head, data = reader.client.read_d3d12_texture(resource, mip=mip, slice=slice)
        if texture_resource(reader.client, addr) != resource:
            raise LayoutError("texture resource changed during readback")
    # A block-compressed footprint can be rounded up to a whole block at small mips.
    width, height = head.get("mipWidth", head["width"]), head.get("mipHeight", head["height"])
    image = decode_texture(width, height, head["format"], data, row_size=head["rowSize"], num_rows=head["numRows"])
    target = Path(out_path) if out_path is not None else EXPORTS / (filename(info["name"]) + ".png")
    with image, output_file(target) as stream:
        image.save(stream, "PNG")
    return dict(path=str(target.resolve()), object=info["full_path"], width=width, height=height,
                format=head["format"], mip=mip, slice=slice, sync_mode=SYNC_MODE)
