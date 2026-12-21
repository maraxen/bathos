"""Pure-stdlib JSON Schema Draft 2020-12 subset validator over cisternal-core schemas."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from cisternal_core.schemas import SCHEMA_NAMES, load_schema


@dataclass(frozen=True)
class ValidationErrorItem:
    """Single schema validation failure."""

    path: str
    keyword: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "keyword": self.keyword, "message": self.message}


@dataclass(frozen=True)
class SchemaValidationResult:
    """Result of validating a JSON document against a cisternal-core schema."""

    schema_name: str
    valid: bool
    errors: tuple[ValidationErrorItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_name": self.schema_name,
            "valid": self.valid,
            "errors": [e.to_dict() for e in self.errors],
        }


def _json_equal(a: Any, b: Any) -> bool:
    """Strict JSON value equality (distinguishing bool from int)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        if set(a.keys()) != set(b.keys()):
            return False
        return all(_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b, strict=True))
    return type(a) is type(b) and a == b


def _matches_type(value: Any, json_type: str) -> bool:
    if json_type == "null":
        return value is None
    if json_type == "boolean":
        return isinstance(value, bool)
    if json_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if json_type == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    if json_type == "string":
        return isinstance(value, str)
    if json_type == "array":
        return isinstance(value, list)
    if json_type == "object":
        return isinstance(value, Mapping)
    return True


def _ecma_to_python_regex(pattern: str) -> re.Pattern[str]:
    """Convert unescaped ^ and $ outside character classes to Python \\A and \\Z."""
    out: list[str] = []
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 < n:
                out.append(ch)
                out.append(pattern[i + 1])
                i += 2
                continue
            out.append(ch)
            i += 1
            continue
        if ch == "[" and not in_class:
            in_class = True
            out.append(ch)
            i += 1
            continue
        if ch == "]" and in_class:
            in_class = False
            out.append(ch)
            i += 1
            continue
        if not in_class and ch == "^":
            out.append(r"\A")
            i += 1
            continue
        if not in_class and ch == "$":
            out.append(r"\Z")
            i += 1
            continue
        out.append(ch)
        i += 1
    try:
        return re.compile("".join(out))
    except re.error:
        return re.compile(pattern)


def _resolve_pointer(root_schema: Mapping[str, Any], ref: str) -> Mapping[str, Any]:
    if not ref.startswith("#"):
        raise ValueError(f"External $ref is not supported in stdlib validator: {ref!r}")
    if ref == "#":
        return root_schema
    parts = ref[2:].split("/") if ref.startswith("#/") else ref[1:].split("/")
    cur: Any = root_schema
    for raw_part in parts:
        token = unquote(raw_part).replace("~1", "/").replace("~0", "~")
        if isinstance(cur, Mapping) and token in cur:
            cur = cur[token]
        elif isinstance(cur, Sequence) and not isinstance(cur, (str, bytes)):
            cur = cur[int(token)]
        else:
            raise KeyError(f"Unresolvable JSON pointer {ref!r} at {token!r}")
    if not isinstance(cur, Mapping):
        raise ValueError(f"Resolved $ref {ref!r} is not a schema object")
    return cur


def _format_path(path: tuple[str | int, ...]) -> str:
    if not path:
        return "$"
    out = ["$"]
    for seg in path:
        if isinstance(seg, int):
            out.append(f"[{seg}]")
        else:
            out.append(f".{seg}")
    return "".join(out)


def _validate_node(
    instance: Any,
    schema: Mapping[str, Any] | bool,
    root_schema: Mapping[str, Any],
    path: tuple[str | int, ...],
    errors: list[ValidationErrorItem],
) -> None:
    if isinstance(schema, bool):
        if not schema:
            errors.append(
                ValidationErrorItem(
                    _format_path(path), "false_schema", "value disallowed by false schema"
                )
            )
        return

    if "$ref" in schema:
        target = _resolve_pointer(root_schema, str(schema["$ref"]))
        _validate_node(instance, target, root_schema, path, errors)

    if "type" in schema:
        t_spec = schema["type"]
        allowed = (t_spec,) if isinstance(t_spec, str) else tuple(t_spec)
        if not any(_matches_type(instance, t) for t in allowed):
            errors.append(
                ValidationErrorItem(
                    _format_path(path),
                    "type",
                    f"expected type {t_spec!r}, got {type(instance).__name__}",
                )
            )
            # Subsequent type-specific keywords only cause noisy duplicates.
            return

    if "const" in schema and not _json_equal(instance, schema["const"]):
        errors.append(
            ValidationErrorItem(
                _format_path(path),
                "const",
                f"expected constant {schema['const']!r}, got {instance!r}",
            )
        )

    if "enum" in schema:
        choices = schema["enum"]
        if not any(_json_equal(instance, c) for c in choices):
            errors.append(
                ValidationErrorItem(
                    _format_path(path),
                    "enum",
                    f"value {instance!r} not in enum {choices!r}",
                )
            )

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < int(schema["minLength"]):
            errors.append(
                ValidationErrorItem(
                    _format_path(path),
                    "minLength",
                    f"string length {len(instance)} < minLength {schema['minLength']}",
                )
            )
        if "pattern" in schema:
            pat = str(schema["pattern"])
            if _ecma_to_python_regex(pat).search(instance) is None:
                errors.append(
                    ValidationErrorItem(
                        _format_path(path),
                        "pattern",
                        f"string {instance!r} does not match pattern {pat!r}",
                    )
                )

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(
                ValidationErrorItem(
                    _format_path(path),
                    "minimum",
                    f"value {instance!r} < minimum {schema['minimum']!r}",
                )
            )
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            errors.append(
                ValidationErrorItem(
                    _format_path(path),
                    "exclusiveMinimum",
                    f"value {instance!r} <= exclusiveMinimum {schema['exclusiveMinimum']!r}",
                )
            )

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < int(schema["minItems"]):
            errors.append(
                ValidationErrorItem(
                    _format_path(path),
                    "minItems",
                    f"array length {len(instance)} < minItems {schema['minItems']}",
                )
            )
        if "items" in schema:
            item_schema = schema["items"]
            for idx, item in enumerate(instance):
                _validate_node(item, item_schema, root_schema, (*path, idx), errors)

    if isinstance(instance, Mapping):
        if "minProperties" in schema and len(instance) < int(schema["minProperties"]):
            errors.append(
                ValidationErrorItem(
                    _format_path(path),
                    "minProperties",
                    f"object has {len(instance)} properties < minProperties {schema['minProperties']}",
                )
            )
        if "required" in schema:
            for req in schema["required"]:
                if req not in instance:
                    errors.append(
                        ValidationErrorItem(
                            _format_path((*path, req)),
                            "required",
                            f"missing required property {req!r}",
                        )
                    )
        if "propertyNames" in schema:
            pname_schema = schema["propertyNames"]
            for key in instance:
                _validate_node(key, pname_schema, root_schema, (*path, f"<key:{key}>"), errors)

        props = schema.get("properties")
        prop_map = props if isinstance(props, Mapping) else {}
        for key, val in instance.items():
            if key in prop_map:
                _validate_node(val, prop_map[key], root_schema, (*path, key), errors)
            elif "additionalProperties" in schema:
                ap = schema["additionalProperties"]
                if ap is False:
                    errors.append(
                        ValidationErrorItem(
                            _format_path((*path, key)),
                            "additionalProperties",
                            f"unexpected property {key!r}",
                        )
                    )
                elif isinstance(ap, Mapping):
                    _validate_node(val, ap, root_schema, (*path, key), errors)

    if "allOf" in schema:
        for sub in schema["allOf"]:
            _validate_node(instance, sub, root_schema, path, errors)

    if "anyOf" in schema:
        branch_ok = False
        for sub in schema["anyOf"]:
            sub_errors: list[ValidationErrorItem] = []
            _validate_node(instance, sub, root_schema, path, sub_errors)
            if not sub_errors:
                branch_ok = True
                break
        if not branch_ok:
            errors.append(
                ValidationErrorItem(
                    _format_path(path),
                    "anyOf",
                    "value matched none of the anyOf subschemas",
                )
            )

    if "oneOf" in schema:
        matches = 0
        for sub in schema["oneOf"]:
            sub_errors = []
            _validate_node(instance, sub, root_schema, path, sub_errors)
            if not sub_errors:
                matches += 1
        if matches != 1:
            errors.append(
                ValidationErrorItem(
                    _format_path(path),
                    "oneOf",
                    f"expected exactly 1 matching oneOf subschema, got {matches}",
                )
            )

    if "not" in schema:
        not_errors: list[ValidationErrorItem] = []
        _validate_node(instance, schema["not"], root_schema, path, not_errors)
        if not not_errors:
            errors.append(
                ValidationErrorItem(
                    _format_path(path),
                    "not",
                    "value matched forbidden 'not' subschema",
                )
            )

    if "if" in schema and ("then" in schema or "else" in schema):
        if_errors: list[ValidationErrorItem] = []
        _validate_node(instance, schema["if"], root_schema, path, if_errors)
        if not if_errors:
            if "then" in schema:
                _validate_node(instance, schema["then"], root_schema, path, errors)
        elif "else" in schema:
            _validate_node(instance, schema["else"], root_schema, path, errors)


def validate_schema_object(
    instance: Any,
    schema: Mapping[str, Any],
    *,
    schema_name: str = "<inline>",
) -> SchemaValidationResult:
    """Validate *instance* against an in-memory JSON Schema object."""
    errors: list[ValidationErrorItem] = []
    _validate_node(instance, schema, schema, (), errors)
    return SchemaValidationResult(
        schema_name=schema_name,
        valid=len(errors) == 0,
        errors=tuple(errors),
    )


def validate_against_schema(instance: Any, schema_name: str) -> SchemaValidationResult:
    """Validate *instance* against a named schema bundled in ``cisternal_core.schemas``."""
    if schema_name not in SCHEMA_NAMES:
        raise ValueError(f"Unknown schema {schema_name!r}; expected one of {SCHEMA_NAMES}")
    schema = load_schema(schema_name)
    return validate_schema_object(instance, schema, schema_name=schema_name)


def validate_declaration_schema(data: Any) -> SchemaValidationResult:
    return validate_against_schema(data, "parity_declaration.v1.json")


def validate_cell_evidence_schema(data: Any) -> SchemaValidationResult:
    return validate_against_schema(data, "cell_evidence.v1.json")


def validate_result_schema(data: Any) -> SchemaValidationResult:
    return validate_against_schema(data, "parity_result.v1.json")


def validate_report_schema(data: Any) -> SchemaValidationResult:
    return validate_against_schema(data, "parity_report.v1.json")
