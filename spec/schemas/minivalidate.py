"""Small JSON Schema validator for the Matricis v0 schemas.

It supports only the keywords that the schemas use. A schema with any other
keyword is an error. This way the validator never ignores a rule.
"""
import glob
import json
import os
import re

# Keywords that change validation.
RULES = {"type", "enum", "const", "required", "properties", "additionalProperties",
         "items", "maxItems", "maxLength", "pattern", "oneOf", "if", "then", "$ref",
         "minimum", "maximum"}
# Keywords that only describe or hold schemas.
ANNOTATIONS = {"$schema", "$id", "$defs", "title", "description"}
SCHEMA_DIR = os.path.dirname(os.path.abspath(__file__))


class SchemaError(Exception):
    """The schema uses a keyword or a value that the validator does not support."""


def check_schema(schema, path="#"):
    """Raise SchemaError when the schema uses an unsupported keyword."""
    if not isinstance(schema, dict):
        raise SchemaError(f"{path}: schema must be an object")
    for key in schema:
        if key not in RULES and key not in ANNOTATIONS:
            raise SchemaError(f"{path}: unsupported keyword {key!r}")
    if schema.get("additionalProperties", False) is not False:
        raise SchemaError(f"{path}: additionalProperties must be false")
    for key, sub in schema.get("properties", {}).items():
        check_schema(sub, f"{path}/properties/{key}")
    for key, sub in schema.get("$defs", {}).items():
        check_schema(sub, f"{path}/$defs/{key}")
    if "items" in schema:
        check_schema(schema["items"], f"{path}/items")
    for i, sub in enumerate(schema.get("oneOf", [])):
        check_schema(sub, f"{path}/oneOf/{i}")
    for key in ("if", "then"):
        if key in schema:
            check_schema(schema[key], f"{path}/{key}")


def load_registry(directory=SCHEMA_DIR):
    """Return a dict that maps $id to schema for each *.schema.json file."""
    registry = {}
    for name in sorted(glob.glob(os.path.join(directory, "*.schema.json"))):
        with open(name, encoding="utf-8") as handle:
            schema = json.load(handle)
        registry[schema["$id"]] = schema
    return registry


def _is_type(value, name):
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    raise SchemaError(f"unsupported type {name!r}")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _same(a, b):
    # JSON equality: True is not 1, and 0 is not False.
    return type(a) is type(b) and a == b if isinstance(a, bool) or isinstance(b, bool) else a == b


def _resolve(ref, root, registry):
    if ref.startswith("#/"):
        node = root
        for part in ref[2:].split("/"):
            node = node[part]
        return node, root
    if ref in registry:
        return registry[ref], registry[ref]
    base, _, fragment = ref.partition("#")
    if base in registry and fragment.startswith("/"):
        return _resolve("#" + fragment, registry[base], registry)
    raise SchemaError(f"cannot resolve $ref {ref!r}")


def errors(instance, schema, registry=None, root=None, path=""):
    """Return a list of error strings. An empty list means the instance is valid."""
    registry = load_registry() if registry is None else registry
    root = schema if root is None else root
    out = []
    here = path or "/"
    if "$ref" in schema:
        target, new_root = _resolve(schema["$ref"], root, registry)
        out += errors(instance, target, registry, new_root, path)
    if "type" in schema and not _is_type(instance, schema["type"]):
        return out + [f"{here}: expected type {schema['type']}"]
    if "enum" in schema and not any(_same(instance, v) for v in schema["enum"]):
        out.append(f"{here}: not in enum {schema['enum']}")
    if "const" in schema and not _same(instance, schema["const"]):
        out.append(f"{here}: must equal {schema['const']!r}")
    if isinstance(instance, str):
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            out.append(f"{here}: longer than {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            out.append(f"{here}: does not match {schema['pattern']}")
    if _is_number(instance):
        if "minimum" in schema and instance < schema["minimum"]:
            out.append(f"{here}: less than {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            out.append(f"{here}: more than {schema['maximum']}")
    if isinstance(instance, list):
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            out.append(f"{here}: more than {schema['maxItems']} items")
        if "items" in schema:
            for i, item in enumerate(instance):
                out += errors(item, schema["items"], registry, root, f"{path}/{i}")
    if isinstance(instance, dict):
        for name in schema.get("required", []):
            if name not in instance:
                out.append(f"{here}: missing required {name!r}")
        props = schema.get("properties", {})
        for name, value in instance.items():
            if name in props:
                out += errors(value, props[name], registry, root, f"{path}/{name}")
            elif schema.get("additionalProperties", True) is False:
                out.append(f"{here}: unexpected property {name!r}")
    if "oneOf" in schema:
        count = sum(1 for sub in schema["oneOf"] if not errors(instance, sub, registry, root, path))
        if count != 1:
            out.append(f"{here}: must match exactly one of oneOf, matched {count}")
    if "if" in schema and "then" in schema and not errors(instance, schema["if"], registry, root, path):
        out += errors(instance, schema["then"], registry, root, path)
    return out


def validate(instance, schema, registry=None):
    """Raise ValueError when the instance is invalid. Check the schema first."""
    check_schema(schema)
    found = errors(instance, schema, registry)
    if found:
        raise ValueError("; ".join(found))
