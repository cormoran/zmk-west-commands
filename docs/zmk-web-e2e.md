# Web UI end-to-end testing (`west zmk-web-e2e`)

Run a ZMK module's **web UI** — its real build, in a real browser — against its
**real firmware**, emulated in [Renode](https://renode.io/). No hardware, in CI.

```bash
# 1. build the firmware and the web UI yourself (this command builds neither)
west zmk-build tests/zmk-config -af web_e2e
cd web && npm ci && npm run build && cd ..

# 2. boot the DUT, serve its Studio RPC to the browser, run the tests
west zmk-web-e2e --elf build/web_e2e/zephyr/zmk.elf -- npm --prefix web run e2e
```

## What it proves, and what is faked

```mermaid
flowchart LR
    subgraph browser["headless browser"]
        app["your web UI (built dist)"]
        client["zmk-studio-ts-client<br/>serial transport"]
        shim["navigator.serial shim"]
        app --> client --> shim
    end
    shim <-- "WebSocket" --> relay["relay<br/>(west zmk-web-e2e)"]
    relay <-- "TCP terminal" --> cdc["emulated USB CDC"]
    subgraph renode["Renode"]
        cdc <--> fw["real ZMK firmware<br/>(studio-rpc-usb-uart image)"]
    end
```

Real: the web UI, its transport code, the RPC framing, the protobuf, and the
firmware — the exact `studio-rpc-usb-uart` image you would flash. Faked: only the
browser↔OS serial driver, which no CI runner has a device for anyway. The
`navigator.serial` shim is served by the relay, and the app's own "connect"
button drives it.

**Why USB CDC:** it is the transport a browser talks to over real WebSerial, and
— unlike the emulated UARTE, whose TX-IRQ model stalls partway through replies
of ~≥30 framed bytes — it drains the large bursts a full Studio connect fetches.

## Command reference

```
usage: west zmk-web-e2e [-h] --elf ELF [--peripheral-elf PERIPHERAL_ELF]
                        [--split-link {none,wired}] [--port PORT] [--host HOST]
                        [--boot-timeout BOOT_TIMEOUT]
                        [--wiring-timeout WIRING_TIMEOUT]
                        [--boot-settle BOOT_SETTLE]
                        [--storage-addr ADDR] [--storage-size SIZE]
                        [--renode-version VER] [--debug]
                        [-- COMMAND ...]
```

| Flag | Meaning |
|---|---|
| `--elf` (required) | the DUT firmware ELF, built by the caller; the split **central** half with `--split-link wired`. |
| `--split-link {none,wired}` | how the DUT reaches its peripheral. `none` (default) boots one machine; `wired` boots a wired split pair whose central answers Studio over USB (needs `--peripheral-elf`). A BLE split is not supported — its central needs a third emulated machine no browser transport rides. |
| `--peripheral-elf` | the split **peripheral** half's ELF (`--split-link wired`). |
| `--port` / `--host` | where to serve (default: `127.0.0.1` on a free port, printed as `ZMK_WEB_E2E_URL=`). |
| `--wiring-timeout` | seconds to wait for USB enumeration to wire the Studio CDC (default 60). Raise it on a loaded runner or a heavy two-machine DUT. |
| `--boot-timeout` | `--split-link wired`: seconds to wait for the central's ZMK boot banner (default 20). |
| `--boot-settle` | seconds to let the guest finish USB bring-up before the host attaches (default 8). |
| `--storage-addr` / `--storage-size` | NVS `storage_partition` preloaded as erased `0xFF` (default `0xec000`/`0x8000`, xiao_ble). |
| `--debug` | log every relayed byte burst, and turn on the shim's own page logging. |
| `-- COMMAND ...` | the browser test command. Omit it to serve until Ctrl-C (point a `playwright test --ui` or dev-server run at the printed URL). |

The implementation is `scripts/lib/renode/web_serve.py`, which also runs
**standalone** — `python3 scripts/lib/renode/web_serve.py --elf … -- …`, no west
workspace needed. That is what the CI action uses.

## Writing the test

The command gives its child these variables:

| Variable | Meaning |
|---|---|
| `ZMK_WEB_E2E_SHIM_URL` | `<url>/serial-shim.js` — the `navigator.serial` shim, bound to this run's WebSocket. |
| `ZMK_WEB_E2E_URL` | the relay's base URL; `GET /health` answers `ok`. |
| `ZMK_WEB_E2E_WS_URL` | the WebSocket endpoint itself; rarely needed directly. |

A Playwright spec then only has to install the shim before the page's own
scripts run, and drive the app for real:

```ts
test("the web UI talks to real firmware", async ({ page, request }) => {
  const shim = await (await request.get(process.env.ZMK_WEB_E2E_SHIM_URL!)).text();
  await page.addInitScript(shim);
  await page.goto("/");

  await page.getByRole("button", { name: /Connect USB/ }).click();
  await expect(page.getByText("Connected to: My Keyboard")).toBeVisible();
});
```

`getPorts()` returns nothing until `requestPort()` is called, exactly like a
browser that has not been granted a port — so an app that auto-reconnects to a
paired port stays disconnected until the test clicks Connect. Fetch
`${ZMK_WEB_E2E_SHIM_URL}?granted=1` instead to pre-grant the port and test the
auto-reconnect path.

The relay serves **one browser connection at a time** (the DUT has one Studio
channel) and drops device output buffered before a browser attaches, so each
connection starts on a clean framing boundary.

## Choosing the DUT firmware

Build the image you would flash — with two considerations:

- **Studio locking.** A locked DUT answers only unsecured RPCs, and most web UIs
  disable their controls while locked; there is no key to press in an emulator.
  Build the e2e image with `-DCONFIG_ZMK_STUDIO_LOCKING=n`.
- **One machine is cheaper.** A non-split image boots and enumerates USB in
  seconds; a wired split pair (`--split-link wired`) is much heavier and needs a
  longer `--wiring-timeout`. Use the split only when the UI behavior under test
  actually depends on the peripheral.

## GitHub Action

`.github/actions/zmk-web-e2e` wraps this for CI, and is **self-contained**: it
checks out this repository at the ref you pin and runs the harness from there,
so the browser-test job needs no west workspace and no Zephyr toolchain — build
the firmware in one job, run the tests in another. See
[its README](../.github/actions/zmk-web-e2e/README.md) for inputs and a full
workflow example.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `USB enumeration never wired the first CDC channel` | The ELF is not a `studio-rpc-usb-uart` (USB-CDC) image, or the runner is too slow — raise `--wiring-timeout`. |
| The app connects but every control is disabled | The DUT booted **locked**; rebuild it with `-DCONFIG_ZMK_STUDIO_LOCKING=n`. |
| The app never leaves the "connecting" state | Run with `--debug` (byte-level relay + shim logs). No `host->device` bursts means the shim was not installed before the page's scripts ran. |
| The second test in a file connects but desyncs | Two Studio sessions in one boot: reconnecting mid-run is fine, but reuse one connection per spec file, or give the spec its own run. |
