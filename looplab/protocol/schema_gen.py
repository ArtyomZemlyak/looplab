"""Generate JSON Schema, OpenAPI 3.1, and MCP definitions from the command models."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import MISSING
from enum import StrEnum
from types import UnionType
from typing import Annotated, Literal, Union, get_args, get_origin

from looplab.protocol import SCHEMA_VERSION
from looplab.protocol.commands import (
    COMMANDS, NextCommand, StartCommand, SubmitCommand, WaitCommand, request_fields, verb_spec,
)
from looplab.protocol.dto import FrozenDTO, to_wire
from looplab.protocol.errors import HTTP_STATUS

_DRAFT = "https://json-schema.org/draft/2020-12/schema"


def _schema(model: object) -> dict[str, object]:
    origin, args = get_origin(model), get_args(model)
    if origin is Annotated:
        return {**_schema(args[0]), **dict(args[1:])}
    if origin in (UnionType, Union):
        union = "oneOf" if model == SubmitCommand or args == (NextCommand, WaitCommand) else "anyOf"
        return {union: [_schema(t) for t in args]}
    if origin is Literal:
        if len(args) == 1:
            return {"const": args[0]}
        return {"enum": list(args)}
    if origin is tuple:
        return {"type": "array", "items": _schema(args[0])}
    if origin is Mapping:
        if args and args[1] is not object:
            return {"type": "object", "additionalProperties": _schema(args[1])}
        return {"type": "object"}
    if isinstance(model, type) and issubclass(model, StrEnum):
        return {"type": "string", "enum": [value.value for value in model]}
    if isinstance(model, type) and issubclass(model, FrozenDTO):
        properties, required = {}, []
        for item, annotation, is_required in request_fields(model):
            spec = _schema(annotation)
            if is_required:
                required.append(item.name)
            elif item.default is not MISSING:
                spec["default"] = to_wire(item.default)
            properties[item.name] = spec
        result = {"type": "object", "properties": properties, "additionalProperties": False}
        if required:
            result["required"] = required
        if model is StartCommand:
            result["oneOf"] = [
                {
                    "required": ["study_id"],
                    "properties": {"study_id": {"type": "string"}, "create_spec": {"type": "null"}},
                },
                {
                    "required": ["create_spec", "domain"],
                    "properties": {
                        "create_spec": {"type": "object"}, "domain": {"type": "string"}, "study_id": {"type": "null"},
                    },
                },
            ]
        return result
    return {"type": {str: "string", int: "integer", float: "number", bool: "boolean", type(None): "null"}[model]}


def command_schema(verb: str) -> dict[str, object]:
    return {"$schema": _DRAFT, "title": verb, **_schema(verb_spec(verb).request)}


def json_schema() -> dict[str, object]:
    """A discriminated command envelope suitable for golden transport fixtures."""
    return {
        "$schema": _DRAFT,
        "title": SCHEMA_VERSION,
        "oneOf": [
            {
                "type": "object",
                "properties": {"verb": {"const": verb}, "arguments": _schema(spec.request)},
                "required": ["verb", "arguments"],
                "additionalProperties": False,
            }
            for verb, spec in COMMANDS.items()
        ],
    }


def openapi_schema() -> dict[str, object]:
    responses = {"200": {"description": "Command receipt or read projection"}}
    for status in sorted(set(HTTP_STATUS.values())):
        responses[str(status)] = {
            "description": "Structured protocol refusal",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorDetail"}}},
        }
    return {
        "openapi": "3.1.0",
        "info": {"title": "LoopLab", "version": SCHEMA_VERSION},
        "paths": {
            f"/v1/{verb}": {
                "post": {
                    "operationId": verb,
                    "description": spec.description,
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": _schema(spec.request)}},
                    },
                    "responses": deepcopy(responses),
                },
            }
            for verb, spec in COMMANDS.items()
        },
        "components": {"schemas": {
            "ErrorDetail": {
                "type": "object",
                "properties": {
                    "code": {"enum": [code.value for code in HTTP_STATUS]},
                    "message": {"type": "string"},
                    "retryable": {"type": "boolean"},
                    **{name: {"type": ["string", "null"]} for name in ("guard_id", "evidence_ref", "owner_override")},
                },
                "required": ["code", "message", "retryable"],
            },
        }},
    }


def mcp_tools() -> list[dict[str, object]]:
    # MCP requires an object at the root even when it contains a discriminated union.
    return [
        {"name": verb, "description": spec.description,
         "inputSchema": {"type": "object", **_schema(spec.request)}}
        for verb, spec in COMMANDS.items()
    ]
