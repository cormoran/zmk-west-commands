#!/usr/bin/env python3
"""ZMK Studio RPC client over a TCP socket (Renode UART terminal).

Renode exposes an emulated UART on a TCP port via
``emulation CreateServerSocketTerminal <port> "term" false`` + ``connector
Connect <uart> term``. This client speaks the ZMK Studio RPC framing over that
socket, so it is the emulation stand-in for talking to a USB-CDC/serial ZMK
Studio port.

Framing (same as hardware, see zmk studio transport):
    SOF=0xAB, ESC=0xAC, EOF=0xAD; ESC-escape any special byte inside a frame.

Payload is a length-delimited... no: ZMK studio frames carry a single protobuf
``Request``/``Response`` message body directly (no length prefix); the frame
delimiters mark the boundaries. This mirrors
skills/debug-zmk-jlink/scripts/zmk_studio_rpc_probe.py, which speaks the same
framing over pyserial.
"""

from __future__ import annotations

import socket
import time

SOF = 0xAB
ESC = 0xAC
EOF = 0xAD
SPECIAL = {SOF, ESC, EOF}


def frame(payload: bytes) -> bytes:
    out = bytearray([SOF])
    for byte in payload:
        if byte in SPECIAL:
            out.append(ESC)
        out.append(byte)
    out.append(EOF)
    return bytes(out)


def deframe(data: bytes) -> bytes | None:
    """Extract the first complete frame's decoded payload from `data` (the inverse
    of frame()): find a SOF, un-escape until the closing EOF. Returns None if no
    complete SOF..EOF frame is present. Used to reassemble a response captured as
    raw on-wire bytes elsewhere (e.g. the renode-ble-host's S6 indication-chunk
    hex dump), rather than over an RpcSocket."""
    payload = bytearray()
    in_frame = False
    escaped = False
    for byte in data:
        if not in_frame:
            if byte == SOF:
                in_frame = True
            continue
        if escaped:
            payload.append(byte)
            escaped = False
        elif byte == ESC:
            escaped = True
        elif byte == EOF:
            return bytes(payload)
        else:
            payload.append(byte)
    return None


def connect_socket(host: str, port: int, timeout: float) -> socket.socket:
    """Connect to a Renode UART terminal socket, retrying until `timeout` (the
    port does not exist until the .resc's CreateServerSocketTerminal has run)."""
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            sock = socket.create_connection((host, port), timeout=5.0)
            sock.settimeout(0.2)
            return sock
        except OSError as err:  # Renode may not have opened the port yet
            last_err = err
            time.sleep(0.5)
    raise TimeoutError(f"could not connect to Renode UART {host}:{port}: {last_err}")


class RpcSocket:
    """Minimal framed RPC transport over a Renode UART socket."""

    def __init__(self, host: str = "127.0.0.1", port: int = 3456, connect_timeout: float = 30.0):
        self.host = host
        self.port = port
        self._sock: socket.socket | None = None
        self._rx = bytearray()
        self._connect(connect_timeout)

    def _connect(self, timeout: float) -> None:
        self._sock = connect_socket(self.host, self.port, timeout)

    def send(self, payload: bytes) -> None:
        assert self._sock is not None
        self._sock.sendall(frame(payload))

    def read_frame(self, timeout: float = 10.0) -> bytes | None:
        """Return the next decoded frame payload, or None on timeout."""
        deadline = time.monotonic() + timeout
        in_frame = False
        escaped = False
        payload = bytearray()
        while time.monotonic() < deadline:
            byte = self._next_byte(deadline)
            if byte is None:
                continue
            if not in_frame:
                if byte == SOF:
                    in_frame = True
                    payload.clear()
                continue
            if escaped:
                payload.append(byte)
                escaped = False
            elif byte == ESC:
                escaped = True
            elif byte == EOF:
                return bytes(payload)
            elif byte == SOF:
                payload.clear()
            else:
                payload.append(byte)
        return None

    def _next_byte(self, deadline: float) -> int | None:
        while not self._rx:
            if time.monotonic() >= deadline:
                return None
            try:
                assert self._sock is not None
                chunk = self._sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                return None
            if not chunk:
                return None
            self._rx.extend(chunk)
        return self._rx.pop(0)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None


class BridgeError(RuntimeError):
    """The renode-ble-host RPC bridge refused a request or lost the BLE link."""


class BleRpcBridge:
    """Framed Studio RPC over the renode-ble-host **S7 bridge** (its uart1).

    Interface-compatible with `RpcSocket` (`send()` / `read_frame()` / `close()`),
    so a module's Renode test drives the same request/response code over emulated
    BLE that it does over the USB CDC -- the host app is a transparent pipe to the
    DUT's Studio RPC GATT characteristic. The line protocol is defined by the S7
    block in renode-ble-host/src/main.c:

        out  "<hex>\\n"             one framed request, written to the RPC char
        in   "BRIDGE:READY"         subscribed; requests accepted
             "BRIDGE:WRITE-OK"      | "BRIDGE:WRITE-ERR <reason>"
             "BRIDGE:CHUNK <hex>"   one response indication, verbatim
             "BRIDGE:EOF"           an unescaped EOF closed the response frame
             "BRIDGE:DISCONNECT"    BLE link dropped

    Framing and protobuf stay on this side (frame()/deframe() + studio_pb2), as
    for every other transport.
    """

    # Bytes of each drained socket kept for diagnosis (the tail is what a failure
    # message wants; the head is boot noise).
    DRAIN_TAIL = 32768

    # The host app's uart1 RX is the nRF UARTE's 1-byte interrupt path, and the
    # emulated UART hands a socket write straight to the guest: a burst outruns
    # the ISR and characters are simply lost (measured -- a 38-char line arriving
    # as 35). Trickling the line byte-by-byte keeps the guest ahead of it. Cheap
    # relative to a BLE round trip, which is seconds.
    WRITE_BYTE_DELAY = 0.004
    # Backstop for a byte lost anyway: the host app reports a malformed line
    # BEFORE writing anything to GATT, so re-sending is always safe.
    MAX_RESENDS = 3
    # How long wait_ready() spends swallowing S6's own round trip.
    S6_DRAIN_TIMEOUT = 120.0
    # Zephyr's last words. Seeing any of these on a drained console means that
    # machine is gone and nothing it was going to do will happen.
    CRASH_MARKERS = (
        "ZEPHYR FATAL ERROR",
        "Kernel oops",
        "ASSERTION FAIL",
        "Halting system",
    )

    def __init__(self, host: str = "127.0.0.1", port: int = 3464, connect_timeout: float = 30.0):
        self.host = host
        self.port = port
        self._sock = connect_socket(host, port, connect_timeout)
        self._rx = bytearray()
        self._chunks = bytearray()
        self._drains: list[tuple[str, socket.socket]] = []
        self.drained: dict[str, str] = {}
        self._last_line = b""
        self._resends = 0
        self.fail_fast_on_crash = True

    def attach_drain(self, sock: socket.socket, name: str = "console") -> None:
        """Keep reading (and remembering the tail of) `sock` while this bridge
        waits for a response.

        LOAD-BEARING for any BLE test that runs longer than a few seconds. A
        Renode socket terminal stops accepting guest writes once the TCP buffer
        fills with nobody reading, which stalls the guest's UART -- and the
        renode-ble-host logs BT_SMP/BT_HCI_CORE at DBG on its console, so it
        fills quickly. The stalled console starves the host app's BT threads and
        the DUT eventually drops the link on a supervision timeout, which looks
        exactly like a firmware bug. Attach every socket the caller is not
        otherwise reading; the tail is available as `bridge.drained[name]`.
        """
        self._drains.append((name, sock))
        self.drained.setdefault(name, "")

    def _pump_drains(self) -> None:
        for name, sock in self._drains:
            while True:
                try:
                    chunk = sock.recv(4096)
                except (socket.timeout, BlockingIOError):
                    break
                except OSError:
                    break
                if not chunk:
                    break
                text = self.drained[name] + chunk.decode("utf-8", "replace")
                self.drained[name] = text[-self.DRAIN_TAIL :]
            self._check_crashed(name)

    def _check_crashed(self, name: str) -> None:
        """Abort the moment a drained machine dies, instead of waiting out the
        caller's timeout on a halted CPU.

        The emulated soft link layer intermittently takes a machine down with it
        (`ASSERTION FAIL ... ull_llcp_remote.c` -> kernel oops -> Halting system)
        -- a property of the emulated radio, not of the firmware under test. A
        bad roll should cost seconds so the caller can re-roll a fresh emulation,
        not the twenty minutes it takes a pairing budget to expire.
        """
        if not self.fail_fast_on_crash:
            return
        buf = self.drained.get(name, "")
        for marker in self.CRASH_MARKERS:
            if marker in buf:
                self.fail_fast_on_crash = False  # report once, let cleanup run
                raise BridgeError(
                    f"{name} crashed ({marker!r}) -- the emulated machine halted. Tail:\n"
                    f"{buf[-1500:]}"
                )

    # -- line plumbing ------------------------------------------------------

    def _read_line(self, deadline: float) -> str | None:
        while True:
            nl = self._rx.find(b"\n")
            if nl >= 0:
                line = bytes(self._rx[:nl])
                del self._rx[: nl + 1]
                return line.decode("utf-8", "replace").strip()
            if time.monotonic() >= deadline:
                return None
            self._pump_drains()
            try:
                chunk = self._sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                return None
            if not chunk:
                return None
            self._rx.extend(chunk)

    def wait_for_drain(self, name: str, needles, timeout: float) -> bool:
        """Block until every string in `needles` has appeared on the attached
        socket `name` (or `timeout` expires), keeping all drains pumped.

        For preconditions a test must meet before its RPCs make sense -- most
        importantly, that a split link is actually up before asking the central
        to relay anything, which otherwise comes back as a firmware-level error
        and reads like a relay bug.
        """
        if isinstance(needles, str):
            needles = [needles]
        deadline = time.monotonic() + timeout
        while True:
            self._pump_drains()
            buf = self.drained.get(name, "")
            if all(n in buf for n in needles):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)

    # -- RpcSocket-compatible surface ---------------------------------------

    def wait_ready(self, timeout: float = 60.0) -> None:
        """Block until the host app announces BRIDGE:READY, then swallow the S6
        GetDeviceInfo exchange it kicks off right after subscribing.

        Draining S6 matters: its response carries request_id 1, so a module test
        that also starts numbering at 1 would otherwise match the wrong frame.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = self._read_line(deadline)
            if line == "BRIDGE:READY":
                break
        else:
            raise TimeoutError("renode-ble-host never reported BRIDGE:READY")
        # S6's own round trip lands on this channel too; consume it. Best effort
        # on a short budget of its own -- a host that skipped S6, or a lost
        # indication, must not burn the caller's whole remaining pairing budget.
        self._chunks.clear()
        try:
            self.read_frame(
                timeout=min(self.S6_DRAIN_TIMEOUT, max(5.0, deadline - time.monotonic()))
            )
        except BridgeError:
            pass
        self._chunks.clear()

    def send(self, payload: bytes) -> None:
        """Frame `payload` and hand it to the host app to write to the RPC char.

        Fire-and-forget: the BRIDGE:WRITE-OK acknowledgement is consumed by
        read_frame(), which is where a write failure surfaces. Waiting for it
        here would risk swallowing a response indication that overtook it.
        """
        self._last_line = frame(payload).hex().encode("ascii") + b"\n"
        self._resends = 0
        self._write_line()

    def _write_line(self) -> None:
        for i in range(len(self._last_line)):
            self._sock.sendall(self._last_line[i : i + 1])
            time.sleep(self.WRITE_BYTE_DELAY)

    def read_frame(self, timeout: float = 10.0) -> bytes | None:
        """Reassemble BRIDGE:CHUNK lines until BRIDGE:EOF and return the decoded
        payload, or None on timeout. Raises BridgeError if the host app rejected
        the request or the BLE link dropped."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = self._read_line(deadline)
            if line is None:
                break
            if line.startswith("BRIDGE:CHUNK "):
                try:
                    self._chunks.extend(bytes.fromhex(line[len("BRIDGE:CHUNK ") :]))
                except ValueError:
                    continue
            elif line == "BRIDGE:EOF":
                payload = deframe(bytes(self._chunks))
                self._chunks.clear()
                if payload is not None:
                    return payload
            elif line.startswith("BRIDGE:WRITE-ERR"):
                # bad-line (a character lost in the guest's UART RX) and busy
                # both mean nothing reached the GATT characteristic, so the
                # request can simply be sent again.
                retryable = line.endswith("bad-line") or line.endswith("busy")
                if retryable and self._resends < self.MAX_RESENDS:
                    self._resends += 1
                    self._chunks.clear()
                    self._write_line()
                    continue
                raise BridgeError(f"renode-ble-host rejected the request: {line}")
            elif line == "BRIDGE:DISCONNECT":
                raise BridgeError("the BLE link to the DUT dropped mid-test")
        return None

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None  # type: ignore[assignment]


if __name__ == "__main__":
    # Smoke helper: connect and dump any frames the device emits unsolicited.
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=3456)
    ap.add_argument("--seconds", type=float, default=5.0)
    args = ap.parse_args()
    rpc = RpcSocket(port=args.port)
    end = time.monotonic() + args.seconds
    while time.monotonic() < end:
        f = rpc.read_frame(timeout=1.0)
        if f is not None:
            print("frame:", f.hex())
    rpc.close()
