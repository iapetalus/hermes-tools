"""A deliberately small JSON-schema validator.

Only the keywords used by the tool definitions are implemented.  Invalid input
raises :class:`InvalidArguments`; the registry turns that into a clean tool
error without leaking Python internals.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any


class InvalidArguments(Exception):
    """The agent supplied arguments that do not match the tool schema."""


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return False


def _check_type(value: Any, expected: Any, path: str) -> None:
    options = expected if isinstance(expected, list) else [expected]
    if not any(_type_matches(value, option) for option in options):
        names = " or ".join(str(option) for option in options)
        raise InvalidArguments(f"{path} must be of type {names}")


def _check_value(value: Any, schema: dict[str, Any], path: str) -> None:
    if "type" in schema:
        _check_type(value, schema["type"], path)

    if "enum" in schema and value not in schema["enum"]:
        allowed = ", ".join(repr(item) for item in schema["enum"])
        raise InvalidArguments(f"{path} must be one of: {allowed}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise InvalidArguments(f"{path} is too short")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise InvalidArguments(f"{path} is too long")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise InvalidArguments(f"{path} has an invalid format")

    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise InvalidArguments(f"{path} must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise InvalidArguments(f"{path} must be <= {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            raise InvalidArguments(f"{path} must be > {schema['exclusiveMinimum']}")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise InvalidArguments(f"{path} has too few items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise InvalidArguments(f"{path} has too many items")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                _check_value(item, item_schema, f"{path}[{index}]")

    if isinstance(value, dict):
        _check_object(value, schema, path)


def _check_object(value: dict[str, Any], schema: dict[str, Any], path: str) -> None:
    properties = schema.get("properties", {})
    if schema.get("additionalProperties") is False:
        for name in value:
            if name not in properties:
                raise InvalidArguments(f"unknown argument: {path + '.' if path else ''}{name}")

    for name in schema.get("required", []):
        if name not in value or value[name] is None:
            raise InvalidArguments(f"missing required argument: {path + '.' if path else ''}{name}")

    required_names = set(schema.get("required", []))
    for name, item in value.items():
        if (
            item is None
            and name in properties
            and name not in required_names
        ):
            continue
        if name in properties:
            _check_value(item, properties[name], f"{path + '.' if path else ''}{name}")


def strip_optional_nulls(
    schema: dict[str, Any], arguments: Any
) -> Any:
    """Drop nulls for optional properties before schema validation."""
    if not isinstance(arguments, dict):
        return arguments
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))
    return {
        name: value
        for name, value in arguments.items()
        if not (
            value is None and name in properties and name not in required
        )
    }


def validate_arguments(schema: dict[str, Any], arguments: Any) -> None:
    """Validate ``arguments`` against a tool's root object schema."""
    if not isinstance(arguments, dict):
        raise InvalidArguments("arguments must be a JSON object")
    _check_object(arguments, schema, "")
