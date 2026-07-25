"""Unit tests for the `west zmk-web-e2e` browser relay
(scripts/lib/renode/web_serial_relay.py).

No Renode and no browser: the DUT's Studio USB-CDC channel is a plain socket to
the relay, so a socketpair stands in for it, and a raw socket plays the browser.
That covers the whole byte path the shim rides -- the parts most likely to break
silently (frame masking, fragmentation, large payloads) -- in milliseconds.
"""

import os
import socket
import struct
import sys
import unittest
from pathlib import Path
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts" / "lib" / "renode"))

import web_serial_relay  # noqa: E402


def ws_frame(
    payload: bytes, opcode: int = web_serial_relay.OPCODE_BINARY, fin: bool = True
) -> bytes:
    """A client->server frame: always masked, as RFC 6455 requires."""
    header = bytearray([(0x80 if fin else 0) | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < (1 << 16):
        header.append(0x80 | 126)
        header += struct.pack("!H", length)
    else:
        header.append(0x80 | 127)
        header += struct.pack("!Q", length)
    mask = os.urandom(4)
    masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
    return bytes(header) + mask + masked


class FakeBrowser:
    """Raw client socket that speaks just enough WebSocket to be a browser."""

    def __init__(self, url: str, path: str = "/serial") -> None:
        host, port = url.removeprefix("http://").split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=5)
        self.sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        self.rfile = self.sock.makefile("rb")
        status = self.rfile.readline()
        assert b"101" in status, status
        while self.rfile.readline() not in (b"\r\n", b""):
            pass
        # The server side of the frame codec is the code under test; reuse it to
        # read, with the client-side masking added by ws_frame() above.
        self._conn = web_serial_relay.WebSocketConnection(self.sock, self.rfile)

    def send(self, payload: bytes) -> None:
        self.sock.sendall(ws_frame(payload))

    def send_fragments(self, *parts: bytes) -> None:
        self.sock.sendall(ws_frame(parts[0], fin=False))
        for part in parts[1:-1]:
            self.sock.sendall(
                ws_frame(part, opcode=web_serial_relay.OPCODE_CONTINUATION, fin=False)
            )
        self.sock.sendall(ws_frame(parts[-1], opcode=web_serial_relay.OPCODE_CONTINUATION))

    def recv(self, at_least: int) -> bytes:
        data = b""
        while len(data) < at_least:
            chunk = self._conn.recv()
            assert chunk is not None, "relay closed the WebSocket"
            data += chunk
        return data

    def close(self) -> None:
        self._conn.close()
        self.sock.close()


class WebSerialRelayTests(unittest.TestCase):
    def setUp(self):
        # Stands in for the DUT's Studio CDC terminal socket.
        self.device, device_end = socket.socketpair()
        self.addCleanup(self.device.close)
        self.relay = web_serial_relay.WebSerialRelay(device_end)
        self.relay.start()
        self.addCleanup(self.relay.stop)

    def test_browser_bytes_reach_the_device(self):
        browser = FakeBrowser(self.relay.url)
        self.addCleanup(browser.close)
        browser.send(b"\xab\x02hi")

        self.device.settimeout(5)
        self.assertEqual(self.device.recv(64), b"\xab\x02hi")

    def test_device_bytes_reach_the_browser(self):
        browser = FakeBrowser(self.relay.url)
        self.addCleanup(browser.close)
        # Prove the relay is attached before the device writes: without this the
        # write could land in the pre-connection buffer, which attach() drops.
        browser.send(b"\x00")
        self.device.settimeout(5)
        self.device.recv(64)

        self.device.sendall(b"\x01reply")
        self.assertEqual(browser.recv(6), b"\x01reply")

    def test_large_and_fragmented_payloads_survive_intact(self):
        browser = FakeBrowser(self.relay.url)
        self.addCleanup(browser.close)

        # Both extended length encodings (16- and 64-bit) plus fragmentation:
        # a full Studio keymap reply is far past the 125-byte single-byte cap.
        payload = os.urandom(70_000)
        browser.send_fragments(payload[:200], payload[200:60_000], payload[60_000:])
        self.device.settimeout(5)
        received = b""
        while len(received) < len(payload):
            received += self.device.recv(65536)
        self.assertEqual(received, payload)

        self.device.sendall(payload)
        self.assertEqual(browser.recv(len(payload)), payload)

    def test_pre_connection_device_output_is_dropped_not_replayed(self):
        # Boot-time chatter arrives before any browser attaches; replaying it
        # would desync the framing of the fresh Studio session.
        self.device.sendall(b"boot noise")
        browser = FakeBrowser(self.relay.url)
        self.addCleanup(browser.close)
        browser.send(b"\x00")
        self.device.settimeout(5)
        self.device.recv(64)

        self.device.sendall(b"\x02real")
        self.assertEqual(browser.recv(5), b"\x02real")

    def test_shim_is_served_bound_to_this_relay(self):
        with urlopen(f"{self.relay.url}/serial-shim.js", timeout=5) as response:
            source = response.read().decode()
        self.assertIn(self.relay.ws_url, source)
        self.assertNotIn("__ZMK_E2E_", source, "an unsubstituted placeholder was served")
        self.assertIn("navigator", source)

        # ?granted=1 pre-grants the port (getPorts() before requestPort()).
        with urlopen(f"{self.relay.url}/serial-shim.js?granted=1", timeout=5) as response:
            granted = response.read().decode()
        self.assertIn("const GRANTED = true;", granted)
        self.assertIn("const GRANTED = false;", source)

    def test_health_endpoint(self):
        with urlopen(f"{self.relay.url}/health", timeout=5) as response:
            self.assertEqual(response.read(), b"ok\n")


if __name__ == "__main__":
    unittest.main()
