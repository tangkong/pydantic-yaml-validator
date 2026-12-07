"""Validation worker for the Pydantic YAML VS Code extension.

Runs inside the user's own Python environment, so it can import their models.
Protocol: one JSON object per line on stdin, one JSON object per line on stdout.

Requests:
    {"id": 1, "op": "validate", "text": "...", "model": "pkg.mod:Model",
     "loader": "yaml:SafeLoader"}          # loader is optional
    {"id": 2, "op": "ping"}
    {"id": 3, "op": "types", "text": "...", "model": "pkg.mod:Model",
     "loader": "yaml:SafeLoader"}          # declared type of each scalar value
    {"id": 4, "op": "info", "text": "...", "model": "pkg.mod:Model",
     "line": 3, "col": 4}                  # the model field at a position (hover / definition)
    {"id": 5, "op": "complete", "text": "...", "model": "pkg.mod:Model",
     "line": 3, "col": 4}                  # field names / allowed values at the cursor

Responses:
    {"id": 1, "diagnostics": [{"message", "code", "severity", "range"}]}
    range = {"start": [line, col], "end": [line, col]}, 0-based.
    {"id": 3, "tokens": [[line, col, length, kind], ...]}
    kind is one of TYPE_KINDS.
    {"id": 4, "info": null | {"range": range, "targets": [{"kind": "field" | "model", "owner",
     "name", "type", "file", "line", "col", ...}]}}    (several targets for an ambiguous union)
    {"id": 5, "completion": null | {"start": col, "items": [{"label", "kind": "field" | "value",
     "detail", "insert" (snippet), "sort", ...}]}}

Anything the user's code prints goes to stderr so it cannot corrupt the protocol.
"""

from __future__ import annotations

import ast
import collections.abc
import enum
import importlib
import inspect
import json
import re
import sys
import traceback
import types
import typing
from typing import Any

_PROTOCOL_OUT = sys.stdout  # replaced in main(); importing this module has no side effects

try:
    import yaml
except ImportError:  # reported per request so the user sees it in the editor
    yaml = None  # type: ignore[assignment]

try:
    import pydantic
except ImportError:
    pydantic = None  # type: ignore[assignment]

PYDANTIC_V2 = bool(pydantic) and pydantic.VERSION.startswith("2")

_target_cache: dict[str, Any] = {}
_loader_cache: dict[str, Any] = {}


# --------------------------------------------------------------------------- #
# Loading the model and the YAML loader class
# --------------------------------------------------------------------------- #

def _import_object(spec: str) -> Any:
    """Import 'pkg.mod:Attr.Sub' or 'pkg.mod.Attr'."""
    if ":" in spec:
        module_name, attr_path = spec.split(":", 1)
    else:
        module_name, _, attr_path = spec.rpartition(".")
        if not module_name:
            raise ValueError(f"'{spec}' is not of the form 'package.module:ClassName'")
    obj: Any = importlib.import_module(module_name)
    for part in attr_path.split("."):
        obj = getattr(obj, part)
    return obj


class _Target:
    """Wraps a BaseModel (or, on pydantic v2, anything TypeAdapter accepts)."""

    def __init__(self, obj: Any):
        self.obj = obj
        self._schema: dict | None = None
        is_model = isinstance(obj, type) and pydantic is not None and issubclass(obj, pydantic.BaseModel)
        if PYDANTIC_V2:
            if is_model:
                self._validate = obj.model_validate
                self._make_schema = obj.model_json_schema
            else:
                adapter = pydantic.TypeAdapter(obj)
                self._validate = adapter.validate_python
                self._make_schema = adapter.json_schema
        else:
            if not is_model:
                raise TypeError(f"{obj!r} is not a pydantic BaseModel subclass")
            self._validate = obj.parse_obj
            self._make_schema = obj.schema

    def validate(self, data: Any) -> None:
        self._validate(data)

    @property
    def schema(self) -> dict:
        """The model's JSON schema (validation mode, by alias); {} if pydantic cannot build one."""
        if self._schema is None:
            try:
                self._schema = self._make_schema()
            except Exception as exc:  # noqa: BLE001 - e.g. arbitrary types with no JSON schema
                print(f"no JSON schema for {self.obj!r}, so no type highlighting: {exc}", file=sys.stderr)
                self._schema = {}
        return self._schema


def _get_target(spec: str) -> _Target:
    if spec not in _target_cache:
        _target_cache[spec] = _Target(_import_object(spec))
    return _target_cache[spec]


def _get_loader(spec: str | None) -> Any:
    spec = spec or "yaml:SafeLoader"
    if spec not in _loader_cache:
        _loader_cache[spec] = _import_object(spec)
    return _loader_cache[spec]


# --------------------------------------------------------------------------- #
# Positions
# --------------------------------------------------------------------------- #

def _diag(message: str, code: str, start, end, severity: str = "error") -> dict:
    return {
        "message": message,
        "code": code,
        "severity": severity,
        "range": {"start": list(start), "end": list(end)},
    }


def _line_end(lines: list[str], line: int) -> int:
    return len(lines[line]) if 0 <= line < len(lines) else 0


def _first_line_range(lines: list[str], line: int, col: int):
    """Range from (line, col) to the end of that line; never empty if possible."""
    end = _line_end(lines, line)
    return (line, col), (line, max(end, col + 1))


def _node_range(node, lines: list[str]):
    start = (node.start_mark.line, node.start_mark.column)
    end = (node.end_mark.line, node.end_mark.column)
    if end <= start or end[0] != start[0]:
        # multi-line scalars, block scalars: underline the first line only
        return _first_line_range(lines, *start)
    return start, end


def _child(node, seg):
    """Return (key_node, value_node) for one loc segment, or None if no match."""
    if isinstance(node, yaml.MappingNode):
        target = str(seg)
        for key_node, value_node in node.value:
            if isinstance(key_node, yaml.ScalarNode) and key_node.value == target:
                return key_node, value_node
    elif isinstance(node, yaml.SequenceNode) and isinstance(seg, int):
        if 0 <= seg < len(node.value):
            return None, node.value[seg]
    return None


def _locate(root, loc):
    """Walk a pydantic error loc through the YAML node tree.

    Segments that don't match anything are skipped rather than ending the walk:
    pydantic puts union-member and discriminator tags into loc
    (e.g. ('pets', 0, 'Dog', 'name')) that have no counterpart in the YAML.
    """
    node, key_node = root, None
    for seg in loc:
        found = _child(node, seg)
        if found is None:
            continue
        k, v = found
        key_node = k if k is not None else None
        node = v
    return node, key_node


def _error_range(root, loc, error_type: str, lines: list[str]):
    if root is None:
        return _first_line_range(lines, 0, 0)
    node, key_node = _locate(root, loc)
    reached_leaf = node is not root or not loc
    is_collection = isinstance(node, (yaml.MappingNode, yaml.SequenceNode))

    if error_type == "missing" or is_collection or not reached_leaf:
        # point at the key that owns the mapping, else the collection's first line
        if key_node is not None:
            return _node_range(key_node, lines)
        # no key (root document, or a list item): the node itself, first line only
        return _node_range(node, lines)
    return _node_range(node, lines)


def _format_loc(loc) -> str:
    out = ""
    for seg in loc:
        if isinstance(seg, int):
            out += f"[{seg}]"
        else:
            out += ("." if out else "") + str(seg)
    return out


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #

def validate(text: str, model_spec: str, loader_spec: str | None) -> list[dict]:
    lines = text.splitlines() or [""]

    if pydantic is None:
        return [_diag(f"pydantic is not installed in {sys.executable}", "env-error", *_first_line_range(lines, 0, 0))]
    if yaml is None:
        return [_diag(f"PyYAML is not installed in {sys.executable}", "env-error", *_first_line_range(lines, 0, 0))]

    # 1. the model (import errors are shown on line 1 so they are hard to miss)
    try:
        target = _get_target(model_spec)
        loader_cls = _get_loader(loader_spec)
    except Exception as exc:  # noqa: BLE001 - surface anything the user's import raises
        tb = traceback.format_exception_only(type(exc), exc)[-1].strip()
        return [_diag(f"Could not load model '{model_spec}': {tb}", "model-import-error", *_first_line_range(lines, 0, 0))]

    # 2. parse YAML, keeping the node tree for positions
    loader = loader_cls(text)
    try:
        root = loader.get_single_node()
        data = loader.construct_document(root) if root is not None else None
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        line, col = (mark.line, mark.column) if mark else (0, 0)
        msg = " ".join(p for p in (exc.context, exc.problem) if p) or str(exc)
        return [_diag(f"YAML: {msg}", "yaml-syntax", *_first_line_range(lines, line, col))]
    except yaml.YAMLError as exc:
        return [_diag(f"YAML: {exc}", "yaml-syntax", *_first_line_range(lines, 0, 0))]
    finally:
        loader.dispose()

    # 3. validate, running every validator
    try:
        target.validate(data)
    except pydantic.ValidationError as exc:
        diags = []
        for err in exc.errors():
            loc = tuple(err.get("loc", ()))
            etype = err.get("type", "validation_error")
            where = _format_loc(loc)
            message = f"{where}: {err['msg']}" if where else err["msg"]
            diags.append(_diag(message, etype, *_error_range(root, loc, etype, lines)))
        return diags
    except Exception as exc:  # noqa: BLE001 - validators raising non-ValueError types
        frames = traceback.extract_tb(exc.__traceback__)
        where = f" ({frames[-1].filename}:{frames[-1].lineno})" if frames else ""
        msg = f"Validator raised {type(exc).__name__}: {exc}{where}"
        start = (root.start_mark.line, root.start_mark.column) if root is not None else (0, 0)
        return [_diag(msg, "validator-exception", *_first_line_range(lines, *start))]
    return []


# --------------------------------------------------------------------------- #
# Declared types, for type-based highlighting
# --------------------------------------------------------------------------- #

# The kinds a scalar can be coloured as. The extension's token legend uses these names.
TYPE_KINDS = ("string", "integer", "float", "boolean", "null", "enum")

_JSON_TYPE_KIND = {"string": "string", "integer": "integer", "number": "float", "boolean": "boolean", "null": "null"}

# When a field accepts several kinds (a Union), the kind that fits how YAML read the value wins.
_TAG_PREFERENCE = {
    "tag:yaml.org,2002:int": ("integer", "float", "string", "boolean"),
    "tag:yaml.org,2002:float": ("float", "integer", "string"),
    "tag:yaml.org,2002:bool": ("boolean", "string", "integer"),
    "tag:yaml.org,2002:null": ("null", "string"),
}
_STR_PREFERENCE = ("string", "integer", "float", "boolean", "null")

_MAX_DEPTH = 64


def _resolve_ref(ref: str, root: dict) -> Any:
    if not ref.startswith("#/"):
        return None
    obj: Any = root
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(obj, dict) or part not in obj:
            return None
        obj = obj[part]
    return obj


def _alternatives(schema: Any, root: dict, depth: int = 0) -> list[dict]:
    """Flatten $ref, anyOf/oneOf/allOf and type lists into concrete schemas."""
    if not isinstance(schema, dict) or depth > _MAX_DEPTH:
        return []
    if "$ref" in schema:
        return _alternatives(_resolve_ref(schema["$ref"], root), root, depth + 1)
    members = [m for key in ("anyOf", "oneOf", "allOf") for m in schema.get(key, ())]
    if members:
        return [alt for m in members for alt in _alternatives(m, root, depth + 1)]
    if isinstance(schema.get("type"), list):  # pydantic v1: {"type": ["integer", "null"]}
        return [{**schema, "type": t} for t in schema["type"]]
    return [schema]


def _enum_values(schema: dict) -> list | None:
    if "const" in schema:
        return [schema["const"]]
    if isinstance(schema.get("enum"), list):
        return schema["enum"]
    return None


def _enum_matches(values: list, node) -> bool:
    text = node.value
    for v in values:
        if isinstance(v, bool):
            if text.lower() == str(v).lower():
                return True
        elif v is None:
            if node.tag == "tag:yaml.org,2002:null":
                return True
        elif str(v) == text:
            return True
    return False


def _scalar_kind(alts: list[dict], node) -> str | None:
    enums, kinds = [], []
    for alt in alts:
        values = _enum_values(alt)
        if values is not None:
            enums.append(values)
        elif alt.get("type") in _JSON_TYPE_KIND:
            kinds.append(_JSON_TYPE_KIND[alt["type"]])
    if any(_enum_matches(values, node) for values in enums):
        return "enum"
    for kind in _TAG_PREFERENCE.get(node.tag, _STR_PREFERENCE):
        if kind in kinds:
            return kind
    if kinds:
        return kinds[0]
    return "enum" if enums else None


def _object_alternatives(alts: list[dict], node, root: dict) -> list[dict]:
    """Object schemas for a mapping; for a (discriminated) union, those whose Literal fields match."""
    objs = [a for a in alts if a.get("type") == "object" or "properties" in a or "additionalProperties" in a]
    if len(objs) < 2:
        return objs

    def fits(obj: dict) -> bool:
        props = obj.get("properties") or {}
        for key_node, value_node in node.value:
            if not isinstance(key_node, yaml.ScalarNode) or not isinstance(value_node, yaml.ScalarNode):
                continue
            if key_node.value not in props:
                continue
            prop_alts = _alternatives(props[key_node.value], root)
            enum_lists = [_enum_values(a) for a in prop_alts]
            if prop_alts and all(v is not None for v in enum_lists):
                if not any(_enum_matches(v, value_node) for v in enum_lists):
                    return False
        return True

    fitting = [o for o in objs if fits(o)] or objs
    # then, as _narrow_models does for hover, the members that know the most keys
    keys = [k.value for k, _ in node.value if isinstance(k, yaml.ScalarNode)]
    known = [sum(k in (o.get("properties") or {}) for k in keys) for o in fitting]
    return [o for o, n in zip(fitting, known) if n == max(known)]


def _children(node, alts: list[dict], root: dict):
    """Yield (child_node, child_schemas) pairs."""
    if isinstance(node, yaml.MappingNode):
        objs = _object_alternatives(alts, node, root)
        for key_node, value_node in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                continue
            schemas = []
            for obj in objs:
                props = obj.get("properties") or {}
                if key_node.value in props:
                    schemas.append(props[key_node.value])
                elif isinstance(obj.get("additionalProperties"), dict):
                    schemas.append(obj["additionalProperties"])
            yield value_node, schemas
    elif isinstance(node, yaml.SequenceNode):
        arrays = [a for a in alts if a.get("type") == "array" or "items" in a or "prefixItems" in a]
        for i, item in enumerate(node.value):
            schemas = []
            for arr in arrays:
                prefix = arr.get("prefixItems")
                items = arr.get("items")
                if isinstance(prefix, list) and i < len(prefix):
                    schemas.append(prefix[i])
                elif isinstance(items, list):  # pydantic v1 tuples
                    if i < len(items):
                        schemas.append(items[i])
                elif isinstance(items, dict):
                    schemas.append(items)
            yield item, schemas


def _collect(node, schemas: list, root: dict, out: list, path: tuple = ()) -> None:
    if id(node) in path or len(path) > _MAX_DEPTH:  # recursive YAML aliases
        return
    alts = [a for s in schemas for a in _alternatives(s, root)]
    if not alts:
        return
    if isinstance(node, yaml.ScalarNode):
        kind = _scalar_kind(alts, node)
        if kind:
            out.append((node, kind))
        return
    for child, child_schemas in _children(node, alts, root):
        _collect(child, child_schemas, root, out, path + (id(node),))


def _scalar_spans(node, lines: list[str]):
    """(line, col, length) pieces of a scalar; one per line, since tokens cannot span lines."""
    (sl, sc), (el, ec) = (node.start_mark.line, node.start_mark.column), (node.end_mark.line, node.end_mark.column)
    if sl == el:
        if ec > sc:
            yield sl, sc, ec - sc
        return
    if node.style in ("|", ">"):  # skip the header line ('|-  # comment')
        sl, sc = sl + 1, None
    for line in range(sl, min(el, len(lines) - 1) + 1):
        text = lines[line]
        start = sc if (line == node.start_mark.line and sc is not None) else len(text) - len(text.lstrip())
        end = ec if line == el else len(text.rstrip())
        if end > start:
            yield line, start, end - start


def type_tokens(text: str, model_spec: str, loader_spec: str | None) -> list[list]:
    """[[line, col, length, kind], ...] for every scalar value whose declared type is known.

    Empty when the model or the YAML cannot be loaded: validate() reports those problems.
    """
    if pydantic is None or yaml is None:
        return []
    try:
        target = _get_target(model_spec)
        loader_cls = _get_loader(loader_spec)
    except Exception:  # noqa: BLE001
        return []
    schema = target.schema
    if not schema:
        return []
    loader = loader_cls(text)
    try:
        root = loader.get_single_node()
    except yaml.YAMLError:
        return []
    finally:
        loader.dispose()
    if root is None:
        return []

    found: list = []
    _collect(root, [schema], schema, found)
    lines = text.splitlines() or [""]
    tokens, seen = [], set()
    for node, kind in found:
        for line, col, length in _scalar_spans(node, lines):
            if (line, col) not in seen:
                seen.add((line, col))
                tokens.append([line, col, length, kind])
    tokens.sort()
    return tokens


# --------------------------------------------------------------------------- #
# Hover and go-to-definition: the model field a YAML position belongs to
# --------------------------------------------------------------------------- #
# The JSON schema has neither source lines nor Python type hints, so this walks
# the model classes themselves.

_MODELINE = re.compile(r"^(\s*#\s*pydantic-model:\s*)(\S+)")
_MODELINE_SCAN_LINES = 30  # same as binding.ts
_UNION_ORIGINS = tuple(t for t in (typing.Union, getattr(types, "UnionType", None)) if t is not None)
_MAPPING_ORIGINS = (dict, collections.abc.Mapping, collections.abc.MutableMapping)
_SEQUENCE_ORIGINS = (
    list, tuple, set, frozenset, collections.abc.Sequence, collections.abc.MutableSequence,
    collections.abc.Set, collections.abc.MutableSet, collections.abc.Iterable, collections.abc.Collection,
)
_class_source_cache: dict[type, tuple] = {}


def _contains(node, line: int, col: int) -> bool:
    start = (node.start_mark.line, node.start_mark.column)
    end = (node.end_mark.line, node.end_mark.column)
    if isinstance(node, yaml.ScalarNode):
        return start <= (line, col) <= end  # cursor just after a word still counts
    return start <= (line, col) < end  # a block collection ends where the next key starts


def _path_at(root, line: int, col: int):
    """Path [(segment, container), ...] to the scalar at (line, col), and that scalar; None if none."""
    path, node = [], root
    while len(path) <= _MAX_DEPTH:
        if isinstance(node, yaml.MappingNode):
            for key_node, value_node in node.value:
                if not isinstance(key_node, yaml.ScalarNode):
                    continue
                if _contains(key_node, line, col):
                    return path + [(key_node.value, node)], key_node
                if _contains(value_node, line, col):
                    path.append((key_node.value, node))
                    node = value_node
                    break
            else:
                return None
        elif isinstance(node, yaml.SequenceNode):
            for i, item in enumerate(node.value):
                if _contains(item, line, col):
                    path.append((i, node))
                    node = item
                    break
            else:
                return None
        else:
            return (path, node) if path else None
    return None


def _fields_of(tp: Any) -> dict | None:
    """Pydantic fields of a model class (or pydantic dataclass); None for anything else."""
    if not isinstance(tp, type):
        return None
    fields = getattr(tp, "__pydantic_fields__", None) if PYDANTIC_V2 else getattr(tp, "__fields__", None)
    return fields if isinstance(fields, dict) else None


def _annotation(field: Any) -> Any:
    ann = getattr(field, "annotation", None)
    return ann if ann is not None else getattr(field, "outer_type_", None)


def _expand(tp: Any, depth: int = 0) -> list:
    """Annotated, Optional, Union and RootModel unwrapped into the concrete types."""
    if depth > _MAX_DEPTH or tp is None or tp is type(None):
        return []
    origin = typing.get_origin(tp)
    if origin is typing.Annotated:
        return _expand(typing.get_args(tp)[0], depth + 1)
    if origin in _UNION_ORIGINS:
        return [t for arg in typing.get_args(tp) for t in _expand(arg, depth + 1)]
    root_model = getattr(pydantic, "RootModel", None)
    if root_model and isinstance(tp, type) and issubclass(tp, root_model):
        return _expand(_annotation(tp.__pydantic_fields__["root"]), depth + 1)
    return [tp]


def _field_keys(name: str, field: Any) -> list[str]:
    """YAML keys that set this field: its aliases, then its name."""
    keys = []
    for alias in (getattr(field, "alias", None), getattr(field, "validation_alias", None)):
        if isinstance(alias, str):
            keys.append(alias)
        keys.extend(c for c in getattr(alias, "choices", ()) if isinstance(c, str))
    keys.append(name)
    return keys


def _find_field(cls: type, key: str):
    for name, field in (_fields_of(cls) or {}).items():
        if key in _field_keys(name, field):
            return name, field
    return None


def _literal_values(tp: Any) -> list | None:
    """Allowed values if the type is only Literals / Enums, else None."""
    values = []
    for t in _expand(tp):
        if typing.get_origin(t) is typing.Literal:
            values.extend(typing.get_args(t))
        elif isinstance(t, type) and issubclass(t, enum.Enum):
            values.extend(m.value for m in t)
        else:
            return None
    return values or None


def _mapping_pairs(mapping) -> list:
    """[(key, scalar value node or None)] of a parsed mapping."""
    if not isinstance(mapping, yaml.MappingNode):
        return []
    return [
        (k.value, v if isinstance(v, yaml.ScalarNode) else None)
        for k, v in mapping.value
        if isinstance(k, yaml.ScalarNode)
    ]


def _narrow_models(models: list, pairs: list) -> list:
    """For a union of models: those whose Literal fields match, then those that know the most keys.

    pairs: [(key, scalar value node or None)] present in the mapping.
    """
    if len(models) < 2 or not pairs:
        return models
    scored = []
    for cls in models:
        fits, known = True, 0
        for key, value_node in pairs:
            found = _find_field(cls, key)
            if not found:
                continue
            known += 1
            values = _literal_values(_annotation(found[1]))
            if values is not None and value_node is not None and not _enum_matches(values, value_node):
                fits = False
                break
        if fits:
            scored.append((known, cls))
    if not scored:
        return models
    best = max(known for known, _ in scored)
    return [cls for known, cls in scored if known == best]


def _step(current: list, seg, pairs: list) -> tuple[list, list]:
    """One path segment down: (fields matched by a key segment, the types below it)."""
    candidates = [c for t in current for c in _expand(t)]
    found, following = [], []
    if isinstance(seg, str):
        models = _narrow_models([c for c in candidates if _fields_of(c) is not None], pairs)
        found = [(cls, *f) for cls in models if (f := _find_field(cls, seg))]
        following = [_annotation(field) for _, _, field in found]
        for c in candidates:
            args = typing.get_args(c)
            if typing.get_origin(c) in _MAPPING_ORIGINS and len(args) == 2:
                following.append(args[1])  # a dict entry
    else:
        for c in candidates:
            origin, args = typing.get_origin(c), typing.get_args(c)
            if origin is tuple and args and not (len(args) == 2 and args[1] is Ellipsis):
                if seg < len(args):
                    following.append(args[seg])
            elif origin in _SEQUENCE_ORIGINS and args:
                following.append(args[0])
    return found, following


def _resolve_path(model: Any, path) -> list:
    """[(model class, field name, field)] for the last key in the path."""
    current, matches = [model], []
    for seg, container in path:
        found, current = _step(current, seg, _mapping_pairs(container))
        if isinstance(seg, str) and (found or not current):
            matches = found  # a dict entry keeps the dict field's match
    return matches


def _type_name(tp: Any, depth: int = 0) -> str:
    """Readable type hint: 'list[Inner] | None', 'Literal['adam', 'sgd']'."""
    if depth > _MAX_DEPTH:
        return "..."
    if tp is None or tp is type(None):
        return "None"
    if tp is Ellipsis:
        return "..."
    if isinstance(tp, str):
        return tp
    if isinstance(tp, typing.ForwardRef):
        return tp.__forward_arg__
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if origin is typing.Annotated:
        return _type_name(args[0], depth + 1)
    if origin in _UNION_ORIGINS:
        return " | ".join(_type_name(a, depth + 1) for a in args)
    if origin is typing.Literal:
        return f"Literal[{', '.join(repr(a) for a in args)}]"
    if origin is not None:
        name = getattr(origin, "__name__", None) or repr(origin).replace("typing.", "")
        return f"{name}[{', '.join(_type_name(a, depth + 1) for a in args)}]" if args else name
    if isinstance(tp, type):
        return tp.__qualname__
    return repr(tp).replace("typing.", "")


def _class_source(cls: type) -> tuple:
    """(file, class line, {field: (line, col, source line)}), 0-based; (None, None, {}) if no source."""
    if cls in _class_source_cache:
        return _class_source_cache[cls]
    result: tuple = (None, None, {})
    try:
        file = inspect.getsourcefile(cls)
        lines, start = inspect.getsourcelines(cls)
        indented = bool(lines) and lines[0][:1].isspace()
        # a nested class is indented: parse it inside a dummy block instead of dedenting
        tree = ast.parse(("if 1:\n" if indented else "") + "".join(lines))
        body = tree.body[0].body if indented else tree.body
        cdef = next(n for n in body if isinstance(n, ast.ClassDef))
        offset = start - 1 - (1 if indented else 0)  # ast lines are 1-based
        fields = {}
        for stmt in cdef.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                text = lines[stmt.lineno - 1 - (1 if indented else 0)].strip()
                fields[stmt.target.id] = (offset + stmt.lineno - 1, stmt.col_offset, text)
        result = (file, offset + cdef.lineno - 1, fields)
    except Exception:  # noqa: BLE001 - classes made at runtime, missing source, odd syntax
        pass
    _class_source_cache[cls] = result
    return result


def _own_doc(cls: type) -> str | None:
    doc = cls.__dict__.get("__doc__")  # not inspect.getdoc: that falls back to BaseModel's docstring
    return inspect.cleandoc(doc) if isinstance(doc, str) and doc.strip() else None


def _field_target(cls: type, name: str, field: Any) -> dict:
    file = line = col = source = None
    for klass in cls.__mro__:  # the field may be declared on a base model
        k_file, _, k_fields = _class_source(klass)
        if name in k_fields:
            file, (line, col, source) = k_file, k_fields[name]
            break
    if PYDANTIC_V2:
        required = field.is_required()
    else:
        required = bool(getattr(field, "required", False))
    default = None
    if not required:
        factory = getattr(field, "default_factory", None)
        default = f"{getattr(factory, '__name__', 'factory')}()" if factory else repr(getattr(field, "default", None))
    description = getattr(field, "description", None) or getattr(getattr(field, "field_info", None), "description", None)
    alias = getattr(field, "alias", None)
    return {
        "kind": "field",
        "owner": cls.__qualname__,
        "name": name,
        "alias": alias if isinstance(alias, str) and alias != name else None,
        "type": _type_name(_annotation(field)),
        "required": required,
        "default": default,
        "description": description,
        "constraints": [repr(m) for m in getattr(field, "metadata", None) or []],
        "file": file,
        "line": line,
        "col": col,
        "source": source,
    }


def _model_target(obj: Any) -> dict:
    is_class = isinstance(obj, type)
    file, line, _ = _class_source(obj) if is_class else (None, None, {})
    return {
        "kind": "model",
        "owner": None,
        "name": f"{obj.__module__}.{obj.__qualname__}" if is_class else _type_name(obj),
        "type": _type_name(obj),
        "description": _own_doc(obj) if is_class else None,
        "file": file,
        "line": line,
        "col": 0,
    }


def field_info(text: str, model_spec: str, loader_spec: str | None, line: int, col: int) -> dict | None:
    """What is at (line, col): {"range": ..., "targets": [field or model info]}, or None."""
    if pydantic is None or yaml is None:
        return None
    lines = text.splitlines()
    if line < min(len(lines), _MODELINE_SCAN_LINES):
        m = _MODELINE.match(lines[line])
        if m and m.start(2) <= col <= m.end(2):
            try:
                obj = _import_object(m.group(2))
            except Exception:  # noqa: BLE001
                return None
            return {"range": {"start": [line, m.start(2)], "end": [line, m.end(2)]}, "targets": [_model_target(obj)]}
    try:
        target = _get_target(model_spec)
        loader_cls = _get_loader(loader_spec)
    except Exception:  # noqa: BLE001
        return None
    loader = loader_cls(text)
    try:
        root = loader.get_single_node()
    except yaml.YAMLError:
        return None
    finally:
        loader.dispose()
    found = _path_at(root, line, col) if root is not None else None
    if not found:
        return None
    path, node = found
    matches = _resolve_path(target.obj, path)
    if not matches:
        return None
    start, end = _node_range(node, lines or [""])
    return {
        "range": {"start": list(start), "end": list(end)},
        "targets": [_field_target(cls, name, field) for cls, name, field in matches],
    }


# --------------------------------------------------------------------------- #
# Completion: the model's fields (or a field's allowed values) at the cursor
# --------------------------------------------------------------------------- #
# A file being typed is rarely valid YAML, so the cursor's place in the document
# is worked out from the indentation of the lines above it instead of a parse.

_LINE_KEY = re.compile(r"""(?P<key>"[^"]*"|'[^']*'|[^\s#'"][^#]*?)\s*:(?:\s+(?P<value>.*))?$""")
_KEY_CONTEXT = re.compile(r"""^\s*(?:-\s+)*(?P<word>(?!-)[^\s:#'"]*)$""")
_VALUE_CONTEXT = re.compile(r"""^\s*(?:-\s+)*(?:"[^"]*"|'[^']*'|[^\s#'"][^#]*?)\s*:\s+(?P<word>[^\s#]*)$""")


class _Line(typing.NamedTuple):
    dashes: list  # columns of '- ' list markers
    key_col: int  # column where the content after the markers starts
    key: str | None
    value: str | None  # inline value after 'key:', comment removed; None if empty


def _unquote(s: str) -> str:
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"" else s


def _parse_line(text: str) -> _Line | None:
    stripped = text.lstrip(" ")
    if not stripped or stripped.startswith("#") or stripped.startswith(("---", "...")):
        return None
    col = len(text) - len(stripped)
    dashes, rest = [], stripped
    while rest == "-" or rest.startswith("- "):
        dashes.append(col)
        after = rest[1:]
        col += 1 + len(after) - len(after.lstrip(" "))
        rest = after.lstrip(" ")
    m = _LINE_KEY.match(rest) if rest else None
    if not m:
        return _Line(dashes, col, None, None)
    value = (m.group("value") or "").split(" #")[0].strip() or None
    return _Line(dashes, col, _unquote(m.group("key").strip()), value)


def _context_path(lines: list[str], line_no: int, cursor: _Line) -> list | None:
    """Path (keys, and 0 for list items) of the mapping the cursor line belongs to; None if unclear."""
    segs: list = []
    col, mode = cursor.key_col, "map"

    def enter(dashes):  # the mapping (or sequence) at `col` is an item of the sequences at these dashes
        nonlocal col, mode
        for d in reversed(dashes):
            segs.append(0)
            col, mode = d, "seq"

    enter(cursor.dashes)
    for i in range(line_no - 1, -1, -1):
        p = _parse_line(lines[i])
        if p is None:
            continue
        content = p.dashes[0] if p.dashes else p.key_col
        if mode == "map":
            if p.key is not None and p.key_col == col:  # a sibling key
                enter(p.dashes)
                continue
            if content >= col:  # inside a sibling
                continue
            if p.key is None or p.value is not None or p.key_col > col:
                return None
        else:  # a sequence whose '- ' markers are at `col`
            if col in p.dashes or content > col:  # a sibling item, or inside one
                continue
            if p.key is None or p.value is not None or p.key_col > col:
                return None
        segs.append(p.key)  # the key that owns the block we are in
        col, mode = p.key_col, "map"
        enter(p.dashes)
    return list(reversed(segs))


def _siblings(lines: list[str], line_no: int, cursor: _Line) -> list:
    """[(key, inline value)] of the other keys in the cursor's mapping."""
    out, col = [], cursor.key_col
    if not cursor.dashes:  # the mapping may have started above
        for i in range(line_no - 1, -1, -1):
            p = _parse_line(lines[i])
            if p is None:
                continue
            content = p.dashes[0] if p.dashes else p.key_col
            if p.key is not None and p.key_col == col:
                out.append((p.key, p.value))
                if p.dashes:  # the first key of this list item
                    break
            elif content < col:
                break
    for i in range(line_no + 1, len(lines)):
        p = _parse_line(lines[i])
        if p is None:
            continue
        content = p.dashes[0] if p.dashes else p.key_col
        if content < col or (p.dashes and content <= col):
            break
        if p.key is not None and p.key_col == col and not p.dashes:
            out.append((p.key, p.value))
    return out


_RESOLVER = None


def _scalar_node(text: str | None):
    """A ScalarNode with the tag PyYAML would give this inline text (for Literal matching)."""
    global _RESOLVER
    if text is None or text[:1] in "[{|>&*!":
        return None
    if text[:1] in "'\"":
        return yaml.ScalarNode("tag:yaml.org,2002:str", _unquote(text))
    if _RESOLVER is None:
        _RESOLVER = yaml.resolver.Resolver()
    return yaml.ScalarNode(_RESOLVER.resolve(yaml.ScalarNode, text, (True, False)), text)


def _yaml_text(value: Any) -> str:
    """How a Literal / Enum value is written in YAML, quoted if YAML would read it as something else."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        node = _scalar_node(value) if value else None
        if node is None or node.tag != "tag:yaml.org,2002:str" or value != value.strip() or ": " in value or " #" in value:
            return json.dumps(value)
        return value
    return str(value)


def _allowed_values(tp: Any) -> list:
    """YAML spellings of the values a type allows, for Literal / Enum / bool / Optional."""
    out: list = []
    for t in _expand(tp):
        if typing.get_origin(t) is typing.Literal:
            out.extend(_yaml_text(a) for a in typing.get_args(t))
        elif isinstance(t, type) and issubclass(t, enum.Enum):
            out.extend(_yaml_text(m.value) for m in t)
        elif t is bool:
            out.extend(["true", "false"])
    if out and _allows_none(tp):
        out.append("null")
    return list(dict.fromkeys(out))


def _allows_none(tp: Any, depth: int = 0) -> bool:
    if tp is type(None) or tp is None:
        return True
    origin = typing.get_origin(tp)
    if depth < _MAX_DEPTH and origin is typing.Annotated:
        return _allows_none(typing.get_args(tp)[0], depth + 1)
    if depth < _MAX_DEPTH and origin in _UNION_ORIGINS:
        return any(_allows_none(a, depth + 1) for a in typing.get_args(tp))
    return False


def _snippet_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("$", "\\$").replace("}", "\\}")


def _key_snippet(key: str, tp: Any) -> str:
    """Snippet inserted for a key: a choice for Literal / Enum / bool, a block for models and lists."""
    key = _snippet_escape(key)
    values = _allowed_values(tp)
    if values:
        choices = ",".join(_snippet_escape(v).replace(",", "\\,").replace("|", "\\|") for v in values)
        return f"{key}: ${{1|{choices}|}}"
    kinds = _expand(tp)
    if any(_fields_of(t) is not None or typing.get_origin(t) in _MAPPING_ORIGINS for t in kinds):
        return f"{key}:\n\t$0"
    if any(typing.get_origin(t) in _SEQUENCE_ORIGINS for t in kinds):
        return f"{key}:\n\t- $0"
    return f"{key}: $0"


def _field_doc(field: Any) -> str:
    parts = []
    description = getattr(field, "description", None) or getattr(getattr(field, "field_info", None), "description", None)
    if description:
        parts.append(description)
    return "\n\n".join(parts)


def _is_required(field: Any) -> bool:
    return field.is_required() if PYDANTIC_V2 else bool(getattr(field, "required", False))


def _value_items(tp: Any) -> list[dict]:
    return [{"label": v, "kind": "value", "detail": _type_name(tp), "insert": _snippet_escape(v), "sort": f"0{i:03d}"}
            for i, v in enumerate(_allowed_values(tp))]


def complete(text: str, model_spec: str, line: int, col: int) -> dict | None:
    """Completion items at (line, col): {"start": col where the typed word starts, "items": [...]}."""
    if pydantic is None or yaml is None:
        return None
    try:
        model = _get_target(model_spec).obj
    except Exception:  # noqa: BLE001
        return None
    lines = text.split("\n")
    if line >= len(lines):
        return None
    lines = [s.rstrip("\r") for s in lines]
    before = lines[line][:col]

    value_ctx = _VALUE_CONTEXT.match(before)
    if value_ctx:  # after 'key: ' -> the field's allowed values
        cursor = _parse_line(before)
        path = _context_path(lines, line, cursor) if cursor and cursor.key else None
        if path is None:
            return None
        current = [model]
        for seg in path:
            _, current = _step(current, seg, [])
        pairs = [(k, _scalar_node(v)) for k, v in _siblings(lines, line, cursor)]
        found, _ = _step(current, cursor.key, pairs)
        items = [item for _, _, field in found for item in _value_items(_annotation(field))]
        return {"start": value_ctx.start("word"), "items": items}

    key_ctx = _KEY_CONTEXT.match(before)
    if not key_ctx:
        return None
    cursor = _parse_line(before[: key_ctx.start("word")] + "k:")
    path = _context_path(lines, line, cursor) if cursor else None
    if path is None:
        return None
    current = [model]
    for seg in path:
        _, current = _step(current, seg, [])
    siblings = _siblings(lines, line, cursor)
    candidates = [c for t in current for c in _expand(t)]
    models = _narrow_models([c for c in candidates if _fields_of(c) is not None],
                            [(k, _scalar_node(v)) for k, v in siblings])
    present = {k for k, _ in siblings}
    items, seen = [], set()
    for cls in models:
        for name, field in (_fields_of(cls) or {}).items():
            alias = getattr(field, "alias", None)
            key = alias if isinstance(alias, str) and alias else name
            if key in present or name in present or key in seen:
                continue
            seen.add(key)
            ann = _annotation(field)
            required = _is_required(field)
            items.append({
                "label": key,
                "kind": "field",
                "detail": f"{_type_name(ann)}{'' if required else '  (optional)'}",
                "owner": cls.__qualname__,
                "documentation": _field_doc(field),
                "insert": _key_snippet(key, ann),
                "sort": f"{0 if required else 1}{len(items):03d}",  # required first, then declaration order
            })
    if cursor.dashes:  # a new list item can also be a plain value
        for tp in current:
            items.extend(_value_items(tp))
    return {"start": key_ctx.start("word"), "items": items}


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #

def _send(obj: dict) -> None:
    _PROTOCOL_OUT.write(json.dumps(obj) + "\n")
    _PROTOCOL_OUT.flush()


def main(argv: list[str]) -> None:
    global _PROTOCOL_OUT
    _PROTOCOL_OUT = sys.stdout
    sys.stdout = sys.stderr  # user prints during import/validation go to stderr

    for path in reversed(argv):
        if path and path not in sys.path:
            sys.path.insert(0, path)

    _send({
        "type": "ready",
        "python": sys.executable,
        "pydantic": getattr(pydantic, "VERSION", None),
        "pyyaml": getattr(yaml, "__version__", None),
    })

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        req_id = None
        try:
            req = json.loads(raw)
            req_id = req.get("id")
            op = req.get("op")
            if op == "ping":
                _send({"id": req_id, "pong": True})
            elif op == "validate":
                diags = validate(req["text"], req["model"], req.get("loader"))
                _send({"id": req_id, "diagnostics": diags})
            elif op == "types":
                tokens = type_tokens(req["text"], req["model"], req.get("loader"))
                _send({"id": req_id, "tokens": tokens})
            elif op == "info":
                info = field_info(req["text"], req["model"], req.get("loader"), req["line"], req["col"])
                _send({"id": req_id, "info": info})
            elif op == "complete":
                result = complete(req["text"], req["model"], req["line"], req["col"])
                _send({"id": req_id, "completion": result})
            else:
                _send({"id": req_id, "error": f"unknown op {op!r}"})
        except Exception:  # noqa: BLE001 - never let one bad request kill the worker
            _send({"id": req_id, "error": traceback.format_exc()})


if __name__ == "__main__":
    main(sys.argv[1:])
