"""A small WebSocket client (RFC 6455) using only the standard library.

Just enough for the relay link: text messages, ping/pong, close, fragmentation, ws:// and wss://.
"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
import threading
import urllib.parse

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
MAX_MESSAGE = 32 * 1024 * 1024


class WebSocketError(Exception):
    pass


class WebSocketClosed(WebSocketError):
    def __init__(self, code: int | None = None, reason: str = ""):
        super().__init__(f"closed ({code}) {reason}".strip())
        self.code, self.reason = code, reason


class WebSocket:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self._send_lock = threading.Lock()
        self._buffer = b""
        self.closed = False

    # ------------------------------------------------------------- connect
    @classmethod
    def connect(cls, url: str, timeout: float = 20, headers: dict[str, str] | None = None) -> WebSocket:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("ws", "wss"):
            raise WebSocketError(f"not a WebSocket URL: {url}")
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        raw = socket.create_connection((host, port), timeout=timeout)
        try:
            sock: socket.socket = raw
            if parts.scheme == "wss":
                sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            key = base64.b64encode(os.urandom(16)).decode()
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            host_header = host if parts.port is None else f"{host}:{port}"
            lines = [
                f"GET {path} HTTP/1.1",
                f"Host: {host_header}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {key}",
                "Sec-WebSocket-Version: 13",
                "User-Agent: phone-pilot",
                *[f"{k}: {v}" for k, v in (headers or {}).items()],
            ]
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            ws = cls(sock)
            status, response_headers = ws._read_http_response()
            if status != 101:
                raise WebSocketError(f"server answered HTTP {status} instead of switching to WebSocket")
            expected = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
            if response_headers.get("sec-websocket-accept") != expected:
                raise WebSocketError("bad Sec-WebSocket-Accept from server")
            sock.settimeout(None)
            return ws
        except BaseException:
            raw.close()
            raise

    def _read_http_response(self) -> tuple[int, dict[str, str]]:
        while b"\r\n\r\n" not in self._buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WebSocketError("connection closed during the handshake")
            self._buffer += chunk
            if len(self._buffer) > 65536:
                raise WebSocketError("handshake response too large")
        head, self._buffer = self._buffer.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        try:
            status = int(lines[0].split()[1])
        except (IndexError, ValueError):
            raise WebSocketError(f"bad handshake response: {lines[0]!r}") from None
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        return status, headers

    # ------------------------------------------------------------- sending
    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        mask = os.urandom(4)
        header += mask
        masked = _mask(payload, mask)
        with self._send_lock:
            if self.closed and opcode != OP_CLOSE:
                raise WebSocketClosed(None, "already closed")
            self.sock.sendall(bytes(header) + masked)

    def send(self, text: str) -> None:
        self._send_frame(OP_TEXT, text.encode("utf-8"))

    def ping(self, data: bytes = b"") -> None:
        self._send_frame(OP_PING, data)

    def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        try:
            self._send_frame(OP_CLOSE, struct.pack(">H", code) + reason.encode()[:120])
        except OSError:
            pass
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass

    # ------------------------------------------------------------- receiving
    def _read_exact(self, n: int) -> bytes:
        while len(self._buffer) < n:
            chunk = self.sock.recv(max(65536, n - len(self._buffer)))
            if not chunk:
                self.closed = True
                raise WebSocketClosed(1006, "connection lost")
            self._buffer += chunk
        data, self._buffer = self._buffer[:n], self._buffer[n:]
        return data

    def _read_frame(self) -> tuple[bool, int, bytes]:
        b1, b2 = self._read_exact(2)
        fin, opcode = bool(b1 & 0x80), b1 & 0x0F
        masked, length = bool(b2 & 0x80), b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack(">H", self._read_exact(2))
        elif length == 127:
            (length,) = struct.unpack(">Q", self._read_exact(8))
        if length > MAX_MESSAGE:
            raise WebSocketError("message too large")
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        return fin, opcode, (_mask(payload, mask) if masked else payload)

    def recv(self) -> str:
        """The next text message. Answers pings; raises WebSocketClosed when the link ends."""
        parts: list[bytes] = []
        message_opcode = None
        while True:
            fin, opcode, payload = self._read_frame()
            if opcode == OP_PING:
                self._send_frame(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 1005
                reason = payload[2:].decode("utf-8", "replace")
                self.close(1000 if code in (1005, 1006) else code)
                raise WebSocketClosed(code, reason)
            if opcode in (OP_TEXT, OP_BINARY):
                message_opcode, parts = opcode, [payload]
            elif opcode == OP_CONT and message_opcode is not None:
                parts.append(payload)
            else:
                raise WebSocketError(f"unexpected frame opcode {opcode}")
            if sum(len(p) for p in parts) > MAX_MESSAGE:
                raise WebSocketError("message too large")
            if fin:
                data = b"".join(parts)
                if message_opcode == OP_TEXT:
                    return data.decode("utf-8", "replace")
                message_opcode, parts = None, []  # binary messages aren't used by the relay


def _mask(data: bytes, mask: bytes) -> bytes:
    if not data:
        return b""
    repeated = (mask * (len(data) // 4 + 1))[: len(data)]
    return (int.from_bytes(data, "big") ^ int.from_bytes(repeated, "big")).to_bytes(len(data), "big")
