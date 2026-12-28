"""MCP tool schemas and their CLI-independent implementations."""

from pathlib import Path
import struct

from . import pak_inspector
from .pipe_client import MAX_READ, OfflineError, PipeClient, PipeError, address as parse_address
from .ue_reader import UEReader


def string(description):
    return {"type": "string", "description": description}


def integer(description, minimum, maximum=None, default=None):
    result = dict(type="integer", description=description, minimum=minimum)
    if maximum is not None:
        result["maximum"] = maximum
    if default is not None:
        result["default"] = default
    return result


def boolean(description, default):
    return dict(type="boolean", description=description, default=default)


ADDRESS = {"description": "Process address as a hexadecimal string or unsigned integer.",
           "anyOf": [{"type": "string", "pattern": "^(0[xX])?[0-9a-fA-F]{1,16}$"},
                     {"type": "integer", "minimum": 0, "maximum": (1 << 64) - 1}]}
PAGE = {"offset": integer("Number of matching entries to skip.", 0, default=0),
        "limit": integer("Maximum number of matching entries to return.", 1, default=50)}
INHERITED = boolean("Include properties declared by base types.", True)
ASSET = {"address": ADDRESS, "path": string("Full UE object path.")}


def tool(name, description, properties=None, required=(), selectors=()):
    schema = {"type": "object", "properties": properties or {}, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    if selectors:
        schema["oneOf"] = [{"required": [key]} for key in selectors]
    return dict(name="ht_" + name, description=description, inputSchema=schema)


READBACK = (" Requires quiescent resident resources. sync_mode=zero_hook_best_effort cannot observe "
            "the render queue's producer fence.")


TOOLS = [
    tool("status", "Show HT core PID, generation, watcher status and UE globals, or local discovery directories."),
    tool("mods", "List mod files and watcher observations. Startup entries are assumptions, not proof of a mount. "
         "Offline discovery includes MOD and eligible numbered IoStore bundles under other Paks subdirectories."),
    tool("pkgs", "List pak files tracked by HT. Source distinguishes startup assumptions from mount results. "
         "The list does not establish engine priority.",
         {"filter": string("Case-insensitive path substring."), **PAGE}),
    tool("inspect_mod_files", "Inspect local mod archives and find virtual-path collisions. The predicted winner "
         "uses HT patch numbers only. Ties and actual live precedence cannot be determined from disk.",
         {"path": string("Optional .pak, .utoc or directory. Defaults to MOD and eligible numbered IoStore "
                         "bundles in other directories under the configured game's Content/Paks."),
          "asset_filter": string("Case-insensitive regular expression on mounted file paths."),
          "include_files": boolean("Return matching file names and available IoStore package IDs.", False),
          "check_conflicts": boolean("Report collisions among complete bundles in a directory scan.", True)}),
    tool("find_objects", "Find live UObjects by class, name, path or owning package.",
         {"class_name": string("UE class name."), "include_subclasses": boolean("Match derived classes.", True),
          "name_regex": string("Regular expression on the object name."), "path_regex": string("Regular expression on the full path."),
          "package_filter": string("Case-insensitive substring of the outermost package name."),
          "refresh": boolean("Refresh globals, object chunks, names and reflection metadata.", False), **PAGE}),
    tool("inspect_object", "Inspect a live UObject and decode its reflected property values.",
         {"address": ADDRESS, "path": string("Full UE object path."), "property_filter": string("Property name regular expression."),
          "max_depth": integer("Maximum nested reflected struct depth.", 0, 16, 2),
          "max_array_items": integer("Maximum values to return from each array.", 0, 65536, 32),
          "include_inherited": INHERITED}, selectors=("address", "path")),
    tool("inspect_class", "Inspect a UClass or UScriptStruct, its base types, property offsets and type metadata.",
         {"name": string("Class or struct name, or its full path."), "address": ADDRESS,
          "include_inherited": INHERITED}, selectors=("name", "address")),
    tool("dump_usmap", "Export live unversioned property mappings and summarize core UE asset schemas.",
         {"out_path": string("Output .usmap file. Defaults to exports/HT.usmap in the repository."),
          "usmap_version": integer("3 for ordinal enums, 4 to preserve explicit enum values.", 3, 4, 4),
          "include_core_schemas": boolean("Return the core_classes summary in the response.", True),
          "schema_json_path": string("Also save the summary with all core class schemas as JSON."),
          "refresh": boolean("Refresh the UE reflection snapshot before export.", False)}),
    tool("custom_versions", "Report executable versions and compare live custom versions with a UE 5.6.1 reference subset. Unrecognized GUIDs may belong to optional plugins.",
         {"include_vanilla": boolean("List exact vanilla matches as well as differences.", False),
          "refresh": boolean("Rescan the registry and refresh name metadata.", False)}),
    tool("read_memory", "Read and format a bounded span from the live core.",
         {"address": ADDRESS, "size": integer("Byte count.", 1, MAX_READ, 128),
          "format": {"type": "string", "enum": ["hexdump", "u64", "utf16", "ascii"], "default": "hexdump"}},
         ("address",)),
    tool("export_texture", "Export a resident Texture2D mip and array slice to PNG." + READBACK,
         {**ASSET, "out_path": string("Output PNG file. Defaults to exports/<name>.png in the repository."),
          "mip": integer("Mip level.", 0, default=0), "slice": integer("Array slice.", 0, default=0)},
         selectors=("address", "path")),
    tool("export_mesh", "Export a resident StaticMesh LOD to ActorX PSK and UEFormat UEModel." + READBACK,
         {**ASSET, "out_dir": string("Output folder. Defaults to exports in the repository."),
          "formats": {"type": "array", "items": {"type": "string", "enum": ["psk", "uemodel"]},
                      "minItems": 1, "maxItems": 2, "uniqueItems": True, "default": ["psk", "uemodel"]},
          "lod": integer("Index into the mesh LODResources array.", 0, default=0),
          "export_textures": boolean("Also export resident Texture2D parameters of material instances.", False)},
         selectors=("address", "path")),
]
SCHEMAS = {t["name"]: t["inputSchema"] for t in TOOLS}


def validate(schema, args):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    for key in schema.get("required", []):
        if key not in args:
            raise ValueError(f"missing argument {key}")
    if "oneOf" in schema:
        keys = [s["required"][0] for s in schema["oneOf"]]
        if sum(k in args for k in keys) != 1:
            raise ValueError("supply exactly one of " + ", ".join(keys))
    for key, value in args.items():
        field = schema["properties"].get(key)
        if field is None:
            raise ValueError(f"unknown argument {key}")
        if field is ADDRESS:
            parse_address(value)
            continue
        expected = {"string": str, "boolean": bool, "integer": int, "array": list}[field["type"]]
        if type(value) is not expected:
            raise ValueError(f"{key} must be {field['type']}")
        if (("minimum" in field and value < field["minimum"])
                or ("maximum" in field and value > field["maximum"])):
            raise ValueError(f"{key} outside allowed range")
        if "enum" in field and value not in field["enum"]:
            raise ValueError(f"invalid {key}")
        if expected is list and (not field["minItems"] <= len(value) <= field["maxItems"]
                                 or any(v not in field["items"]["enum"] for v in value)
                                 or len(set(value)) != len(value)):
            raise ValueError(f"invalid {key}")


class Tools:
    def __init__(self, game_dir, client=None):
        self.game_dir = Path(game_dir)
        self.client = PipeClient() if client is None else client
        self.ue = UEReader(self.client)

    def call(self, name, args):
        validate(SCHEMAS[name], args)
        functions = {"ht_find_objects": self.ue.find_objects, "ht_inspect_class": self.ue.inspect_class,
                     "ht_inspect_object": self.ue.inspect_object}
        try:
            if name in functions:
                return functions[name](**args)
            return getattr(self, name)(**args)
        finally:
            # Reuse one connection for the whole tool, then release it while
            # stdio is idle. UEReader keeps its PID/generation-checked caches.
            self.client.close()

    def ht_status(self):
        try:
            ping = self.client.ping()
        except OfflineError as exc:
            return dict(online=False, reason=str(exc), **pak_inspector.discovery_info(self.game_dir))
        return dict(online=True, **ping, status=self.client.command("status"), globals=self.client.ue_globals())

    def command(self, line):
        if any(ch in line for ch in "\r\n\0"):
            raise ValueError("command arguments must be a single line")
        reply = self.client.command(line)
        if not reply.get("ok"):
            raise PipeError(reply.get("error", "command failed"))
        return reply

    def ht_mods(self):
        try:
            return dict(online=True, **self.command("mods"))
        except OfflineError:
            mods = pak_inspector.discover_mods(self.game_dir)
            return dict(online=False, count=len(mods), mods=mods, **pak_inspector.discovery_info(self.game_dir))

    def ht_pkgs(self, filter="", offset=0, limit=50):
        reply = self.command("pkgs" + (" " + filter if filter else ""))
        paks = reply["paks"]
        page = paks[offset:offset + limit]
        return {**reply, "paks": page, "matched_count": len(paks), "count": len(page),
                "next_offset": offset + limit if offset + limit < len(paks) else None}

    def ht_inspect_mod_files(self, **args):
        return pak_inspector.inspect_mod_files(self.game_dir, **args)

    def ht_dump_usmap(self, **args):
        from .export_usmap import dump_usmap
        return dump_usmap(self.ue, **args)

    def ht_custom_versions(self, **args):
        from .custom_versions import inspect_custom_versions
        return inspect_custom_versions(self.ue, **args)

    def ht_export_texture(self, **args):
        from .export_texture import export_texture
        try:
            return export_texture(self.ue, **args)
        except ModuleNotFoundError as exc:
            raise ValueError("PNG export requires Pillow and NumPy in the MCP Python environment") from exc

    def ht_export_mesh(self, **args):
        try:
            from .export_mesh import export_mesh
            return export_mesh(self.ue, **args)
        except ModuleNotFoundError as exc:
            raise ValueError("mesh export requires NumPy, and PNG export also requires Pillow") from exc

    def ht_read_memory(self, address, size=128, format="hexdump"):
        at = parse_address(address)
        raw = self.client.read_mem(at, size)
        out = dict(address=hex(at), size=size, format=format)
        if format == "u64":
            end = len(raw) // 8 * 8
            out["data"] = [f"0x{v:016x}" for v, in struct.iter_unpack("<Q", raw[:end])]
            if end < len(raw):
                out["trailing_hex"] = raw[end:].hex()
        elif format in {"ascii", "utf16"}:
            out["data"] = raw.decode("ascii" if format == "ascii" else "utf-16-le", errors="replace")
        else:
            lines = []
            for i in range(0, len(raw), 16):
                row = raw[i:i + 16]
                chars = "".join(chr(c) if 32 <= c < 127 else "." for c in row)
                lines.append(f"{at + i:016x}  {row.hex(' '):47}  {chars}")
            out["data"] = "\n".join(lines)
        return out
