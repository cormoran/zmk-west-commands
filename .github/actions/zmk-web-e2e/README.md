# `zmk-web-e2e` composite action

Runs a ZMK module's **web UI end-to-end tests** against its **real firmware**,
emulated in [Renode](https://renode.io/) — no hardware, no device in CI.

The DUT is the exact hardware-flashable `studio-rpc-usb-uart` image, and its ZMK
Studio RPC rides the emulated USB CDC. The action relays that byte stream to the
browser over a WebSocket and serves a `navigator.serial` shim, so the web UI, its
transport, the RPC/protobuf framing and the firmware are all real — only the
browser↔OS serial driver is replaced.

See `docs/zmk-web-e2e.md` in this repository for the architecture, and
`west zmk-web-e2e` for the same thing outside CI.

## Contract

- **The caller builds the ELF** (this action never builds firmware) **and the
  web UI** (build/serve it however the test runner expects — a Playwright
  `webServer` running `vite preview` is the usual answer).
- **The caller's tests install the shim.** The `run` command's environment
  carries `ZMK_WEB_E2E_SHIM_URL`; fetch it and install the returned source as a
  page init script before navigating (`page.addInitScript(source)`), then drive
  the app's real Connect button.
- Unlike `zmk-renode-test`, this action is **self-contained**: it runs the
  Renode harness straight out of its own checkout (the copy the runner made to
  run the action, at the ref you pinned). The job needs only `python3`, whatever
  the tests need (node), and the ELF — **no west workspace and no Zephyr
  toolchain**, which a browser-test job normally lacks.
- `~/.renode` is cached, keyed on the Renode version.

## Inputs

| Input | Required | Default | Description |
|---|---|---|---|
| `elf-path` | yes | – | Built DUT ELF (relative paths resolve against `$GITHUB_WORKSPACE`); the split CENTRAL half with `split-link: wired`. |
| `run` | yes | – | Command that runs the browser tests, e.g. `npx playwright test`. Its exit status is the action's. |
| `working-directory` | no | `.` | Directory to run `run` in. |
| `split-link` | no | `none` | `none` or `wired` (a wired split pair; needs `peripheral-elf`). |
| `peripheral-elf` | no | `""` | The built split PERIPHERAL half's ELF. |
| `renode-version` | no | `1.16.1` | Renode portable release to install. |
| `boot-timeout-seconds` | no | `20` | `split-link: wired`: wait for the central's ZMK boot banner. |
| `wiring-timeout-seconds` | no | `60` | Wait for USB enumeration to wire the Studio CDC. Raise on a slow runner. |
| `debug` | no | `false` | Log every relayed byte burst. |

## Environment handed to `run`

| Variable | Meaning |
|---|---|
| `ZMK_WEB_E2E_SHIM_URL` | `<url>/serial-shim.js` — the `navigator.serial` shim, already bound to this run's WebSocket. Append `?granted=1` to pre-grant the port (for apps that auto-reconnect to a paired port). |
| `ZMK_WEB_E2E_URL` | The relay's base URL (`/health` answers `ok`). |
| `ZMK_WEB_E2E_WS_URL` | The WebSocket endpoint itself; rarely needed directly. |

## Usage

The firmware is built in one job (a Zephyr container) and the browser tests run
in another (a plain runner with node):

```yaml
jobs:
  build-dut:
    runs-on: ubuntu-latest
    container: { image: zmkfirmware/zmk-build-arm:stable }
    steps:
      - uses: actions/checkout@v4
      - uses: ./.github/actions/west-init
      # A single-machine studio-rpc-usb-uart image with Studio locking off, so
      # the app can exercise the RPC without a physical unlock key.
      - run: west zmk-build tests/zmk-config -af web_e2e
      - uses: actions/upload-artifact@v4
        with: { name: dut-elf, path: build/web_e2e/zephyr/zmk.elf }

  e2e:
    needs: build-dut
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with: { node-version: 24 }
      - working-directory: web
        run: |
          npm ci
          npx playwright install --with-deps chromium
          npm run build
      - uses: actions/download-artifact@v4
        with: { name: dut-elf, path: fw }
      - uses: cormoran/zmk-west-commands/.github/actions/zmk-web-e2e@main
        with:
          elf-path: fw/zmk.elf
          working-directory: web
          run: npx playwright test
```
