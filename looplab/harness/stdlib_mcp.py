"""Zero-dependency stdlib JSON-RPC 2.0 stdio MCP server fallback for `looplab harness-mcp`.

Why this exists (doc 87): in environments created without the `[ui]` extra (e.g. a minimal
`.venv-review` or CI/agent virtualenv), `mcp.server.fastmcp` is absent and `looplab harness-mcp`
previously crashed with `ModuleNotFoundError`, forcing external coding agents into raw HTTP polling
and bespoke scripts. This fallback speaks the Model Context Protocol (`2024-11-05` / `2025-03-26`)
over stdio using only the Python standard library whenever `mcp` is not installed.
"""
from __future__ import annotations

import inspect
import json
import math
import sys
import types
from typing import Any, Callable, Literal, Union, get_args, get_origin, get_type_hints


class StdlibToolAnnotations:
    """Drop-in stand-in for `mcp.types.ToolAnnotations`."""

    def __init__(self, *, title: str | None = None, readOnlyHint: bool | None = None,
                 destructiveHint: bool | None = None, idempotentHint: bool | None = None,
                 openWorldHint: bool | None = None) -> None:
        self.title = title
        self.readOnlyHint = readOnlyHint
        self.destructiveHint = destructiveHint
        self.idempotentHint = idempotentHint
        self.openWorldHint = openWorldHint

    def to_dict(self) -> dict[str, Any]:
        return {
            key: val
            for key, val in (
                ("title", self.title),
                ("readOnlyHint", self.readOnlyHint),
                ("destructiveHint", self.destructiveHint),
                ("idempotentHint", self.idempotentHint),
                ("openWorldHint", self.openWorldHint),
            )
            if val is not None
        }

    def model_dump(self, *, by_alias: bool = True, exclude_none: bool = True) -> dict[str, Any]:
        _ = by_alias
        if exclude_none:
            return self.to_dict()
        return {
            "title": self.title,
            "readOnlyHint": self.readOnlyHint,
            "destructiveHint": self.destructiveHint,
            "idempotentHint": self.idempotentHint,
            "openWorldHint": self.openWorldHint,
        }


class _StdlibToolSpec:
    def __init__(self, name: str, description: str, input_schema: dict[str, Any],
                 annotations: StdlibToolAnnotations | None = None) -> None:
        self.name = name
        self.description = description
        self.inputSchema = input_schema
        self.annotations = annotations


def _annotation_to_json_schema(tp: Any) -> dict[str, Any]:
    if tp is inspect.Parameter.empty or tp is Any:
        return {}
    origin = get_origin(tp)
    args = get_args(tp)
    if origin is Literal:
        vals = list(args)
        base: dict[str, Any] = {"enum": vals}
        if vals and all(type(v) is str for v in vals):
            base["type"] = "string"
        elif vals and all(type(v) is int for v in vals):
            base["type"] = "integer"
        return base
    if origin in (Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        allows_none = len(non_none) != len(args)
        if len(non_none) == 1:
            sub = _annotation_to_json_schema(non_none[0])
            if allows_none and "type" in sub and isinstance(sub["type"], str):
                sub = {**sub, "anyOf": [{"type": sub["type"]}, {"type": "null"}]}
                sub.pop("type", None)
            return sub
        return {"anyOf": [_annotation_to_json_schema(a) for a in args]}
    if tp is type(None):
        return {"type": "null"}
    if tp is bool:
        return {"type": "boolean"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    if tp is str:
        return {"type": "string"}
    if tp is dict or origin is dict:
        return {"type": "object"}
    if tp is list or origin is list:
        item_schema = _annotation_to_json_schema(args[0]) if args else {}
        return {"type": "array", "items": item_schema or {"type": "string"}}
    return {}


def _function_input_schema(fn: Callable[..., Any]) -> dict[str, Any]:
    sig = inspect.signature(fn)
    try:
        hints = get_type_hints(fn)
    except (NameError, TypeError, ValueError, AttributeError):
        hints = {}
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        ann = hints.get(name, param.annotation)
        prop = _annotation_to_json_schema(ann)
        if param.default is not inspect.Parameter.empty:
            if param.default is None or isinstance(param.default, (bool, int, float, str, list, dict)):
                prop = {**prop, "default": param.default}
        else:
            required.append(name)
        properties[name] = prop
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _error(code: int, message: str, req_id: Any = None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


class StdlibMcpServer:
    """Minimal MCP-compliant JSON-RPC 2.0 stdio server using only Python's standard library."""

    protocol_version = "2024-11-05"

    def __init__(self, name: str, *, instructions: str = "", version: str = "0.1.0") -> None:
        self.name = name
        self.instructions = instructions
        self.version = version
        self._tools: dict[str, dict[str, Any]] = {}

    @property
    def tools(self) -> dict[str, dict[str, Any]]:
        return dict(self._tools)

    def tool(self, name: str | None = None, *, description: str | None = None,
             annotations: Any = None) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = name or fn.__name__
            doc = description if description is not None else (inspect.getdoc(fn) or "")
            ann_dict = (annotations.to_dict() if hasattr(annotations, "to_dict")
                        else annotations.model_dump(exclude_none=True)
                        if hasattr(annotations, "model_dump") else None)
            entry: dict[str, Any] = {
                "name": tool_name,
                "description": doc,
                "inputSchema": _function_input_schema(fn),
                "fn": fn,
                "annotations_obj": annotations,
            }
            if ann_dict:
                entry["annotations"] = ann_dict
            self._tools[tool_name] = entry
            return fn

        return decorator

    async def list_tools(self) -> list[_StdlibToolSpec]:
        return [
            _StdlibToolSpec(
                entry["name"],
                entry["description"],
                entry["inputSchema"],
                entry.get("annotations_obj"),
            )
            for entry in self._tools.values()
        ]

    def list_tools_payload(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for entry in self._tools.values():
            item = {
                "name": entry["name"],
                "description": entry["description"],
                "inputSchema": entry["inputSchema"],
            }
            if "annotations" in entry:
                item["annotations"] = entry["annotations"]
            out.append(item)
        return out

    def call_tool_sync(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        entry = self._tools.get(name)
        if entry is None:
            raise KeyError(f"Unknown MCP tool: {name!r}")
        args = dict(arguments or {})
        result = entry["fn"](**args)
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": result if isinstance(result, dict) else {"result": result},
            "isError": False,
        }

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.call_tool_sync(name, arguments)

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return _error(-32600, "Invalid JSON-RPC 2.0 request")
        method = msg.get("method")
        req_id = msg.get("id")
        if (msg.get("jsonrpc") != "2.0" or not isinstance(method, str)
                or (req_id is not None and type(req_id) not in (str, int, float))
                or (type(req_id) is float and not math.isfinite(req_id))):
            return _error(-32600, "Invalid JSON-RPC 2.0 request")
        if "id" not in msg:
            return None
        if method in ("initialize", "ping", "tools/list", "tools/call"):
            if "params" in msg and not isinstance(msg["params"], dict):
                return _error(-32602, "MCP params must be an object", req_id)
        params = msg.get("params", {})
        if method == "initialize":
            client_proto = params.get("protocolVersion")
            negotiated = (client_proto if client_proto in ("2024-11-05", "2025-03-26", "2025-06-18")
                          else self.protocol_version)
            result: dict[str, Any] = {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "version": self.version},
            }
            if self.instructions:
                result["instructions"] = self.instructions
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.list_tools_payload()}}
        if method == "tools/call":
            tool_name = params.get("name")
            tool_args = params.get("arguments")
            if not isinstance(tool_name, str) or not tool_name:
                return {"jsonrpc": "2.0", "id": req_id,
                        "error": {"code": -32602, "message": "tools/call requires a string `name`"}}
            if tool_args is not None and not isinstance(tool_args, dict):
                return {"jsonrpc": "2.0", "id": req_id,
                        "error": {"code": -32602, "message": "tools/call `arguments` must be an object"}}
            if tool_name not in self._tools:
                return {"jsonrpc": "2.0", "id": req_id,
                        "error": {"code": -32602, "message": f"Unknown tool: {tool_name}"}}
            try:
                payload = self.call_tool_sync(tool_name, tool_args)
            except Exception as exc:  # noqa: BLE001 — MCP tool execution errors report as isError=true content
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                        "isError": True,
                    },
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": payload}
        return {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"}}

    def run(self, transport: str = "stdio", *, stdin: Any = None, stdout: Any = None) -> None:
        if transport != "stdio":
            raise ValueError(f"StdlibMcpServer supports only stdio transport, got {transport!r}")
        in_stream = stdin if stdin is not None else getattr(sys.stdin, "buffer", sys.stdin)
        out_stream = stdout if stdout is not None else getattr(sys.stdout, "buffer", sys.stdout)
        binary_in = hasattr(in_stream, "readline") and isinstance(in_stream.read(0), bytes)
        binary_out = isinstance(b"", bytes) and hasattr(out_stream, "write") and not hasattr(out_stream, "encoding")

        def _write_reply(reply: dict[str, Any], framed: bool) -> None:
            encoded = json.dumps(reply, allow_nan=False).encode("utf-8")
            if framed:
                header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
                if binary_out:
                    out_stream.write(header + encoded)
                else:
                    out_stream.write((header + encoded).decode("utf-8"))
            else:
                if binary_out:
                    out_stream.write(encoded + b"\n")
                else:
                    out_stream.write(encoded.decode("utf-8") + "\n")
            out_stream.flush()

        # MCP uses newline-delimited UTF-8. Retain the legacy byte-framed
        # input, with a bound on lengths before asking the stream to allocate.
        max_frame = 16 * 1024 * 1024
        try:
            while True:
                raw_line = in_stream.readline()
                if not raw_line:
                    return
                stripped = raw_line.strip()
                if not stripped:
                    continue
                prefix = b"content-length:" if binary_in else "content-length:"
                framed = stripped.lower().startswith(prefix)
                payload = stripped
                if framed:
                    try:
                        length = int(stripped[len(prefix):])
                    except ValueError:
                        length = -1
                    if not 0 <= length <= max_frame:
                        _write_reply(_error(-32700, "Invalid Content-Length"), True)
                        continue
                    while True:
                        header = in_stream.readline()
                        if not header:
                            _write_reply(_error(-32700, "Incomplete frame"), True)
                            return
                        if not header.strip():
                            break
                    if binary_in:
                        payload = in_stream.read(length)
                    else:
                        # Text readers count characters. Content-Length counts UTF-8 bytes.
                        parts = []
                        remaining = length
                        while remaining > 0 and (char := in_stream.read(1)):
                            parts.append(char)
                            remaining -= len(char.encode("utf-8", "surrogatepass"))
                        payload = "".join(parts)
                    size = len(payload) if binary_in else len(payload.encode("utf-8", "surrogatepass"))
                    if size != length:
                        _write_reply(_error(-32700, "Incomplete frame"), True)
                        if size < length:
                            return
                        continue
                try:
                    decoded = payload.decode("utf-8") if binary_in else payload
                    msg = json.loads(decoded, parse_constant=_reject_json_constant)
                except (ValueError, RecursionError):
                    _write_reply(_error(-32700, "Parse error"), framed)
                    continue
                reply = self.handle_message(msg)
                if reply is not None:
                    try:
                        _write_reply(reply, framed)
                    except (ValueError, TypeError, RecursionError):
                        _write_reply(_error(-32603, "Response is not JSON serializable", reply["id"]), framed)
        except (BrokenPipeError, ConnectionResetError):
            return
