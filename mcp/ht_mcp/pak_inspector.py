"""Read directory metadata from UE Pak v10/v11 and UE5 IoStore archives."""

from bisect import bisect_left
from functools import cmp_to_key
from itertools import groupby
import os
from pathlib import Path
import posixpath
import re
import struct


# Compare paths with Windows ordinal case folding, including non-expanding case
# mappings. cmp_to_key objects compare for equality but aren't hashable.
if os.name == "nt":
    import ctypes

    _compare = ctypes.WinDLL("kernel32", use_last_error=True).CompareStringOrdinal
    _compare.argtypes = (ctypes.c_wchar_p, ctypes.c_int, ctypes.c_wchar_p, ctypes.c_int, ctypes.c_int)
    _compare.restype = ctypes.c_int

    def _ordinal_compare(a, b):
        result = _compare(a, -1, b, -1, True)
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())
        return result - 2

    ordinal_key = cmp_to_key(_ordinal_compare)
else:
    def ordinal_key(text):
        return text.upper().encode("utf-16-be", "surrogatepass")


def ordinal_groups(items):
    # Sorting is stable, so each group keeps the original discovery order.
    def key(item):
        return ordinal_key(item[0])

    for _, group in groupby(sorted(items, key=key), key):
        yield list(group)


END = 0xFFFFFFFF
TOC_MAGIC = b"-==--==--==--==-"


class ArchiveError(ValueError):
    pass


class Section:
    """A bounded view on a buffered file. Offsets in the pak index are absolute."""

    def __init__(self, file, start, size, end):
        if start < 0 or size < 0 or start + size > end:
            raise ArchiveError("archive section outside file")
        self.file = file
        self.end = start + size
        file.seek(start)

    def read(self, size):
        if size < 0 or size > self.end - self.file.tell():
            raise ArchiveError("truncated archive section")
        data = self.file.read(size)
        if len(data) != size:
            raise ArchiveError("archive changed during inspection")
        return data

    def unpack(self, fmt):
        return struct.unpack(fmt, self.read(struct.calcsize(fmt)))

    def count(self, min_stride):
        n, = self.unpack("<i")
        if n < 0 or n * min_stride > self.end - self.file.tell():
            raise ArchiveError("invalid archive array length")
        return n

    def string(self):
        n, = self.unpack("<i")
        if not n:
            return ""
        if abs(n) > 1 << 20:
            raise ArchiveError("invalid FString length")
        width = 1 if n > 0 else 2
        raw = self.read(abs(n) * width)
        if raw[-width:] != bytes(width):
            raise ArchiveError("unterminated FString")
        return raw[:-width].decode("latin-1" if n > 0 else "utf-16-le")


def virtual(*parts):
    # Both an index root of "/" and "../../../" refer to the mounted namespace.
    path = "/".join(part.replace("\\", "/").strip("/") for part in parts)
    return posixpath.normpath("/" + path.lstrip("/"))


def read_pak(file, end):
    footer = Section(file, end - 221, 221, end).read(221)
    magic, version, offset, size = struct.unpack_from("<Iiqq", footer, 17)
    if magic != 0x5A6F12E1 or version not in (10, 11):
        raise ArchiveError("expected a UE Pak v10 or v11 footer")
    info = dict(version=version, encrypted=bool(footer[16]), files=[], warnings=[])
    if info["encrypted"]:
        return info
    index = Section(file, offset, size, end - 221)
    mount = index.string()
    entries, _seed = index.unpack("<iq")
    if entries < 0:
        raise ArchiveError("invalid pak entry count")
    info.update(mount_point=mount, entry_count=entries)
    has_hash, = index.unpack("<I")
    if has_hash:
        index.read(36)
    has_dir, = index.unpack("<I")
    if not has_dir:
        info["warnings"].append("no full directory index")
        return info
    at, length = index.unpack("<qq")
    index.read(20)
    directory = Section(file, at, length, end - 221)
    for _ in range(directory.count(8)):
        folder = directory.string()
        for _ in range(directory.count(8)):
            name = directory.string()
            directory.read(4)  # FPakEntryLocation, independent of the directory name.
            info["files"].append(virtual(mount, folder, name))
    return info


def toc_names(index, chunks):
    mount = index.string()
    dirs = [index.unpack("<4I") for _ in range(index.count(16))]
    files = [index.unpack("<3I") for _ in range(index.count(12))]
    strings = [index.string() for _ in range(index.count(4))]

    def item(table, i):
        if i >= len(table):
            raise ArchiveError("directory index reference out of range")
        return table[i]

    paths, chunk_indices, seen_dirs, seen_files = [], [], set(), set()
    stack = [(0, mount)] if dirs else []
    while stack:
        i, parent = stack.pop()
        if i in seen_dirs:
            raise ArchiveError("cycle or duplicate directory in index")
        seen_dirs.add(i)
        name, child, sibling, f = item(dirs, i)
        folder = virtual(parent, item(strings, name)) if i else virtual(parent)
        if sibling != END:
            stack.append((sibling, parent))
        if child != END:
            stack.append((child, folder))
        while f != END:
            if f in seen_files:
                raise ArchiveError("cycle or duplicate file in index")
            seen_files.add(f)
            name, f, chunk_index = item(files, f)
            if chunk_index >= chunks:
                raise ArchiveError("directory file refers to a missing chunk")
            chunk_indices.append(chunk_index)
            paths.append(virtual(folder, item(strings, name)))
    if len(seen_dirs) != len(dirs) or len(seen_files) != len(files):
        raise ArchiveError("unreachable directory index entries")
    return mount, paths, chunk_indices


def _block_table_offset(header, size, chunks):
    offset = size + chunks * (12 + 10)
    if header[16] >= 4:
        offset += 4 * struct.unpack_from("<I", header, 84)[0]
    if header[16] >= 5:
        offset += 4 * struct.unpack_from("<I", header, 96)[0]
    return offset


def read_utoc(file, end):
    header = Section(file, 0, 144, end).read(144)
    version, flags = header[16], header[80]
    if header[:16] != TOC_MAGIC or version < 3:
        raise ArchiveError("expected a UE IoStore v3+ header")
    size, chunks, blocks, stride, methods, width, _, index_size = struct.unpack_from("<8I", header, 20)
    if not 144 <= size <= end:
        raise ArchiveError("invalid IoStore header size")
    info = dict(version=version, container_flags=flags, encrypted=bool(flags & 2), files=[], warnings=[])
    if info["encrypted"]:
        return info
    if not flags & 8 or not index_size:
        info["warnings"].append("no directory index")
        return info
    if blocks and stride != 12:
        raise ArchiveError("invalid compression block stride")
    offset = _block_table_offset(header, size, chunks) + blocks * stride + methods * width
    if flags & 4:
        signature_size, = Section(file, offset, 4, end).unpack("<i")
        if signature_size < 0:
            raise ArchiveError("invalid signature size")
        offset += 4 + 2 * signature_size + 20 * blocks
    if version >= 11 and flags & 32:
        offset += chunks
    info["mount_point"], info["files"], indices = toc_names(Section(file, offset, index_size, end), chunks)
    # The HT directory index may omit Player/ from the runtime package path.
    # Use the export chunk ID directly, never a hash of the displayed filename.
    if chunks * 12 <= 64 << 20:
        ids = Section(file, size, chunks * 12, end).read(chunks * 12)
        info["package_ids"] = {}
        for path, index in zip(info["files"], indices):
            package, kind = struct.unpack_from("<Q3xB", ids, index * 12)
            if package and kind == 1:  # ExportBundleData
                info["package_ids"][path] = f"0x{package:016x}"
    return info


def inspect_archive(path):
    path = Path(path)
    reader = {".pak": read_pak, ".utoc": read_utoc}.get(path.suffix.lower())
    if reader is None:
        raise ArchiveError("expected a .pak or .utoc path")
    with path.open("rb") as file:
        info = reader(file, os.fstat(file.fileno()).st_size)
    info["path"] = str(path)
    info["file_count"] = len(info["files"])
    return info


def mod_directory(game_dir):
    root = Path(game_dir)
    if root.name.lower() == "win64" and root.parent.name.lower() == "binaries":
        root = root.parent.parent
    return root / "Content" / "Paks" / "MOD"


def discovery_info(game_dir):
    primary = mod_directory(game_dir)
    return dict(mod_dir=str(primary), discovery_root=str(primary.parent), exists=primary.parent.is_dir())


def missing_parts(parts):
    if ".utoc" in parts or ".ucas" in parts:
        return sorted({".pak", ".utoc", ".ucas"} - parts.keys())
    return []


def patch_rank(rel):
    """Mirror HTReload PatchRank. Engine base priority and mount order are unknown offline."""
    name = posixpath.basename(rel)
    if not name.lower().endswith("_p.pak"):
        return 0
    match = re.fullmatch(r".+_([0-9]{1,6})_P\.pak", name, re.IGNORECASE | re.ASCII)
    return 1 + int(match[1]) if match else 1


def _skip_directory(name):
    name = name.lower()
    return (name.startswith(".") or name.endswith((".disabled", ".off", ".bak", ".backup"))
            or name in {"backup", "backups", "disabled", "disabledmods", "backupmods",
                        "old", "official", "cache", "temp"})


def _external_candidate(name):
    lower = name.lower()
    return (not lower.startswith(("pakchunk", "global")) and "windowsclient" not in lower
            and re.fullmatch(r".+_[0-9]+_p\.pak", lower) is not None)


def _valid_external_store(directory, parts):
    """Filter possible external mods without reading the UCAS payload."""
    try:
        with (directory / parts[".pak"]).open("rb") as pak:
            end = pak.seek(0, os.SEEK_END)
            footer = Section(pak, end - 221, 221, end).read(41)
            encrypted, magic, version, offset, size = struct.unpack_from("<BIIQQ", footer, 16)
            if (encrypted or magic != 0x5A6F12E1 or version not in (10, 11)
                    or not size or offset + size > end - 221):
                return False
        data_size = (directory / parts[".ucas"]).stat().st_size
        with (directory / parts[".utoc"]).open("rb") as toc:
            end = toc.seek(0, os.SEEK_END)
            header = Section(toc, 0, 144, end).read(144)
            version = header[16]
            length, chunks, blocks, stride, methods, width, _, index, partitions = struct.unpack_from("<9I", header, 20)
            if (header[:16] != TOC_MAGIC or not 3 <= version <= 8 or length != 144 or partitions > 1
                    or not 0 < chunks * 22 <= (64 << 20) or not blocks or stride != 12):
                return False
            table = _block_table_offset(header, length, chunks)
            if table + blocks * stride + methods * width + index + chunks * (24 if version >= 7 else 33) > end:
                return False
            ids = set()
            entries = Section(toc, length, chunks * 12, end)
            for _ in range(chunks):
                package_id, kind = entries.unpack("<Q3xB")
                if kind == 1:  # EIoChunkType::ExportBundleData
                    if not package_id or package_id in ids:
                        return False
                    ids.add(package_id)
            entries = Section(toc, table, blocks * stride, end)
            for _ in range(blocks):
                packed, method = entries.unpack("<Q3xB")
                offset, size = packed & 0xFFFFFFFFFF, packed >> 40
                if not size or offset + size > data_size or method > methods:
                    return False
            return bool(ids)
    except (OSError, ArchiveError):
        return False


def bundles(directory, *, discover=False):
    """Discover across Paks only for the default scan. Explicit directories remain unrestricted."""
    parts, official = [], []
    if directory.is_dir() and not (discover and (directory.is_junction() or directory.is_symlink())):
        for folder, subdirs, names in directory.walk():
            components = folder.relative_to(directory).parts
            external = discover and (not components or components[0].lower() != "mod")
            subdirs[:] = [d for d in subdirs if not (external and _skip_directory(d))
                          and not (folder / d).is_junction() and not (folder / d).is_symlink()]
            if discover and not components:
                official = sorted(ordinal_key(n) for n in names if n.lower().endswith(".pak"))
                continue  # The Paks root holds game archives.
            for name in names:
                rel = (folder / name).relative_to(directory)
                ext = rel.suffix.lower()
                if ext in {".pak", ".utoc", ".ucas"} and not (folder / name).is_symlink():
                    key = rel.with_suffix(".pak")
                    if not external or _external_candidate(key.name):
                        parts.append((key.as_posix(), ext, rel.as_posix()))
    for group in ordinal_groups(parts):
        files = {ext: name for _, ext, name in group}
        rel = files.get(".pak") or Path(next(iter(files.values()))).with_suffix(".pak").as_posix()
        missing = missing_parts(files)
        primary = discover and rel.split("/", 1)[0].lower() == "mod"
        if discover and not primary:
            filename = ordinal_key(posixpath.basename(rel))
            i = bisect_left(official, filename)
            if missing or ".utoc" not in files or (i < len(official) and official[i] == filename):
                continue
        warnings = ["incomplete IoStore bundle, missing " + ", ".join(missing)] if missing else []
        empty = set()
        for ext, part in files.items():
            try:
                if not (directory / part).stat().st_size:
                    empty.add(ext)
                    warnings.append(f"{part}: empty file")
            except OSError as exc:
                empty.add(ext)
                warnings.append(f"{part}: {exc}")
        if discover and not primary and (empty or not _valid_external_store(directory, files)):
            continue
        item = dict(mod=rel, patch_rank=patch_rank(rel) if ".pak" in files else None, parts=files,
                    warnings=warnings, complete=not (missing or empty))
        if discover:
            # Group and sort on the full Paks-relative path before
            # stripping MOD/ for clients which already use MOD-relative names.
            if primary:
                item["mod"] = rel.split("/", 1)[1]
                item["parts"] = {ext: name.split("/", 1)[1] for ext, name in files.items()}
            item.update(path=str((directory / rel).absolute()), relPath=item["mod"], external=not primary)
        yield item


def discover_mods(game_dir):
    mods = list(bundles(mod_directory(game_dir).parent, discover=True))
    # A directory inside MOD may have the same public relative name as an
    # external directory. Distinguish these owners in conflict predictions.
    for group in ordinal_groups((m["mod"], m) for m in mods):
        if len(group) > 1:
            for _, mod in group:
                mod["mod"] = Path(mod["path"]).as_posix()
    return mods


def inspect_mod_files(game_dir, path=None, asset_filter=None, include_files=False, check_conflicts=True):
    pattern = re.compile(asset_filter, re.I) if asset_filter else None

    def selected(paths):
        return [p for p in paths if pattern is None or pattern.search(p)]

    if path is not None and not Path(path).is_dir():
        path = Path(path)
        info = inspect_archive(path)
        parts = {f.suffix.lower(): f for f in path.parent.iterdir() if ordinal_key(f.stem) == ordinal_key(path.stem)
                 and f.is_file() and f.suffix.lower() in {".pak", ".utoc", ".ucas"}}
        if missing := missing_parts(parts):
            info["warnings"].append("incomplete IoStore bundle, missing " + ", ".join(missing))
        files = selected(info.pop("files"))
        info["matched_count"] = len(files)
        package_ids = info.pop("package_ids", {})
        if include_files:
            info["files"] = files
            if package_ids:
                info["package_ids"] = {p: package_ids[p] for p in files if p in package_ids}
        return info

    directory = Path(path) if path is not None else mod_directory(game_dir)
    inventory = bundles(directory) if path is not None else discover_mods(game_dir)
    mods, owners = [], []
    conflicts_complete = True
    for mod in inventory:
        assets = []
        package_ids = {}
        archives = []
        readable = True
        for ext in (".pak", ".utoc"):
            rel = mod["parts"].get(ext)
            if rel is None:
                continue
            try:
                archive = directory / rel if path is not None else Path(mod["path"]).parent / Path(rel).name
                info = inspect_archive(archive)
            except (ValueError, OSError) as exc:
                mod["warnings"].append(f"{rel}: {exc}")
                readable = False
                continue
            assets.extend(info.pop("files"))
            package_ids.update(info.pop("package_ids", {}))
            if info["encrypted"]:
                mod["warnings"].append(f"{rel}: encrypted index")
            mod["warnings"].extend(f"{rel}: {w}" for w in info["warnings"])
            archives.append(info)
        unique = [next(group) for _, group in groupby(sorted(assets, key=ordinal_key), ordinal_key)]
        visible = selected(unique)
        mod.update(archives=archives, file_count=len(unique), matched_count=len(visible))
        if include_files:
            mod["files"] = visible
            if package_ids and visible:
                mod["package_ids"] = {p: package_ids[p] for p in visible if p in package_ids}
        if mod["complete"] and mod["warnings"]:
            conflicts_complete = False
        if check_conflicts and mod["complete"] and readable:
            owners.extend((p, mod["mod"], mod["patch_rank"]) for p in visible)
        mods.append(mod)
    result = discovery_info(game_dir) if path is None else dict(mod_dir=str(directory), exists=directory.is_dir())
    result["mods"] = mods
    if check_conflicts:
        result["conflicts_complete"] = conflicts_complete
        result["conflicts"] = []
        for group in ordinal_groups(owners):
            if len(group) < 2:
                continue
            highest = max(rank for _, _, rank in group)
            top = [name for _, name, rank in group if rank == highest]
            result["conflicts"].append(dict(path=group[0][0], mods=[name for _, name, _ in group],
                                            winner=top[0] if len(top) == 1 else None))
    return result
