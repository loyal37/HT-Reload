import os
from pathlib import Path
import struct
import tempfile
import unittest

from ht_mcp.pak_inspector import (
    ArchiveError, END, TOC_MAGIC, bundles, discover_mods, inspect_archive, inspect_mod_files, mod_directory,
)


MOUNT = "../../../HT/Content/"


def fstring(text, wide=False):
    raw = (text + "\0").encode("utf-16-le" if wide else "ascii")
    return struct.pack("<i", -len(raw) // 2 if wide else len(raw)) + raw


def pak_bytes(mount, files):
    # Small v11 index fixture. Only metadata is needed for read-only inspection.
    folders = {}
    for path in files:
        folder, _, name = path.rpartition("/")
        folders.setdefault(folder, []).append(name)

    def string(text):
        return fstring(text, wide=not text.isascii())

    directory = struct.pack("<i", len(folders))
    for folder, entries in folders.items():
        directory += string(folder) + struct.pack("<i", len(entries))
        directory += b"".join(string(name) + bytes(4) for name in entries)
    index = string(mount) + struct.pack("<iqIIqq", len(files), 0, 0, 1, 0, len(directory)) + bytes(20)
    footer = bytearray(221)
    struct.pack_into("<IIqq", footer, 17, 0x5A6F12E1, 11, len(directory), len(index))
    return directory + index + footer


def utoc(version=7, encrypted=False, cycle=False):
    # Root + sibling directories, one file chain, an empty directory and a wide file name.
    dirs = [(END, 1, END, 0), (0, END, 2, 1), (1, END, END, END)]
    files = [(2, END, 0), (3, 1 if cycle else 2, 1), (4, END, 2)]
    names = ["Materials", "Empty", "root.txt", "Tint.uasset", "绿.uasset"]
    index = (fstring(MOUNT) + struct.pack("<i", len(dirs)) + b"".join(struct.pack("<4I", *d) for d in dirs)
             + struct.pack("<i", len(files)) + b"".join(struct.pack("<3I", *f) for f in files)
             + struct.pack("<i", len(names)) + b"".join(fstring(s, not s.isascii()) for s in names))
    header = bytearray(144)
    header[:16] = TOC_MAGIC
    header[16], header[80] = version, 0x0B if encrypted else 0x0D
    struct.pack_into("<9I", header, 20, 144, 3, 2, 12, 1, 32, 65536, len(index), 1)
    struct.pack_into("<IQI", header, 84, 2, (1 << 64) - 1, 1)
    if encrypted:
        return header  # Reading beyond this point would fail.
    chunk_ids = b"".join(struct.pack("<Q3xB", n, 1) for n in (10, 20, 30))
    tables = chunk_ids + bytes(30) + (b"S" * 8 if version >= 4 else b"") + (b"O" * 4 if version >= 5 else b"")
    compressed = struct.pack("<Q3xB", 1 << 40, 0) * 2 + b"Zlib".ljust(32, b"\0")
    signatures = struct.pack("<i", 16) + b"K" * 32 + b"H" * 40
    return header + tables + compressed + signatures + index


class PakTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.mods = mod_directory(self.root)
        self.mods.mkdir(parents=True)

    def pak(self, path, *files, mount=MOUNT):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pak_bytes(mount, files))
        return path

    def store(self, name, *files):
        pak = self.pak(self.mods / name, *files)
        pak.with_suffix(".utoc").write_bytes(utoc() + bytes(3 * 24))
        pak.with_suffix(".ucas").write_bytes(b"x")
        return pak

    def test_pak_and_encrypted_index(self):
        path = self.pak(self.mods / "smoke.pak", "Materials/Tint.uasset", "root.txt")
        info = inspect_archive(path)
        self.assertEqual(info["version"], 11)
        self.assertFalse(info["encrypted"])
        self.assertEqual(info["files"], ["/HT/Content/Materials/Tint.uasset", "/HT/Content/root.txt"])
        raw = bytearray(path.read_bytes())
        raw[-221 + 16] = 1
        struct.pack_into("<q", raw, len(raw) - 221 + 25, -1)
        path.write_bytes(raw)
        self.assertTrue(inspect_archive(path)["encrypted"])
        self.assertEqual(inspect_archive(path)["files"], [])

    def test_unicode_pak_strings(self):
        mount = "../../../HT测试/📦/"
        paths = ["Materials/绿.uasset", "材质/mixed😀.uasset", "root.txt"]
        pak = self.pak(self.mods / "测试.pak", *paths, mount=mount)
        info = inspect_archive(pak)
        self.assertEqual(info["mount_point"], mount)
        self.assertEqual(info["files"], ["/HT测试/📦/" + p for p in paths])

    def test_ordinal_order_keeps_ties_unknown(self):
        for name in ["A.pak", "_B.pak", "a_1.pak", "Z.pak", "测试.pak", "Ä.pak", "1.pak"]:
            self.pak(self.mods / name, "Shared.uasset")
        (self.mods / "ä.utoc").write_bytes(utoc())
        (self.mods / "Ä.ucas").write_bytes(b"x")
        report = inspect_mod_files(self.root)
        expected = ["1.pak", "A.pak", "a_1.pak", "Z.pak", "_B.pak", "Ä.pak", "测试.pak"]
        self.assertEqual([m["mod"] for m in report["mods"]], expected)
        self.assertEqual(report["conflicts"], [dict(path="/HT/Content/Shared.uasset",
                                                    mods=expected, winner=None)])

    def test_priority_for_each_overlapping_asset(self):
        self.store("Mod_8_P.pak", "Legacy.uasset")
        self.store("Mod_9_P.pak", "Legacy.uasset", "Shared.uasset")
        self.store("mod_10_p.PAK", "Shared.uasset")
        self.store("Mod_11_P.pak", "Shared.uasset").with_suffix(".ucas").write_bytes(b"")
        self.pak(self.mods / "Mod_12_P.pak", "Other.uasset")
        self.store("Mod_１３_P.pak", "Other.uasset")
        self.store("other/Mod_14_P.pak", "Other.uasset")
        report = inspect_mod_files(self.root, asset_filter="Shared|Legacy")
        self.assertEqual(len(report["mods"]), 7)
        self.assertEqual(report["conflicts"], [
            dict(path="/HT/Content/Legacy.uasset", mods=["Mod_8_P.pak", "Mod_9_P.pak"], winner="Mod_9_P.pak"),
            dict(path="/HT/Content/Shared.uasset", mods=["mod_10_p.PAK", "Mod_9_P.pak"],
                 winner="mod_10_p.PAK")])

    def test_equal_versions_keep_both_providers(self):
        self.pak(self.mods / "A.pak", "One.txt", "Two.txt")
        self.store("Mod_01_P.pak", "One.txt")
        self.store("Mod_1_P.pak", "Two.txt")
        report = inspect_mod_files(self.root, asset_filter="One|Two")
        self.assertEqual([c["winner"] for c in report["conflicts"]], ["Mod_01_P.pak", "Mod_1_P.pak"])

    def test_only_numbered_patches_outrank_plain_patch(self):
        for name in ("A.pak", "A_P.pak", "Other_9_P.pak", "Other_10_P.pak"):
            self.pak(self.mods / name, "Shared.txt")
        self.assertEqual(inspect_mod_files(self.root)["conflicts"][0]["winner"], "Other_10_P.pak")

    def test_iostore_v8_uses_chunk_ids_for_filtered_files(self):
        pak = self.store("Sample_P.pak")
        toc = pak.with_suffix(".utoc")
        toc.write_bytes(utoc(8) + bytes(3 * 24))
        for path in (None, toc):
            info = inspect_mod_files(self.root, path, asset_filter=r"Tint\.", include_files=True)
            mod = info["mods"][0] if path is None else info
            self.assertEqual(mod["package_ids"], {"/HT/Content/Materials/Tint.uasset": "0x0000000000000014"})
            self.assertNotIn("package_ids", inspect_mod_files(self.root, path))
        broken = bytearray(utoc(8))
        invalid = struct.pack("<3I", 3, 2, 1)
        broken[broken.index(invalid) + 8] = 3
        toc.write_bytes(broken)
        with self.assertRaisesRegex(ArchiveError, "missing chunk"):
            inspect_archive(toc)

    def test_utoc_directory_hash_maps_signatures_and_versions(self):
        path = self.mods / "mounted.utoc"
        for version in (3, 4, 5, 7, 8):
            with self.subTest(version=version):
                path.write_bytes(utoc(version))
                info = inspect_mod_files(self.root, path, include_files=True)
                self.assertEqual(info["files"], ["/HT/Content/root.txt",
                                                 "/HT/Content/Materials/Tint.uasset",
                                                 "/HT/Content/Materials/绿.uasset"])
                self.assertEqual(info["container_flags"], 13)
                self.assertIn("missing .pak, .ucas", info["warnings"][0])
        path.write_bytes(utoc(encrypted=True))
        self.assertTrue(inspect_archive(path)["encrypted"])
        path.write_bytes(utoc(cycle=True))
        with self.assertRaisesRegex(ArchiveError, "cycle"):
            inspect_archive(path)
        path.write_bytes(utoc()[:-5])
        with self.assertRaises(ArchiveError):
            inspect_archive(path)

    def test_bundles_order_conflicts_and_filter(self):
        a = self.pak(self.mods / "a" / "First.PAK", "Materials/Tint.uasset")
        a.with_suffix(".utoc").write_bytes(utoc())
        a.with_suffix(".ucas").write_bytes(b"x")
        self.pak(self.mods / "Z.pak", "materials/TINT.uasset", "Extra.txt")
        missing = self.mods / "Orphan.utoc"
        missing.write_bytes(utoc())
        report = inspect_mod_files(self.root / "Binaries/Win64", asset_filter="tint", include_files=False)
        self.assertEqual([m["mod"] for m in report["mods"]], ["a/First.PAK", "Orphan.pak", "Z.pak"])
        self.assertEqual([m["patch_rank"] for m in report["mods"]], [0, None, 0])
        first, orphan, _ = report["mods"]
        self.assertEqual(set(first["parts"]), {".pak", ".utoc", ".ucas"})
        self.assertEqual((first["file_count"], first["matched_count"]), (3, 1))
        self.assertNotIn("files", first)
        self.assertFalse(orphan["complete"])
        self.assertIn("incomplete IoStore", orphan["warnings"][0])
        self.assertEqual(report["conflicts"], [
            dict(path="/HT/Content/Materials/Tint.uasset", mods=["a/First.PAK", "Z.pak"], winner=None)])
        self.assertNotIn("conflicts", inspect_mod_files(self.root, check_conflicts=False))

    def test_discovery_preserves_primary_paths_and_includes_external_versions(self):
        paks = self.mods.parent
        self.pak(self.mods / "Backup/Loose.pak", "Shared.uasset")
        self.store(paks / "AuroraMods/MOD/ashley/ashley_100_P.pak", "Shared.uasset")
        old = self.store(paks / "AuroraMods/MOD/Munin Lilia Mare 1.1/munin_100_P.pak", "Old.uasset")
        self.store(paks / "~mods/测试_1_p.PAK", "Shared.uasset")
        self.store(paks / "custom/角色/Munin_10_P.pak", "Older.uasset")
        self.store(paks / "custom/角色/Munin_12_P.pak", "Shared.uasset")
        report = inspect_mod_files(self.root / "Binaries/Win64", asset_filter="Shared|Old")
        self.assertEqual(report["mod_dir"], str(self.mods))
        self.assertEqual(report["discovery_root"], str(paks))
        self.assertTrue(report["exists"])
        mods = report["mods"]
        self.assertEqual([m["relPath"] for m in mods], [
            "AuroraMods/MOD/ashley/ashley_100_P.pak",
            "AuroraMods/MOD/Munin Lilia Mare 1.1/munin_100_P.pak",
            "custom/角色/Munin_10_P.pak", "custom/角色/Munin_12_P.pak", "Backup/Loose.pak", "~mods/测试_1_p.PAK"])
        self.assertFalse(mods[4]["external"])
        self.assertEqual(mods[4]["parts"], {".pak": "Backup/Loose.pak"})
        self.assertTrue(mods[1]["external"])
        self.assertEqual(mods[1]["path"], str(old))
        self.assertEqual(mods[1]["parts"][".utoc"], old.with_suffix(".utoc").relative_to(paks).as_posix())
        self.assertEqual(report["conflicts"][0]["winner"], "AuroraMods/MOD/ashley/ashley_100_P.pak")
        self.assertEqual(inspect_mod_files(self.root, self.mods)["mods"][0]["mod"], "Backup/Loose.pak")

    def test_discovery_excludes_unrelated_files_and_preserves_explicit_inspection(self):
        paks = self.mods.parent
        self.mods.rmdir()
        original = self.store(paks / "Game_2_P.pak", "SameNameAsGame.txt")
        for name in ("Other/game_2_P", "Other/PakChunk1_9_P", "Other/globalabc_2_P",
                     "Other/Map-WindowsClient_1_P", "Other/Plain", "Other/Foo_５_P",
                     "Other/Empty_8_P", "Other/Missing_2_P", "Other/MissingPak_5_P"):
            stem = paks / name
            stem.parent.mkdir(parents=True, exist_ok=True)
            for ext in (".pak", ".ucas", ".utoc"):
                stem.with_suffix(ext).write_bytes(original.with_suffix(ext).read_bytes())
        (paks / "Other/Empty_8_P.ucas").write_bytes(b"")
        (paks / "Other/Missing_2_P.utoc").unlink()
        (paks / "Other/MissingPak_5_P.pak").unlink()
        self.store(paks / "Other/Invalid_7_P.pak", "Invalid.txt").with_suffix(".utoc").write_bytes(b"cut")
        self.store(paks / "Other/Invalid_8_P.pak", "Invalid.txt").write_bytes(b"cut")
        self.pak(paks / "Other/Loose_1_P.pak", "Ignored.txt")
        for folder in (".hidden", "BACKUP", "backups", "disabled", "DisabledMods", "backupmods", "old",
                       "official", "cache", "temp", "dir.Disabled", "dir.off", "dir.bak", "dir.backup"):
            child = paks / "Other" / folder / "nested"
            child.mkdir(parents=True)
            for ext in (".pak", ".ucas", ".utoc"):
                (child / ("Sample_9_P" + ext)).write_bytes(original.with_suffix(ext).read_bytes())
        self.assertEqual(discover_mods(self.root), [])
        explicit = inspect_mod_files(self.root, paks / "Other", check_conflicts=False)
        self.assertIn("Loose_1_P.pak", [m["mod"] for m in explicit["mods"]])
        self.assertIn("BACKUP/nested/Sample_9_P.pak", [m["mod"] for m in explicit["mods"]])
        self.assertFalse(self.mods.exists())

    def test_discovery_ambiguous_owner_names(self):
        internal = self.store("AuroraMods/Munin_7_P.pak", "Common.uasset")
        external = self.store(self.mods.parent / "AuroraMods/Munin_7_P.pak", "Common.uasset")
        report = inspect_mod_files(self.root, asset_filter="Common")
        self.assertEqual([m["relPath"] for m in report["mods"]], ["AuroraMods/Munin_7_P.pak"] * 2)
        self.assertEqual(report["conflicts"], [dict(path="/HT/Content/Common.uasset",
                                                    mods=[external.as_posix(), internal.as_posix()],
                                                    winner=None)])

    def test_external_metadata_and_version_selection(self):
        folder = self.mods.parent / "Custom"
        self.store(folder / "munin_9_P.pak", "Shared.txt")
        latest = self.store(folder / "munin_10_P.pak", "Shared.txt")
        raw = bytearray(latest.read_bytes())
        struct.pack_into("<I", raw, len(raw) - 221 + 21, 10)
        latest.write_bytes(raw)
        report = inspect_mod_files(self.root, asset_filter="Shared")
        self.assertEqual(report["conflicts"][0]["winner"], "Custom/munin_10_P.pak")
        toc = latest.with_suffix(".utoc")
        for offset, bad in ((144, 0), (144, 20), (144 + 3 * 22 + 8 + 4, 2 << 40)):
            with self.subTest(offset=offset, bad=bad):
                data = bytearray(utoc() + bytes(3 * 24))
                struct.pack_into("<Q", data, offset, bad)
                toc.write_bytes(data)
                self.assertEqual([m["mod"] for m in discover_mods(self.root)], ["Custom/munin_9_P.pak"])
        self.assertTrue(latest.exists())

    def test_discovery_excludes_directory_links(self):
        original = self.store(self.root / "outside/Other_8_P.pak", "Outside.txt")
        linked = self.mods.parent / "custom"
        if os.name == "nt":
            # Junctions exercise Windows reparse-point handling without
            # requiring administrator privileges to create a symlink.
            import _winapi
            _winapi.CreateJunction(str(original.parent), str(linked))
            self.assertTrue(linked.is_junction())
        else:
            linked.symlink_to(original.parent, target_is_directory=True)
        self.assertEqual(discover_mods(self.root), [])
