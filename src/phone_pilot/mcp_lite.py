"""A small MCP server with no dependencies: JSON-RPC 2.0 over stdio or Streamable HTTP.

It implements only what phone-pilot needs: initialize, ping, tools/list and tools/call. Keeping
it dependency-free means it installs in seconds in Termux on a phone, where the official SDK's
compiled dependencies (pydantic-core, rpds-py) would need a Rust toolchain.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

log = logging.getLogger("phone_pilot")

# Handshake-era protocol revisions, newest first. Newer clients probe `server/discover` first and
# fall back to `initialize` when it's unknown, which is what happens here.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = (
    -32700, -32600, -32601, -32602, -32603,
)
MAX_BODY = 4 * 1024 * 1024


class ToolFailure(Exception):
    """An anticipated failure; its message is shown to the model as an error result."""


@dataclass
class Tool:
    name: str
    title: str
    description: str
    handler: Callable[..., list[dict]]
    params: dict[str, dict] = field(default_factory=dict)  # JSON Schema per argument
    required: tuple[str, ...] = ()
    read_only: bool = False
    destructive: bool = False

    def definition(self) -> dict:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": self.params,
                "required": list(self.required),
                "additionalProperties": False,
            },
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.read_only,
                "destructiveHint": self.destructive,
                "openWorldHint": False,
            },
        }

    def bind(self, arguments: Any) -> dict[str, Any]:
        """Validate and coerce arguments against the schema. Raises ToolFailure."""
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ToolFailure("arguments must be an object")
        unknown = sorted(set(arguments) - set(self.params))
        if unknown:
            raise ToolFailure(f"unknown argument(s): {', '.join(unknown)}; expected {', '.join(self.params)}")
        bound = {}
        for name, schema in self.params.items():
            if arguments.get(name) is None:
                if name in self.required:
                    raise ToolFailure(f"missing required argument: {name}")
                continue
            bound[name] = _coerce(name, arguments[name], schema)
        return bound


def _coerce(name: str, value: Any, schema: dict) -> Any:
    kind = schema.get("type")
    if kind == "boolean":
        if isinstance(value, str) and value.lower() in ("true", "false"):
            value = value.lower() == "true"
        if not isinstance(value, bool):
            raise ToolFailure(f"{name} must be true or false")
    elif kind in ("integer", "number"):
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                raise ToolFailure(f"{name} must be a number") from None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ToolFailure(f"{name} must be a number")
        if kind == "integer":
            if float(value) != int(value):
                raise ToolFailure(f"{name} must be a whole number")
            value = int(value)
        if "minimum" in schema and value < schema["minimum"]:
            raise ToolFailure(f"{name} must be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ToolFailure(f"{name} must be at most {schema['maximum']}")
    elif kind == "string":
        if not isinstance(value, str):
            raise ToolFailure(f"{name} must be a string")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolFailure(f"{name} must be one of: {', '.join(map(str, schema['enum']))}")
    return value


class McpServer:
    def __init__(
        self,
        name: str,
        version: str,
        instructions: str,
        tools: list[Tool],
        on_call: Callable[[str, dict], None] | None = None,
    ):
        self.name, self.version, self.instructions = name, version, instructions
        self.tools = {t.name: t for t in tools}
        self.on_call = on_call

    # ------------------------------------------------------------ dispatch
    def handle_payload(self, payload: Any) -> Any:
        """Handle one message or a batch. Returns the response(s), or None for notifications."""
        if isinstance(payload, list):
            if not payload:
                return _error(None, INVALID_REQUEST, "empty batch")
            responses = [r for r in (self.handle(m) for m in payload) if r is not None]
            return responses or None
        return self.handle(payload)

    def handle(self, message: Any) -> dict | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, INVALID_REQUEST, "not a JSON-RPC 2.0 message")
        if "method" not in message:
            return None  # a response to something we never send; ignore
        method, msg_id = message["method"], message.get("id")
        is_notification = "id" not in message
        params = message.get("params") or {}
        try:
            result = self._dispatch(method, params)
        except _RpcError as exc:
            return None if is_notification else _error(msg_id, exc.code, exc.message)
        except Exception as exc:  # never let one bad request kill the server
            log.exception("error handling %s", method)
            return None if is_notification else _error(msg_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _dispatch(self, method: str, params: dict) -> Any:
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "title": "Phone Pilot", "version": self.version},
                "instructions": self.instructions,
            }
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [t.definition() for t in self.tools.values()]}
        if method == "tools/call":
            return self._call(params)
        if method == "logging/setLevel":
            return {}
        if method in ("resources/list", "resources/templates/list", "prompts/list"):
            key = {"resources/list": "resources", "resources/templates/list": "resourceTemplates"}.get(method, "prompts")
            return {key: []}
        raise _RpcError(METHOD_NOT_FOUND, f"method not found: {method}")

    def _call(self, params: dict) -> dict:
        name = params.get("name")
        tool = self.tools.get(name)
        if tool is None:
            raise _RpcError(INVALID_PARAMS, f"unknown tool: {name}")
        try:
            arguments = tool.bind(params.get("arguments"))
            if self.on_call:
                self.on_call(name, arguments)
            content = tool.handler(**arguments)
            return {"content": content, "isError": False}
        except ToolFailure as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        except Exception as exc:
            log.exception("tool %s crashed", name)
            return {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True}


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


# ---------------------------------------------------------------- stdio transport


def serve_stdio(server: McpServer) -> None:
    """Newline-delimited JSON-RPC on stdin/stdout (how desktop apps launch local servers)."""
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            response: Any = _error(None, PARSE_ERROR, "invalid JSON")
        else:
            response = server.handle_payload(payload)
        if response is not None:
            stdout.write(_dumps(response) + b"\n")
            stdout.flush()


# ---------------------------------------------------------------- HTTP transport


def make_http_server(server: McpServer, host: str, port: int, path: str) -> ThreadingHTTPServer:
    """Streamable HTTP at exactly `path` (which carries the secret); everything else is 404.

    Responses are plain JSON (no SSE stream), which the spec allows for servers that never send
    requests or notifications of their own.
    """
    endpoint = "/" + path.strip("/")
    stats = {"rejected": 0}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "phone-pilot"
        sys_version = ""

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("http: " + fmt, *args)

        def _matches(self) -> bool:
            ok = self.path.split("?", 1)[0].rstrip("/") == endpoint
            if not ok:
                stats["rejected"] += 1
            return ok

        def _send(self, status: int, body: bytes = b"", content_type: str = "application/json",
                  headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            if body:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)

        def _read_body(self) -> bytes | None:
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                chunks, total = [], 0
                while True:
                    size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                    if size == 0:
                        self.rfile.readline()
                        break
                    total += size
                    if total > MAX_BODY:
                        return None
                    chunks.append(self.rfile.read(size))
                    self.rfile.readline()
                return b"".join(chunks)
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return None
            return self.rfile.read(length) if length else b""

        def do_POST(self) -> None:
            if not self._matches():
                self._send(404, b'{"error":"not found"}')
                return
            body = self._read_body()
            if body is None:
                self._send(413, _dumps(_error(None, INVALID_REQUEST, "request too large")))
                return
            try:
                payload = json.loads(body)
            except ValueError:
                self._send(400, _dumps(_error(None, PARSE_ERROR, "invalid JSON")))
                return
            response = server.handle_payload(payload)
            if response is None:
                self._send(202)
            else:
                self._send(200, _dumps(response))

        def do_GET(self) -> None:
            if not self._matches():
                self._send(404, b'{"error":"not found"}')
                return
            # No server-initiated stream: the spec's answer to GET is 405.
            self._send(405, b'{"error":"use POST"}', headers={"Allow": "POST, DELETE"})

        def do_DELETE(self) -> None:
            self._send(200 if self._matches() else 404)

        do_HEAD = do_GET

    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    httpd.rejected = stats  # type: ignore[attr-defined]
    return httpd


def run_http_in_background(httpd: ThreadingHTTPServer) -> threading.Thread:
    thread = threading.Thread(target=httpd.serve_forever, name="mcp-http", daemon=True)
    thread.start()
    return thread
