"""Declarative tool recipe catalog loader and validator."""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import logging
logger = logging.getLogger(__name__)

_VALID_KINDS = {"agent", "ide", "assistant"}
_VALID_FORMATS = {"jsonl", "json", "sqlite"}
_VALID_COMPRESSIONS = {"auto", "none"}
_VALID_TIMESTAMPS = {"auto", "iso", "unix_s", "unix_ms", "file_mtime"}
_VALID_MCP_STYLES = {
    "json_mcpServers",
    "json_servers",
    "toml_mcp_servers",
    "yaml_mcp_servers",
    "manual",
    "none",
}
_ALLOWED_TOP_KEYS = {
    "id",
    "name",
    "kind",
    "readable",
    "unreadable_reason",
    "adapter",
    "detect",
    "history",
    "native_structures",
    "mcp",
}
_ALLOWED_DETECT_KEYS = {"any"}
_ALLOWED_DETECT_RULE_KEYS = {"app_bundle", "cli", "dir"}
_ALLOWED_HISTORY_KEYS = {
    "format",
    "glob",
    "compression",
    "records_path",
    "query",
    "fields",
    "role_map",
    "timestamp",
    "cursor",
    "keep_roles",
    "min_parse_rate",
    "declared_role_field",
    "declared_role_record_type",
    "native_witness_rules",
    "native_status_rules",
    "retained_line_read",
}
_ALLOWED_FIELDS_KEYS = {
    "message_id",
    "conversation_id",
    "role",
    "content",
    "created_at",
    "workspace",
}
_REQUIRED_FIELDS = {"role", "content", "created_at"}
DECLARED_ROLE_FIELDS = frozenset({"role", "speaker", "message.role", "message.speaker"})
_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


@dataclass
class DetectRule:
    app_bundle: str | None = None
    cli: str | None = None
    dir: str | None = None


@dataclass
class DetectConfig:
    any: list[DetectRule] = field(default_factory=list)


@dataclass(frozen=True)
class NativeWitnessRule:
    """Declared native structure, not task identity or an execution receipt."""

    kind: str
    record_id_path: str
    link_path: str
    record_type_path: str
    record_type: str
    envelope_type: str
    header_type: str
    header_id_path: str


def _parse_native_rules(value: Any) -> tuple[NativeWitnessRule, ...]:
    if type(value) is not list or len(value) > 4:
        raise ValueError("native_witness_rules must be a list of at most four explicit rules")
    keys = {"kind", "record_id_path", "link_path", "record_type_path", "record_type",
            "envelope_type", "header_type", "header_id_path"}
    out = []
    for rule in value:
        if type(rule) is not dict or set(rule) != keys or any(type(v) is not str or len(v) > 128 for v in rule.values()):
            raise ValueError("fixed rule shape required")
        if rule["kind"] not in {"parent_reference", "call_endpoint", "result_endpoint"}:
            raise ValueError("unsupported structural relation")
        for field_name in ("record_id_path", "link_path", "header_id_path"):
            parts = rule[field_name].split(".")
            if not 1 <= len(parts) <= 3 or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", p) for p in parts):
                raise ValueError("bounded literal ID paths only")
            if any(p in {"content", "text", "metadata", "arguments", "output", "actor", "role", "speaker"} for p in parts):
                raise ValueError("non-structural fields")
            if parts[-1] not in {"id", "parentId", "call_id", "toolCallId"}:
                raise ValueError("unsupported structural ID field")
        allowed_links = {"parentId"} if rule["kind"] == "parent_reference" else {"call_id", "toolCallId"}
        if (rule["record_id_path"].split(".")[-1] != "id"
                or rule["header_id_path"].split(".")[-1] != "id"
                or rule["link_path"].split(".")[-1] not in allowed_links
                or rule["record_id_path"] == rule["link_path"]
                or rule["record_type_path"] not in {"type", "payload.type"}):
            raise ValueError("record identity and relation key must differ")
        if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rule[k]) for k in ("record_type", "header_type")):
            raise ValueError("literal discriminator required")
        if rule["envelope_type"] and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rule["envelope_type"]):
            raise ValueError("literal envelope discriminator required")
        n = NativeWitnessRule(**rule)
        if n in out:
            raise ValueError("duplicate rule")
        out.append(n)
    if len({(r.header_type, r.header_id_path) for r in out}) > 1:
        raise ValueError("all rules must use one native header schema")
    if len({(r.envelope_type, r.record_type_path, r.record_type) for r in out}) != len(out):
        raise ValueError("ambiguous structural discriminator")
    return tuple(out)


@dataclass(frozen=True)
class NativeStatusRule:
    """Literal source-declared turn/item status schema; no effect assertion."""

    envelope_type: str
    event_type: str
    event_type_path: str
    item_type: str
    item_type_path: str
    header_type: str
    header_id_path: str
    header_mode_path: str
    header_mode: str
    thread_id_path: str
    turn_id_path: str
    item_id_path: str
    status_path: str
    terminal_states: tuple[str, ...]


def _parse_native_status_rules(value: Any) -> tuple[NativeStatusRule, ...]:
    if type(value) is not list or len(value) > 4:
        raise ValueError("native_status_rules must be at most four rules")
    keys = set(NativeStatusRule.__dataclass_fields__)
    out = []
    paths = {
        "event_type_path": {"type"},
        "item_type_path": {"type"},
        "header_id_path": {"id", "thread_id"},
        "header_mode_path": {"history_mode", "mode"},
        "thread_id_path": {"thread_id", "threadId"},
        "turn_id_path": {"turn_id", "turnId"},
        "item_id_path": {"id", "item_id", "itemId"},
        "status_path": {"status", "state"},
    }
    for rule in value:
        if type(rule) is not dict or set(rule) != keys:
            raise ValueError("fixed structural status rule shape required")
        for k, v in rule.items():
            if k == "terminal_states":
                if (type(v) is not list or not 1 <= len(v) <= 6
                        or any(type(x) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", x) for x in v)
                        or len(set(v)) != len(v)):
                    raise ValueError("bounded literal status enum required")
            elif k in paths:
                if type(v) is not str:
                    raise ValueError("literal structural path required")
                parts = v.split(".")
                if (not 1 <= len(parts) <= 3 or parts[-1] not in paths[k]
                        or any(x not in {"payload", "item", "event", "header"} for x in parts[:-1])):
                    raise ValueError("only typed structural paths are allowed")
            elif type(v) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v):
                raise ValueError("literal discriminator required")
        if len({rule[k] for k in ("event_type_path", "item_type_path", "thread_id_path",
                                   "turn_id_path", "item_id_path", "status_path")}) != 6:
            raise ValueError("distinct structural paths required")
        out.append(NativeStatusRule(**{**rule, "terminal_states": tuple(rule["terminal_states"])}))
    if len({(r.header_type, r.header_id_path, r.header_mode_path, r.header_mode) for r in out}) > 1:
        raise ValueError("all status rules must agree on header")
    # A shared event family must count all explicit item identities, including
    # unsupported item subtypes, before deciding whether an endpoint is unique.
    families: dict[tuple[str, str, str], set[tuple[str, str, str]]] = {}
    for r in out:
        key = (r.envelope_type, r.event_type_path, r.event_type)
        families.setdefault(key, set()).add((r.thread_id_path, r.turn_id_path, r.item_id_path))
    if any(len(v) != 1 for v in families.values()):
        raise ValueError("status event family must share identity paths")
    # Runtime checks unique matching too; different paths can overlap on one record.
    if len(set(out)) != len(out):
        raise ValueError("duplicate status rule")
    return tuple(out)


@dataclass
class HistoryRecipe:
    format: str
    glob: str
    fields: dict[str, str]
    compression: str = "auto"
    records_path: str = ""
    query: str = ""
    role_map: dict[str, str] = field(default_factory=dict)
    timestamp: str = "auto"
    cursor: str = "file_offset"
    keep_roles: list[str] = field(default_factory=lambda: ["user", "assistant"])
    min_parse_rate: float = 0.9
    declared_role_field: str = ""
    declared_role_record_type: str = ""
    native_witness_rules: tuple[NativeWitnessRule, ...] = ()
    native_status_rules: tuple[NativeStatusRule, ...] = ()
    retained_line_read: bool = False


@dataclass(frozen=True)
class NativeStructureRecipe:
    """Adapter-owned structural schema, with no glob or content fields."""

    schema_id: str
    producer_commit: str
    native_status_rules: tuple[NativeStatusRule, ...]
    native_witness_rules: tuple[NativeWitnessRule, ...]


NativeRecipe = HistoryRecipe | NativeStructureRecipe


def _parse_native_structures(value: Any, adapter: str) -> tuple[NativeStructureRecipe, ...]:
    if type(value) is not list or len(value) > 4 or (value and not adapter):
        raise ValueError("structural schema requires a named adapter")
    out = []
    for rule in value:
        keys = {"schema_id", "producer_commit", "native_status_rules", "native_witness_rules"}
        if type(rule) is not dict or not {"schema_id", "producer_commit"} <= set(rule) <= keys:
            raise ValueError("fixed structural-only schema shape required")
        name, commit = rule["schema_id"], rule["producer_commit"]
        if (type(name) is not str or not re.fullmatch(r"[a-z0-9_-]{1,64}", name)
                or type(commit) is not str or not re.fullmatch(r"[0-9a-f]{40}", commit)):
            raise ValueError("literal schema ID and pinned producer commit required")
        status = _parse_native_status_rules(rule.get("native_status_rules", []))
        witness = _parse_native_rules(rule.get("native_witness_rules", []))
        if not status and not witness:
            raise ValueError("missing structural capability")
        out.append(NativeStructureRecipe(name, commit, status, witness))
    if len({r.schema_id for r in out}) != len(out):
        raise ValueError("ambiguous schema ID")
    return tuple(out)


@dataclass
class McpConfig:
    config: str
    style: str


@dataclass
class ToolRecipe:
    id: str
    name: str
    kind: str
    readable: bool = True
    unreadable_reason: str = ""
    adapter: str = ""
    detect: DetectConfig = field(default_factory=DetectConfig)
    history: list[HistoryRecipe] = field(default_factory=list)
    mcp: McpConfig | None = None
    user_recipe: bool = False
    # Internal loader attestation; parser input cannot set this.
    _role_attestations: tuple = field(default=(), init=False, repr=False, compare=False)
    enabled: bool = True
    native_structures: tuple[NativeStructureRecipe, ...] = ()


def expand_vars_and_tilde(text: str, env: Mapping[str, str] | None = None) -> str:
    """Expand ${VAR:-default} and ~ in paths using provided env or os.environ."""
    lookup = os.environ if env is None else env

    def _replace_var(match: re.Match[str]) -> str:
        var_name = match.group(1)
        default_val = match.group(2)
        val = lookup.get(var_name)
        if val is not None and val != "":
            return val
        if default_val is not None:
            return default_val
        return ""

    expanded = _VAR_PATTERN.sub(_replace_var, text)
    if expanded == "~" or expanded.startswith("~/"):
        home = lookup.get("HOME") or str(Path.home())
        if expanded == "~":
            return home
        return home + expanded[1:]
    return expanded


def _validate_keys(d: dict[str, Any], allowed: set[str], context: str) -> None:
    unknown = set(d.keys()) - allowed
    if unknown:
        raise ValueError(f"Unknown keys in {context}: {sorted(unknown)}")


def parse_recipe_dict(data: dict[str, Any], origin: str = "<memory>") -> ToolRecipe:
    _validate_keys(data, _ALLOWED_TOP_KEYS, f"{origin} top-level")

    tool_id = data.get("id")
    if not isinstance(tool_id, str) or not re.fullmatch(r"[a-z0-9_-]+", tool_id):
        raise ValueError(f"{origin}: 'id' must be a non-empty kebab/snake string, got {tool_id!r}")

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{origin}: 'name' must be a non-empty string")

    kind = data.get("kind")
    if kind not in _VALID_KINDS:
        raise ValueError(f"{origin}: 'kind' must be one of {_VALID_KINDS}, got {kind!r}")

    readable = data.get("readable", True)
    if not isinstance(readable, bool):
        raise ValueError(f"{origin}: 'readable' must be a boolean")

    unreadable_reason = str(data.get("unreadable_reason", ""))
    if not readable and not unreadable_reason.strip():
        raise ValueError(f"{origin}: 'unreadable_reason' is required when readable=false")

    adapter = str(data.get("adapter", ""))

    # detect
    detect_raw = data.get("detect")
    detect_rules: list[DetectRule] = []
    if detect_raw is not None:
        if not isinstance(detect_raw, dict):
            raise ValueError(f"{origin}: 'detect' must be a table")
        _validate_keys(detect_raw, _ALLOWED_DETECT_KEYS, f"{origin} detect")
        any_raw = detect_raw.get("any")
        if not isinstance(any_raw, list):
            raise ValueError(f"{origin}: detect.any must be a list")
        for idx, rule_dict in enumerate(any_raw):
            if not isinstance(rule_dict, dict):
                raise ValueError(f"{origin}: detect.any[{idx}] must be a table")
            _validate_keys(rule_dict, _ALLOWED_DETECT_RULE_KEYS, f"{origin} detect.any[{idx}]")
            if not rule_dict:
                raise ValueError(f"{origin}: detect.any[{idx}] cannot be empty")
            detect_rules.append(
                DetectRule(
                    app_bundle=rule_dict.get("app_bundle"),
                    cli=rule_dict.get("cli"),
                    dir=rule_dict.get("dir"),
                )
            )

    # history
    history_raw = data.get("history")
    history_entries: list[HistoryRecipe] = []
    if history_raw is not None:
        if not isinstance(history_raw, list):
            raise ValueError(f"{origin}: 'history' must be an array of tables")
        for idx, h in enumerate(history_raw):
            if not isinstance(h, dict):
                raise ValueError(f"{origin}: history[{idx}] must be a table")
            _validate_keys(h, _ALLOWED_HISTORY_KEYS, f"{origin} history[{idx}]")

            fmt = h.get("format")
            if fmt not in _VALID_FORMATS:
                raise ValueError(f"{origin}: history[{idx}].format must be one of {_VALID_FORMATS}, got {fmt!r}")

            glob_val = h.get("glob")
            if not isinstance(glob_val, str) or not glob_val.strip():
                raise ValueError(f"{origin}: history[{idx}].glob must be a non-empty string")

            compression = h.get("compression", "auto")
            if compression not in _VALID_COMPRESSIONS:
                raise ValueError(f"{origin}: history[{idx}].compression must be one of {_VALID_COMPRESSIONS}")

            records_path = str(h.get("records_path", ""))
            if fmt != "json" and records_path != "":
                raise ValueError(f"{origin}: history[{idx}].records_path is only allowed for format='json'")

            query = str(h.get("query", ""))
            if fmt == "sqlite":
                if not query.strip():
                    raise ValueError(f"{origin}: history[{idx}].query must be non-empty for sqlite format")
                clean_q = query.strip()
                if not re.match(r"^SELECT\b", clean_q, re.IGNORECASE):
                    raise ValueError(f"{origin}: sqlite query must start with SELECT, got: {query!r}")
                # Strip single-quoted literals before checking for ';' (with '' escape)
                stripped_semicolon = re.sub(r"'(''|[^'])*'", "''", clean_q).rstrip().rstrip(";")
                if ";" in stripped_semicolon:
                    raise ValueError(f"{origin}: sqlite query must not contain multiple statements: {query!r}")
            elif query != "":
                raise ValueError(f"{origin}: history[{idx}].query is only allowed for format='sqlite'")

            ts = h.get("timestamp", "auto")
            if ts not in _VALID_TIMESTAMPS:
                raise ValueError(f"{origin}: history[{idx}].timestamp must be one of {_VALID_TIMESTAMPS}")

            fields = h.get("fields")
            if not isinstance(fields, dict):
                raise ValueError(f"{origin}: history[{idx}].fields must be a table")
            _validate_keys(fields, _ALLOWED_FIELDS_KEYS, f"{origin} history[{idx}].fields")
            req_fields = {"role", "content"} if ts == "file_mtime" else _REQUIRED_FIELDS
            missing_req = req_fields - set(fields.keys())
            if missing_req:
                raise ValueError(f"{origin}: history[{idx}].fields missing required keys: {sorted(missing_req)}")
            for rf in req_fields:
                rf_val = fields.get(rf)
                if not isinstance(rf_val, str) or not rf_val.strip():
                    raise ValueError(f"{origin}: history[{idx}].fields.{rf} must be a non-empty string")
            if fmt == "sqlite":
                if "message_id" not in fields:
                    raise ValueError(f"{origin}: history[{idx}].fields must include 'message_id' for sqlite format")
                if not str(fields.get("message_id", "")).strip():
                    raise ValueError(f"{origin}: history[{idx}].fields.message_id must be a non-empty string for sqlite format")

            # Drop empty string optional field values at load time
            cleaned_fields = {k: str(v) for k, v in fields.items() if str(v).strip() != ""}
            declared_role_field = h.get("declared_role_field", "")
            if (not isinstance(declared_role_field, str) or
                    (declared_role_field and (
                        fmt not in {"json", "jsonl"}
                        or declared_role_field not in DECLARED_ROLE_FIELDS
                        or declared_role_field != cleaned_fields.get("role")
                        or declared_role_field == cleaned_fields.get("content")))):
                raise ValueError(f"{origin}: history[{idx}].declared_role_field must name an explicit file role field")
            declared_role_record_type = h.get("declared_role_record_type", "")
            if (not isinstance(declared_role_record_type, str)
                    or (declared_role_record_type and (
                        not declared_role_field or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", declared_role_record_type)))):
                raise ValueError(f"{origin}: history[{idx}].declared_role_record_type requires a literal file role schema")

            native_witness_rules = _parse_native_rules(h.get("native_witness_rules", []))
            native_status_rules = _parse_native_status_rules(h.get("native_status_rules", []))
            if (native_witness_rules or native_status_rules) and fmt != "jsonl":
                raise ValueError("native witness header requires a JSONL record stream")
            role_map = h.get("role_map", {})
            if not isinstance(role_map, dict):
                raise ValueError(f"{origin}: history[{idx}].role_map must be a table")

            cursor = str(h.get("cursor", "file_offset"))
            if cursor not in {"file_offset", "record_index"} and not cursor.startswith("sqlite_watermark:"):
                raise ValueError(f"{origin}: invalid cursor {cursor!r}")
            if cursor.startswith("sqlite_watermark:"):
                col_name = cursor.split(":", 1)[1].strip()
                if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", col_name):
                    raise ValueError(f"{origin}: invalid sqlite watermark column identifier: {col_name!r}")

            keep_roles = h.get("keep_roles", ["user", "assistant"])
            if not isinstance(keep_roles, list) or not all(isinstance(r, str) for r in keep_roles):
                raise ValueError(f"{origin}: history[{idx}].keep_roles must be a list of strings")

            min_parse_rate = float(h.get("min_parse_rate", 0.9))
            if not (0.0 <= min_parse_rate <= 1.0):
                raise ValueError(f"{origin}: history[{idx}].min_parse_rate must be between 0.0 and 1.0")

            retained_line_read = h.get("retained_line_read", False)
            if type(retained_line_read) is not bool or (
                    retained_line_read and (fmt != "jsonl" or cursor != "file_offset"
                                            or ts == "file_mtime")):
                raise ValueError("retained line read requires JSONL, file offsets and record timestamps")

            history_entries.append(
                HistoryRecipe(
                    format=fmt,
                    glob=glob_val,
                    fields=cleaned_fields,
                    compression=compression,
                    records_path=records_path,
                    query=query,
                    role_map={str(k): str(v) for k, v in role_map.items()},
                    timestamp=ts,
                    cursor=cursor,
                    keep_roles=[str(r) for r in keep_roles],
                    min_parse_rate=min_parse_rate,
                    declared_role_field=declared_role_field,
                    declared_role_record_type=declared_role_record_type,
                    native_witness_rules=native_witness_rules,
                    native_status_rules=native_status_rules,
                    retained_line_read=retained_line_read,
                )
            )

    # mcp
    mcp_raw = data.get("mcp")
    mcp_config: McpConfig | None = None
    if mcp_raw is not None:
        if not isinstance(mcp_raw, dict):
            raise ValueError(f"{origin}: 'mcp' must be a table")
        _validate_keys(mcp_raw, {"config", "style"}, f"{origin} mcp")
        cfg_path = mcp_raw.get("config")
        style = mcp_raw.get("style")
        if not isinstance(cfg_path, str) or not cfg_path.strip():
            raise ValueError(f"{origin}: mcp.config must be a non-empty string")
        if style not in _VALID_MCP_STYLES:
            raise ValueError(f"{origin}: mcp.style must be one of {_VALID_MCP_STYLES}, got {style!r}")
        mcp_config = McpConfig(config=cfg_path, style=style)

    return ToolRecipe(
        id=tool_id,
        name=name,
        kind=kind,
        readable=readable,
        unreadable_reason=unreadable_reason,
        adapter=adapter,
        detect=DetectConfig(any=detect_rules),
        history=history_entries,
        mcp=mcp_config,
        native_structures=_parse_native_structures(data.get("native_structures", []), adapter),
    )


def load_recipe_from_string(content: str, origin: str = "<string>") -> ToolRecipe:
    data = tomllib.loads(content)
    return parse_recipe_dict(data, origin=origin)


def load_recipe(path: Path) -> ToolRecipe:
    content = path.read_text(encoding="utf-8")
    return load_recipe_from_string(content, origin=str(path))


def get_default_catalog_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "catalog"


def _role_schema_snapshot(tool: ToolRecipe, history: NativeRecipe) -> tuple:
    if type(history) is NativeStructureRecipe:
        return ("native-structure", tool.id, tool.adapter, bool(tool.readable),
                history.schema_id, history.producer_commit,
                tuple(tuple(getattr(r, k) for k in NativeStatusRule.__dataclass_fields__)
                      for r in history.native_status_rules),
                tuple(tuple(getattr(r, k) for k in NativeWitnessRule.__dataclass_fields__)
                      for r in history.native_witness_rules))
    # Binding includes the actual history object and all interpretation-affecting fields.
    return (
        tool.id, tool.adapter, bool(tool.readable), history.format, history.glob,
        history.compression, history.records_path, history.query,
        tuple(sorted(history.fields.items())), tuple(sorted(history.role_map.items())),
        history.timestamp, history.cursor, tuple(history.keep_roles), history.min_parse_rate,
        history.declared_role_field, history.declared_role_record_type, history.retained_line_read,
        tuple((r.kind, r.record_id_path, r.link_path, r.record_type_path, r.record_type,
               r.envelope_type, r.header_type, r.header_id_path) for r in history.native_witness_rules),
        tuple(tuple(getattr(r, k) for k in NativeStatusRule.__dataclass_fields__)
              for r in history.native_status_rules),
    )


def _has_bundled_schema(tool: ToolRecipe, history: NativeRecipe) -> bool:
    members = tool.native_structures if type(history) is NativeStructureRecipe else tool.history
    if tool.user_recipe or not any(h is history for h in members):
        return False
    try:
        return any(h is history and snapshot == _role_schema_snapshot(tool, history)
                   for h, snapshot in tool._role_attestations)
    except (AttributeError, TypeError, ValueError):
        return False


def has_bundled_role_schema(tool: ToolRecipe, history: HistoryRecipe) -> bool:
    return bool(history.declared_role_field) and _has_bundled_schema(tool, history)


def has_bundled_relation_schema(tool: ToolRecipe, history: NativeRecipe) -> bool:
    return bool(history.native_witness_rules) and _has_bundled_schema(tool, history)


def has_bundled_status_schema(tool: ToolRecipe, history: NativeRecipe) -> bool:
    return bool(history.native_status_rules) and _has_bundled_schema(tool, history)


def load_catalog(catalog_dir: Path | None = None) -> list[ToolRecipe]:
    package_dir = get_default_catalog_dir().resolve()
    target_dir = catalog_dir or package_dir
    bundled_catalog = target_dir.resolve() == package_dir
    if not target_dir.is_dir():
        return []
    recipes: list[ToolRecipe] = []
    seen_ids: dict[str, Path] = {}
    for toml_file in sorted(target_dir.glob("*.toml")):
        recipe = load_recipe(toml_file)
        if recipe.id in seen_ids:
            raise ValueError(f"Duplicate tool id {recipe.id!r} in {toml_file} and {seen_ids[recipe.id]}")
        seen_ids[recipe.id] = toml_file
        if (bundled_catalog and toml_file.resolve() == package_dir / toml_file.name
                and toml_file.stem == recipe.id):
            recipe._role_attestations = tuple(
                (h, _role_schema_snapshot(recipe, h)) for h in recipe.history if h.declared_role_field or h.native_witness_rules or h.native_status_rules
            ) + tuple(
                (h, _role_schema_snapshot(recipe, h)) for h in recipe.native_structures
            )
        recipes.append(recipe)
    return recipes


def _check_app_bundle(bundle_id: str, app_roots: list[Path] | None = None) -> bool:
    """Check if app bundle exists in /Applications or ~/Applications."""
    if app_roots is None:
        home = Path(os.environ.get("HOME", str(Path.home())))
        app_roots = [Path("/Applications"), home / "Applications"]
    for root in app_roots:
        if not root.is_dir():
            continue
        for app in root.glob("*.app"):
            plist_path = app / "Contents" / "Info.plist"
            if plist_path.is_file():
                try:
                    with plist_path.open("rb") as f:
                        info = plistlib.load(f)
                    if info.get("CFBundleIdentifier") == bundle_id:
                        return True
                except Exception as exc:
                    logger.debug("check app bundle failed: %s", type(exc).__name__)
                    continue
    return False


def is_tool_detected(
    tool: ToolRecipe,
    env: Mapping[str, str] | None = None,
    *,
    app_roots: list[Path] | None = None,
) -> bool:
    """Check if any detection rule in tool.detect.any matches."""
    if not tool.detect.any:
        return False
    lookup = os.environ if env is None else env
    for rule in tool.detect.any:
        if rule.dir:
            expanded = expand_vars_and_tilde(rule.dir, lookup)
            if Path(expanded).is_dir():
                return True
        if rule.cli:
            # Check shutil.which
            path_val = lookup.get("PATH")
            if shutil.which(rule.cli, path=path_val):
                return True
        if rule.app_bundle:
            if _check_app_bundle(rule.app_bundle, app_roots=app_roots):
                return True
    return False


def load_combined_catalog(catalog_dir: Path | None = None, user_dir: Path | None = None) -> list[ToolRecipe]:
    from penpal.utils.paths import get_data_dir

    builtins = load_catalog(catalog_dir)
    directory = user_dir if user_dir is not None else get_data_dir() / "catalog"
    merged = {tool.id: tool for tool in builtins}
    for path in sorted(directory.glob("*.toml")):
        try:
            recipe = load_recipe(path)
            if path.stem != recipe.id or recipe.adapter or (recipe.id in merged and merged[recipe.id].adapter):
                continue
            recipe.user_recipe = True
            recipe.enabled = not (directory / (recipe.id + ".disabled")).exists()
            merged[recipe.id] = recipe
        except (OSError, ValueError):
            logger.warning("Invalid user recipe: %s", path.name)
    return list(merged.values())
