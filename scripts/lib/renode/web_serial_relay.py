"""Expose a raw byte stream -- the DUT's ZMK Studio USB-CDC channel in Renode --
to a browser as a WebSocket, and serve the `navigator.serial` shim that speaks
it.

A browser cannot open the Renode terminal socket itself (no raw TCP, and Renode
serves a ServerSocketTerminal to only its first client, which the Python harness
already owns), so this tiny HTTP server sits in between:

    page (navigator.serial shim)  --WebSocket-->  relay  --socket-->  Studio CDC

    GET /serial-shim.js  the shim source, with this server's ws:// URL baked in
                         (?granted=1 pre-grants the port -- see the shim header)
    GET /serial          WebSocket upgrade; binary frames are piped verbatim
                         to/from the device socket, in both directions
    GET /health          "ok" once the DUT is up (readiness probe)

Only the frames' payloads travel: the relay is transparent, it never parses
Studio RPC. One browser connection at a time (the DUT has one Studio channel);
a new connection replaces the previous one.

Implemented on the standard library alone -- consumers of `west zmk-web-e2e`
get a browser transport without adding a Python dependency.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import socket
import struct
import sys
import threading
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent / "web"
SHIM_PATH = WEB_DIR / "serial-shim.js"

# RFC 6455's magic handshake GUID.
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OPCODE_CONTINUATION = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA

# Cap on device->host bytes buffered while no browser is attached. They are
# dropped on attach anyway (see WebSerialRelay._attach); the cap only stops a
# chatty DUT from growing the buffer without bound during a long boot.
MAX_PENDING_BYTES = 1 << 20


class WebSocketConnection:
    """Server side of one WebSocket connection, on a hijacked HTTP socket.

    `recv()` reassembles fragmented data frames and answers ping/close inline;
    `send()` is safe to call from another thread (the device pump does)."""

    def __init__(self, sock: socket.socket, rfile) -> None:
        self._sock = sock
        self._rfile = rfile
        self._send_lock = threading.Lock()
        self.closed = False

    def send(self, payload: bytes, opcode: int = OPCODE_BINARY) -> None:
        header = bytearray()
        header.append(0x80 | opcode)  # FIN + opcode
        length = len(payload)
        if length < 126:
            header.append(length)
        elif length < (1 << 16):
            header.append(126)
            header += struct.pack("!H", length)
        else:
            header.append(127)
            header += struct.pack("!Q", length)
        with self._send_lock:
            if self.closed:
                return
            try:
                self._sock.sendall(bytes(header) + payload)
            except OSError:
                self.closed = True

    def recv(self) -> bytes | None:
        """Next complete data frame's payload, or None once the peer is gone."""
        message = b""
        while True:
            frame = self._read_frame()
            if frame is None:
                self.closed = True
                return None
            fin, opcode, payload = frame
            if opcode == OPCODE_CLOSE:
                self.send(b"", opcode=OPCODE_CLOSE)
                self.closed = True
                return None
            if opcode == OPCODE_PING:
                self.send(payload, opcode=OPCODE_PONG)
                continue
            if opcode == OPCODE_PONG:
                continue
            # Data frame: OPCODE_CONTINUATION carries the rest of a fragmented
            # message, so just accumulate until FIN either way.
            message += payload
            if fin:
                return message

    def _read_frame(self) -> tuple[bool, int, bytes] | None:
        header = self._read_exactly(2)
        if header is None:
            return None
        fin = bool(header[0] & 0x80)
        opcode = header[0] & 0x0F
        masked = bool(header[1] & 0x80)
        length = header[1] & 0x7F
        if length == 126:
            extended = self._read_exactly(2)
            if extended is None:
                return None
            length = struct.unpack("!H", extended)[0]
        elif length == 127:
            extended = self._read_exactly(8)
            if extended is None:
                return None
            length = struct.unpack("!Q", extended)[0]
        mask = self._read_exactly(4) if masked else b""
        if mask is None:
            return None
        payload = self._read_exactly(length) if length else b""
        if payload is None:
            return None
        if masked:
            payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        return fin, opcode, payload

    def _read_exactly(self, count: int) -> bytes | None:
        data = b""
        while len(data) < count:
            try:
                chunk = self._rfile.read(count - len(data))
            except OSError:
                return None
            if not chunk:
                return None
            data += chunk
        return data

    def close(self) -> None:
        if not self.closed:
            self.send(b"", opcode=OPCODE_CLOSE)
        self.closed = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class WebSerialRelay:
    """HTTP + WebSocket server relaying one byte stream to one browser.

    `device_sock` is the connected socket carrying the DUT's Studio USB-CDC
    bytes (an `RpcSocket._sock` from the Renode harness). The relay owns reading
    from it for its lifetime; do not read it elsewhere."""

    def __init__(
        self,
        device_sock: socket.socket,
        host: str = "127.0.0.1",
        port: int = 0,
        debug: bool = False,
    ) -> None:
        self._device = device_sock
        self.debug = debug
        self._ws: WebSocketConnection | None = None
        self._ws_lock = threading.Lock()
        self._pending: list[bytes] = []
        self._pending_size = 0
        self._stopping = threading.Event()

        relay = self
        handler = type("_Handler", (_RelayHTTPRequestHandler,), {"relay": relay})
        self._server = http.server.ThreadingHTTPServer((host, port), handler)
        self._server.daemon_threads = True
        self.host, self.port = self._server.server_address[:2]

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://{self.host}:{self.port}/serial"

    def start(self) -> None:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        threading.Thread(target=self._pump_device_to_browser, daemon=True).start()

    def stop(self) -> None:
        self._stopping.set()
        with self._ws_lock:
            if self._ws is not None:
                self._ws.close()
            self._ws = None
        self._server.shutdown()
        self._server.server_close()

    # -- browser side -------------------------------------------------------

    def attach(self, ws: WebSocketConnection) -> None:
        """Make `ws` the current browser connection, replacing any previous one.

        Device output buffered before this point is DROPPED, not replayed: it is
        boot-time noise from before the app's first request, and replaying it
        would desync the fresh Studio session's framing."""
        with self._ws_lock:
            previous = self._ws
            self._ws = ws
            dropped, self._pending, self._pending_size = self._pending_size, [], 0
        if previous is not None:
            previous.close()
        if dropped:
            self.log(f"dropped {dropped}B of pre-connection device output")

    def detach(self, ws: WebSocketConnection) -> None:
        with self._ws_lock:
            if self._ws is ws:
                self._ws = None

    def send_to_device(self, data: bytes) -> None:
        if self.debug:
            self.log(f"host->device {len(data)}B {data[:16].hex()}")
        try:
            self._device.sendall(data)
        except OSError as err:
            self.log(f"device socket write failed: {err}")

    # -- device side --------------------------------------------------------

    def _pump_device_to_browser(self) -> None:
        self._device.settimeout(0.5)
        while not self._stopping.is_set():
            try:
                data = self._device.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                return
            if not data:
                return
            if self.debug:
                self.log(f"device->host {len(data)}B {data[:16].hex()}")
            with self._ws_lock:
                ws = self._ws
                if ws is None:
                    if self._pending_size < MAX_PENDING_BYTES:
                        self._pending.append(data)
                        self._pending_size += len(data)
                    continue
            ws.send(data)

    def log(self, message: str) -> None:
        print(f"relay: {message}", file=sys.stderr, flush=True)


def shim_source(ws_url: str, granted: bool = False, debug: bool = False) -> str:
    """The navigator.serial shim, bound to `ws_url` (see web/serial-shim.js)."""
    return (
        SHIM_PATH.read_text()
        .replace("__ZMK_E2E_WS_URL__", ws_url)
        .replace("__ZMK_E2E_GRANTED__", "true" if granted else "false")
        .replace("__ZMK_E2E_DEBUG__", "true" if debug else "false")
    )


class _RelayHTTPRequestHandler(http.server.BaseHTTPRequestHandler):
    """Routes of the relay server. `relay` is injected by WebSerialRelay."""

    relay: WebSerialRelay
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler's API)
        path, _, query = self.path.partition("?")
        if path == "/serial":
            self._serve_websocket()
        elif path == "/serial-shim.js":
            source = shim_source(
                self.relay.ws_url,
                granted="granted=1" in query,
                debug="debug=1" in query or self.relay.debug,
            )
            self._respond(source.encode(), "text/javascript")
        elif path in ("/health", "/"):
            self._respond(b"ok\n", "text/plain")
        else:
            self.send_error(404)

    def _respond(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # The shim is regenerated per run (its ws:// URL is a random port).
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_websocket(self) -> None:
        key = self.headers.get("Sec-WebSocket-Key")
        if not key or "websocket" not in (self.headers.get("Upgrade") or "").lower():
            self.send_error(400, "expected a WebSocket upgrade")
            return
        accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode()).digest()  # noqa: S324 (RFC 6455)
        ).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()

        ws = WebSocketConnection(self.connection, self.rfile)
        self.relay.attach(ws)
        self.relay.log("browser attached")
        try:
            while True:
                data = ws.recv()
                if data is None:
                    break
                if data:
                    self.relay.send_to_device(data)
        finally:
            self.relay.detach(ws)
            self.relay.log("browser detached")
        # The connection is now the WebSocket's, not HTTP's: end the handler.
        self.close_connection = True

    def log_message(self, fmt: str, *args) -> None:
        if self.relay.debug:
            super().log_message(fmt, *args)
