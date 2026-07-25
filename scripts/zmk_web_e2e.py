"""`west zmk-web-e2e` -- boot a built ZMK ELF in Renode, serve its ZMK Studio
RPC to a browser, and run a web UI's end-to-end tests against it.

    west zmk-web-e2e --elf build/web-e2e/zephyr/zmk.elf -- npm run e2e

The module's web UI runs for real (its own build, its own transport code) in
whatever browser its test runner drives; only the browser<->OS serial driver is
replaced -- by a `navigator.serial` shim over a WebSocket to this command's
relay, which pipes the bytes to the DUT's emulated USB CDC. Everything below
that is real: the RPC framing, the protobuf, and the firmware.

The command after `--` gets the relay's address in its environment
(`ZMK_WEB_E2E_SHIM_URL` is the one a test needs); see the docstring of
scripts/lib/renode/web_serve.py -- which holds the implementation and works
standalone, without a west workspace, for CI actions -- and docs/zmk-web-e2e.md.

This never builds firmware (nor the web UI): both are built by the caller.
"""

import sys
from pathlib import Path

from west import log
from west.commands import WestCommand

LIB_RENODE_DIR = Path(__file__).resolve().parent / "lib" / "renode"


class ZMKWebE2E(WestCommand):
    """Serve a Renode-booted ZMK DUT's Studio RPC to a browser test run."""

    def __init__(self):
        super().__init__(
            name="zmk-web-e2e",
            help="run a web UI's browser tests against firmware in Renode",
            description=(
                "Boot a caller-built ZMK firmware ELF in the Renode emulator, expose its "
                "ZMK Studio RPC (over the emulated USB CDC) to a browser as a WebSocket "
                "plus a navigator.serial shim, and run the given command -- typically a "
                "Playwright run of the module's web UI -- against it. Does not build "
                "firmware or the web UI."
            ),
        )

    def do_add_parser(self, parser_adder):
        # The real parser lives with the implementation so the standalone CLI
        # (`python3 scripts/lib/renode/web_serve.py`, used by the GitHub action,
        # which has no west workspace) and this command cannot drift apart.
        sys.path.insert(0, str(LIB_RENODE_DIR))
        import web_serve  # noqa: E402

        return parser_adder.add_parser(
            self.name,
            help=self.help,
            description=self.description,
            parents=[web_serve.build_parser(add_help=False)],
            conflict_handler="resolve",
        )

    def do_run(self, args, unknown_args):
        sys.path.insert(0, str(LIB_RENODE_DIR))
        import web_serve  # noqa: E402

        try:
            rc = web_serve.run(args)
        except ValueError as err:
            log.die(str(err))
        if rc != 0:
            log.die(f"web e2e command failed (exit {rc})")
