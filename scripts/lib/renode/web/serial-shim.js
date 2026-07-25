// navigator.serial shim, served by web_serial_relay.py as /serial-shim.js and
// installed by the test as a Playwright init script (it must run before the
// page's own scripts).
//
// It gives the page a `navigator.serial` whose single port is the DUT's Studio
// USB-CDC channel in Renode, carried over a WebSocket to the relay. Everything
// above the browser<->OS serial driver stays real: the app, the ts-client
// serial transport, the RPC/protobuf framing and the firmware. Only that last
// driver layer is replaced -- there is no serial device in CI.
//
// Permission model: `getPorts()` returns [] until `requestPort()` has been
// called at least once, exactly like a browser that has not been granted a port
// yet. Apps that auto-reconnect to a previously-paired port therefore stay
// disconnected until the test clicks the real Connect button. Load
// /serial-shim.js?granted=1 to pre-grant the port instead (auto-reconnect
// tests).
//
// The `__ZMK_*__` tokens are substituted by web_serial_relay.py when serving.
(() => {
  const WS_URL = "__ZMK_E2E_WS_URL__";
  const GRANTED = __ZMK_E2E_GRANTED__;
  const DEBUG = __ZMK_E2E_DEBUG__;
  const log = (...a) => {
    if (DEBUG) console.log("ZMK-SERIAL-SHIM", ...a);
  };
  // Whether the page is currently "granted" the port -- see the permission
  // model note above.
  let granted = GRANTED;

  class RelaySerialPort extends EventTarget {
    constructor() {
      super();
      this._ws = null;
      this.readable = null;
      this.writable = null;
    }

    // The VID/PID of a ZMK USB device; some apps label the port with it.
    getInfo() {
      return { usbVendorId: 0x1d50, usbProductId: 0x615e };
    }

    async open(_options) {
      const ws = new WebSocket(WS_URL);
      ws.binaryType = "arraybuffer";
      this._ws = ws;
      await new Promise((resolve, reject) => {
        ws.onopen = () => resolve();
        ws.onerror = () =>
          reject(new DOMException("WebSocket relay failed", "NetworkError"));
      });
      log("open", WS_URL);

      this.readable = new ReadableStream({
        start(controller) {
          ws.onmessage = (ev) => {
            const chunk =
              ev.data instanceof ArrayBuffer
                ? new Uint8Array(ev.data)
                : new Uint8Array(0);
            if (!chunk.byteLength) return;
            log("device->host", chunk.byteLength, "B");
            controller.enqueue(chunk);
          };
          ws.onclose = () => {
            try {
              controller.close();
            } catch {
              /* already closed */
            }
          };
        },
        cancel() {
          try {
            ws.close();
          } catch {
            /* already closed */
          }
        },
      });

      this.writable = new WritableStream({
        write(chunk) {
          if (ws.readyState !== WebSocket.OPEN) return;
          const bytes = chunk instanceof Uint8Array ? chunk : new Uint8Array(chunk);
          log("host->device", bytes.byteLength, "B");
          ws.send(bytes);
        },
        // Closing the stream must not close the shared socket: the transport
        // closes writable and readable separately around port.close().
        close() {},
        abort() {
          try {
            ws.close();
          } catch {
            /* already closed */
          }
        },
      });
    }

    async close() {
      try {
        this._ws?.close();
      } catch {
        /* already closed */
      }
      this._ws = null;
      this.readable = null;
      this.writable = null;
    }

    // Web Serial's "revoke this page's permission for the port".
    async forget() {
      granted = false;
    }
  }

  const port = new RelaySerialPort();
  const serial = new EventTarget();
  serial.requestPort = async () => {
    granted = true;
    return port;
  };
  serial.getPorts = async () => (granted ? [port] : []);

  Object.defineProperty(navigator, "serial", {
    configurable: true,
    enumerable: true,
    get() {
      return serial;
    },
  });
})();
