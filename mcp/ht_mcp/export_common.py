"""Shared UObject and output-file handling for the asset exporters."""

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
import re
import struct
from tempfile import NamedTemporaryFile

from .ue_reader import LayoutError, ObjectHead


SYNC_MODE = "zero_hook_best_effort"
EXPORTS = Path(__file__).resolve().parents[2] / "exports"


def filename(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)[:120].strip(" .") or "asset"
    return "_" + name if PureWindowsPath(name).is_reserved() else name


def pointer(data, at=0, label="resource"):
    value, = struct.unpack_from("<Q", data, at)
    if not value or value & 7:
        raise LayoutError(f"null or unaligned {label} pointer")
    return value


def read_pointer(client, at, label):
    return pointer(client.read_mem(at, 8), label=label)


@dataclass(frozen=True)
class AssetSnapshot:
    identity: tuple
    addr: int
    head: ObjectHead
    serial: int
    path: str

    def verify(self, reader):
        if (reader.identity != self.identity or reader.objects.checked(self.addr) != (self.head, self.serial)
                or reader.objects.live_path(self.addr) != self.path):
            raise LayoutError(f"{self.path} changed during export")


@contextmanager
def asset(reader, expected, address, path):
    addr, head, serial = reader.resolve_object(address, path)
    info = reader.describe(addr, head)
    if expected not in (info["class_name"], *info["super_chain"]):
        raise LayoutError(f"expected {expected}, found {info['class_name']} at {info['full_path']}")
    snapshot = AssetSnapshot(reader.identity, addr, head, serial, info["full_path"])
    yield snapshot, info
    reader.prepare()
    snapshot.verify(reader)


@contextmanager
def output_file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            yield stream
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
