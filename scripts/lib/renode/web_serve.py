#!/usr/bin/env python3
"""Boot a ZMK firmware ELF in Renode and serve its ZMK Studio RPC endpoint to a
browser, so a web UI's own end-to-end tests can drive real firmware with no
hardware.

This is the implementation behind `west zmk-web-e2e` (scripts/zmk_web_e2e.py)
and the `zmk-web-e2e` GitHub action; it is runnable on its own too -- it needs
only Renode, python3 and the ELF, no west workspace:

    python3 scripts/lib/renode/web_serve.py --elf build/web-e2e/zephyr/zmk.elf \\
        -- npx playwright test

The DUT is the exact hardware-flashable `studio-rpc-usb-uart` image, and its
Studio RPC rides the emulated USB CDC -- the same transport class a browser
talks to over real WebSerial, and (unlike the emulated UART) one that carries
the large replies a full Studio connect fetches. See docs/zmk-web-e2e.md.

    browser (navigator.serial shim) --WS--> relay --> USB CDC --> real firmware

The command it runs gets the relay's address in the environment:

    ZMK_WEB_E2E_URL       http://127.0.0.1:<port>
    ZMK_WEB_E2E_SHIM_URL  <url>/serial-shim.js -- fetch it and install it as a
                          page init script (it defines navigator.serial)
    ZMK_WEB_E2E_WS_URL    ws://127.0.0.1:<port>/serial (the shim's own endpoint;
                          rarely needed directly)
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import renode_harness  # noqa: E402
import web_serial_relay  # noqa: E402

# Split-link values understood by --split-link, mirroring `west zmk-renode-test`
# (a `ble` split link is not supported here: its central needs a third emulated
# machine to answer Studio, which no browser transport rides).
SPLIT_LINKS = ("none", "wired")


def _drain_forever(sock, label: str) -> None:
    """Read and discard a console channel forever, echoing it to stderr.

    Load-bearing, not just diagnostics: an unread CDC/UART terminal eventually
    back-pressures the firmware's log output and stalls it."""
    sock.settimeout(1.0)
    while True:
        try:
            chunk = sock.recv(4096)
        except TimeoutError:
            continue
        except OSError:
            return
        if not chunk:
            time.sleep(0.2)
            continue
        sys.stderr.buffer.write(f"[{label}] ".encode() + chunk)
        sys.stderr.flush()


class ServedDut:
    """A booted DUT plus the relay serving its Studio channel to a browser."""

    def __init__(self, relay, session, sockets) -> None:
        self.relay = relay
        self.session = session
        self._sockets = sockets

    @property
    def url(self) -> str:
        return self.relay.url

    def env(self) -> dict[str, str]:
        """Environment contract handed to the command under test."""
        return {
            "ZMK_WEB_E2E_URL": self.relay.url,
            "ZMK_WEB_E2E_SHIM_URL": f"{self.relay.url}/serial-shim.js",
            "ZMK_WEB_E2E_WS_URL": self.relay.ws_url,
        }

    def close(self) -> None:
        self.relay.stop()
        for sock in self._sockets:
            sock.close()
        self.session.stop()


def boot_and_serve(
    elf: Path,
    renode_path: str,
    peripheral_elf: Path | None = None,
    split_link: str = "none",
    host: str = "127.0.0.1",
    port: int = 0,
    storage_addr: int = renode_harness.STORAGE_ADDR_DEFAULT,
    storage_size: int = renode_harness.STORAGE_SIZE_DEFAULT,
    boot_timeout: float = 20.0,
    boot_settle: float = 8.0,
    wiring_timeout: float = 60.0,
    debug: bool = False,
) -> ServedDut:
    """Boot `elf` (with `peripheral_elf` as the wired split half when given),
    wire its Studio USB CDC and start the relay. The caller owns close()."""
    import random

    port_base = random.randint(26000, 40000)

    if split_link == "wired":
        assert peripheral_elf is not None
        print("booting the wired split pair (central answers Studio over USB)...", file=sys.stderr)
        session, console, other_console = renode_harness.boot_usb_wired_split(
            renode_path,
            central_elf=elf,
            peripheral_elf=peripheral_elf,
            storage_addr=storage_addr,
            storage_size=storage_size,
            port_base=port_base,
        )
        banner = renode_harness.wait_for_text(
            console._sock, "Welcome to ZMK", timeout=boot_timeout
        )
        if "Welcome to ZMK" not in banner:
            print(
                "warning: no ZMK boot banner on the central's uart0 within "
                f"{boot_timeout:.0f}s (continuing; a silent console is normal for some "
                f"images). Got:\n{banner}",
                file=sys.stderr,
            )
    else:
        print("booting the real studio-rpc-usb-uart image on the usb platform...", file=sys.stderr)
        session, console, other_console = renode_harness.boot_single_real(
            renode_path,
            elf,
            storage_addr=storage_addr,
            storage_size=storage_size,
            port_base=port_base,
            repl_template=renode_harness.USB_REPL_TEMPLATE,
        )

    sockets = [console, other_console]
    try:
        cdc, studio, dual_cdc = renode_harness.wire_usb_studio_cdc(
            session,
            console,
            port_base,
            boot_settle=boot_settle,
            wiring_timeout=wiring_timeout,
        )
        sockets += cdc
        print(
            f"Studio RPC on {'cdc1 (console CDC is cdc0)' if dual_cdc else 'cdc0 (sole CDC)'}",
            file=sys.stderr,
        )
        # Everything that is not the Studio channel must keep being read.
        if dual_cdc:
            threading.Thread(
                target=_drain_forever, args=(cdc[0]._sock, "usb-console"), daemon=True
            ).start()
        threading.Thread(target=_drain_forever, args=(console._sock, "uart0"), daemon=True).start()

        relay = web_serial_relay.WebSerialRelay(studio._sock, host=host, port=port, debug=debug)
        relay.start()
    except BaseException:
        for sock in sockets:
            sock.close()
        session.stop()
        raise
    return ServedDut(relay, session, sockets)


def build_parser(add_help: bool = True) -> argparse.ArgumentParser:
    """The CLI, shared by this file's `main()` and `west zmk-web-e2e` (which
    adopts it as a parser parent, so the two can never drift apart)."""
    parser = argparse.ArgumentParser(
        prog="web_serve.py",
        add_help=add_help,
        description=(
            "Boot a ZMK ELF in Renode and serve its Studio RPC to a browser over a "
            "WebSocket, then run a command (typically a browser test runner) against it."
        ),
    )
    parser.add_argument(
        "--elf",
        required=True,
        help="DUT firmware ELF (the split CENTRAL half "
        "with --split-link wired). Built by the caller; never built here.",
    )
    parser.add_argument(
        "--peripheral-elf",
        help="--split-link wired: the split PERIPHERAL half's ELF.",
    )
    parser.add_argument(
        "--split-link",
        choices=SPLIT_LINKS,
        default="none",
        help="How the DUT reaches its peripheral: none (not a split, default) or wired.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Port to serve on (default: 0 = pick a free one and print it).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Address to bind (default 127.0.0.1).")
    parser.add_argument(
        "--boot-timeout",
        type=float,
        default=20.0,
        help="--split-link wired: seconds to wait for the central's ZMK boot banner "
        "(default: 20).",
    )
    parser.add_argument(
        "--wiring-timeout",
        type=float,
        default=60.0,
        help="Seconds to wait for USB enumeration to wire the Studio CDC (default: 60).",
    )
    parser.add_argument(
        "--boot-settle",
        type=float,
        default=8.0,
        help="Seconds to let the guest finish USB bring-up before the host attaches (default: 8).",
    )
    parser.add_argument(
        "--storage-addr",
        type=lambda s: int(s, 0),
        default=renode_harness.STORAGE_ADDR_DEFAULT,
        help="NVS storage_partition address preloaded as erased 0xFF (default: 0xec000, "
        "xiao_ble).",
    )
    parser.add_argument(
        "--storage-size",
        type=lambda s: int(s, 0),
        default=renode_harness.STORAGE_SIZE_DEFAULT,
        help="NVS storage_partition size (default: 0x8000, xiao_ble).",
    )
    parser.add_argument(
        "--renode-version",
        default=renode_harness.RENODE_VERSION_DEFAULT,
        help=f"Renode portable release to install/use (default: "
        f"{renode_harness.RENODE_VERSION_DEFAULT}).",
    )
    parser.add_argument("--debug", action="store_true", help="Log every relayed byte burst.")
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="Command to run against the DUT, after a `--` (e.g. `-- npx playwright test`). "
        "Omit it to serve until interrupted (local debugging: point your dev server's "
        "tests at the printed URL).",
    )
    return parser


def run(args) -> int:
    """Boot, serve and run `args.command`. Raises ValueError on bad arguments."""
    command = args.command[1:] if args.command[:1] == ["--"] else args.command

    elf = Path(args.elf).absolute()
    if not elf.is_file():
        raise ValueError(f"ELF not found: {elf} (this command does not build firmware)")
    peripheral_elf = None
    if args.split_link == "wired":
        if not args.peripheral_elf:
            raise ValueError("--split-link wired requires --peripheral-elf")
        peripheral_elf = Path(args.peripheral_elf).absolute()
        if not peripheral_elf.is_file():
            raise ValueError(f"peripheral ELF not found: {peripheral_elf}")
    elif args.peripheral_elf:
        raise ValueError("--peripheral-elf is only valid with --split-link wired")

    renode_path = renode_harness.find_or_install_renode(version=args.renode_version)
    if renode_path is None:
        raise ValueError("Renode is not installed and could not be auto-installed")

    dut = boot_and_serve(
        elf,
        renode_path,
        peripheral_elf=peripheral_elf,
        split_link=args.split_link,
        host=args.host,
        port=args.port,
        storage_addr=args.storage_addr,
        storage_size=args.storage_size,
        boot_timeout=args.boot_timeout,
        boot_settle=args.boot_settle,
        wiring_timeout=args.wiring_timeout,
        debug=args.debug,
    )
    try:
        # Stdout contract for shell drivers that start this in the background.
        print(f"ZMK_WEB_E2E_URL={dut.url}", flush=True)
        print("ZMK_WEB_E2E_READY", flush=True)
        if not command:
            print(
                f"serving the DUT's Studio RPC at {dut.url} -- press Ctrl-C to stop",
                file=sys.stderr,
            )
            try:
                while True:
                    time.sleep(3600)
            except KeyboardInterrupt:
                return 0
        env = os.environ.copy()
        env.update(dut.env())
        print(f"[*] running: {' '.join(command)}", file=sys.stderr)
        return subprocess.run(command, env=env).returncode
    finally:
        dut.close()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
