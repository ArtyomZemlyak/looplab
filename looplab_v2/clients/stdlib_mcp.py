"""Newline-delimited JSON-RPC 2.0 MCP server using only the Python standard library."""

from __future__ import annotations

import json
import sys
from typing import TextIO

from looplab_v2.clients.sdk import LoopLabClient, MAX_COMMAND_BYTES
from looplab_v2.protocol import SCHEMA_VERSION
from looplab_v2.protocol.dto import canonical_json
from looplab_v2.protocol.schema_gen import mcp_tools

_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_TOOLS = frozenset(tool["name"] for tool in mcp_tools())


def _error(request_id: object, code: int, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class MCPServer:
    def __init__(self, client: LoopLabClient) -> None:
        self.client = client

    def handle(self, request: object) -> dict[str, object] | None:
        if not isinstance(request, dict):
            return _error(None, -32600, "Invalid Request")
        request_id = request.get("id")
        use_id = type(request_id) in {str, int} or request_id is None
        method = request.get("method")
        if request.get("jsonrpc") != "2.0" or not isinstance(method, str) or not use_id:
            return _error(request_id if use_id else None, -32600, "Invalid Request")
        if "id" not in request:
            return None
        params = request.get("params", {})
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Invalid params")
        if method == "initialize":
            version = params.get("protocolVersion")
            result = {
                "protocolVersion": version if version in _VERSIONS else _VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "looplab", "version": SCHEMA_VERSION},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": mcp_tools()}
        elif method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments", {})
            if not isinstance(name, str) or name not in _TOOLS or not isinstance(arguments, dict):
                return _error(request_id, -32602, "Unknown tool or invalid tool arguments")
            reply = self.client.invoke(name, arguments, prepare=False)
            try:
                body = canonical_json(reply.body).decode()
            except (TypeError, ValueError, RecursionError):
                return _error(request_id, -32603, "Tool response could not be encoded")
            result = {
                "content": [{"type": "text", "text": body}],
                "structuredContent": reply.body,
                "isError": reply.status >= 400,
            }
        else:
            return _error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def handle_line(self, line: str) -> dict[str, object] | None:
        try:
            if len(line.encode("utf-8")) > MAX_COMMAND_BYTES:
                return _error(None, -32600, "Request too large")
            request = json.loads(line)
            canonical_json(request)
        except (ValueError, RecursionError):
            return _error(None, -32700, "Parse error")
        return self.handle(request)

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        source, target = stdin or sys.stdin, stdout or sys.stdout
        while line := source.readline(MAX_COMMAND_BYTES + 1):
            if len(line) > MAX_COMMAND_BYTES and not line.endswith("\n"):
                tail = line
                while tail and not tail.endswith("\n"):
                    tail = source.readline(MAX_COMMAND_BYTES + 1)
                response = _error(None, -32600, "Request too large")
            else:
                response = self.handle_line(line)
            if response is not None:
                target.write(canonical_json(response).decode() + "\n")
                target.flush()


def main() -> int:
    from looplab_v2.clients.cli import client_from_environment

    MCPServer(client_from_environment()).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
