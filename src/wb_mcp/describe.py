"""Derive public operation help from the registered Pydantic input schema."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError


def schema_help(
    schema: dict[str, Any],
    model: type[BaseModel],
    example: dict[str, Any],
    *,
    wrapped: bool,
) -> dict[str, Any]:
    payload = schema["properties"]["payload"] if wrapped else schema
    definitions = schema.get("$defs", {})
    enums: dict[str, Any] = {}
    defaults: dict[str, Any] = {}

    def resolve(node: dict[str, Any]) -> dict[str, Any]:
        return {**definitions.get(node.get("$ref", "").rsplit("/", 1)[-1], {}), **node}

    def collect(
        node: dict[str, Any], path: str = "", seen: tuple[str, ...] = ()
    ) -> None:
        reference = node.get("$ref")
        if reference and reference in seen:
            return
        node = resolve(node)
        if "enum" in node:
            enums[path] = node["enum"]
        if "default" in node:
            defaults[path] = node["default"]
        for key, value in node.get("properties", {}).items():
            collect(
                value,
                f"{path}.{key}" if path else key,
                (*seen, reference) if reference else seen,
            )
        if "items" in node:
            collect(node["items"], path + "[]", seen)
        for branch in node.get("anyOf", []) + node.get("oneOf", []):
            collect(branch, path, seen)

    collect(payload)
    for name, field in model.model_fields.items():
        if field.default_factory is not None:
            defaults[field.alias or name] = TypeAdapter(Any).dump_python(
                field.get_default(call_default_factory=True), mode="json", by_alias=True
            )

    def sample(node: dict[str, Any], path: str = "") -> Any:
        node = resolve(node)
        if node.get("examples"):
            return node["examples"][0]
        if path in defaults:
            return defaults[path]
        if "const" in node:
            return node["const"]
        if "enum" in node:
            return node["enum"][0]
        if node.get("anyOf") or node.get("oneOf"):
            return sample(
                next(
                    branch
                    for branch in node.get("anyOf", node.get("oneOf", []))
                    if branch.get("type") != "null"
                ),
                path,
            )
        kind = node.get("type")
        if kind == "object":
            return {
                key: sample(node["properties"][key], f"{path}.{key}" if path else key)
                for key in node.get("required", [])
            }
        if kind == "array":
            return [
                sample(node.get("items", {}), path + "[]")
                for _ in range(max(1, node.get("minItems", 0)))
            ]
        if kind in {"number", "integer"}:
            return max(1, node.get("minimum", 1), node.get("exclusiveMinimum", 0) + 1)
        if kind == "boolean":
            return True
        if node.get("format") == "date":
            return datetime.now(UTC).date().isoformat()
        return "example".ljust(node.get("minLength", 1), "x")

    example = deepcopy(example)
    values = example.setdefault("payload", {}) if wrapped else example
    for key in payload.get("required", []):
        values.setdefault(key, sample(payload["properties"][key], key))
    clean = {
        key: value
        for key, value in values.items()
        if key not in {"detail", "max_bytes", "dry_run"}
    }
    try:
        model.model_validate(clean)
    except ValidationError:
        values = sample(payload)
        model.model_validate(values)
        example = {"payload": values} if wrapped else values
    required = payload.get("required", [])
    return {
        "required_payload_keys": required,
        "optional_payload_keys": sorted(
            set(payload.get("properties", {})) - set(required)
        ),
        "enums": enums,
        "defaults": defaults,
        "input_schema": schema,
        "example_call": example,
        "example": example,
    }
