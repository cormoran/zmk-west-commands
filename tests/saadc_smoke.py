"""Exercise the XIAO battery path on Renode without firmware or a running CPU."""

import re
import subprocess
import sys
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[1] / "scripts/lib/renode"


sys.path.insert(0, str(HARNESS))
from renode_harness import _materialize_real_repl  # noqa: E402


def check(launcher, platform):
    commands = [
        "mach create",
        f"machine LoadPlatformDescription @{platform}",
        "sysbus WriteDoubleWord 0x20000000 0xCAFEFFFF",
        "sysbus WriteDoubleWord 0x40007500 1",  # ENABLE
        "sysbus WriteDoubleWord 0x40007304 0x12",  # INTENSET: CALIBRATEDONE, END
        "sysbus WriteDoubleWord 0x4000700C 1",  # CALIBRATEOFFSET
        "sysbus ReadDoubleWord 0x40007110",
        "sysbus WriteDoubleWord 0x40007110 0",
        "sysbus.saadc IRQ IsSet",
        "sysbus WriteDoubleWord 0x400075F0 2",  # 12 bits
        "sysbus WriteDoubleWord 0x4000762C 0x20000000",  # RESULT.PTR
        "sysbus WriteDoubleWord 0x40007630 1",  # RESULT.MAXCNT
        "sysbus WriteDoubleWord 0x40007000 1",  # START
        "sysbus WriteDoubleWord 0x40007004 1",  # SAMPLE
        "sysbus ReadDoubleWord 0x20000000",  # only the low halfword changes
        "sysbus ReadDoubleWord 0x40007634",  # RESULT.AMOUNT
        "sysbus ReadDoubleWord 0x40007104",  # END
        "sysbus.saadc IRQ IsSet",
        "sysbus ReadDoubleWord 0xE000E200",  # NVIC pending IRQ 7
        "sysbus WriteDoubleWord 0x40007104 0",
        "sysbus.saadc IRQ IsSet",
        "quit",
    ]
    result = subprocess.run(
        [launcher, "--disable-xwt", "--plain", "--console", "-e", "; ".join(commands)],
        cwd=HARNESS,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=60,
    )
    values = [
        line.strip().lower()
        for line in result.stdout.splitlines()
        if re.fullmatch(r"0x[0-9a-fA-F]+|True|False", line.strip())
    ]
    expected = [
        "0x00000001",
        "false",
        "0xcafe0800",
        "0x00000001",
        "0x00000001",
        "true",
        "0x00000080",
        "false",
    ]
    if result.returncode or values != expected:
        raise SystemExit(f"{platform}: expected {expected}, got {values}\n{result.stdout}")
    print(f"{platform}: SAADC calibration, DMA and IRQ passed")


if __name__ == "__main__":
    for variant in ("", "_real", "_usb"):
        template = f"xiao_nrf52840{variant}.repl"
        if not variant:
            check(sys.argv[1], f"platforms/{template}")
            continue
        repl = Path(_materialize_real_repl(template_name=template))
        try:
            check(sys.argv[1], repl)
        finally:
            repl.unlink()
