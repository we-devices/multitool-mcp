# WE Multitool MCP server

`multitool-mcp` connects a [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) client to a Wise Electronics WE Multitool for testing and debugging embedded hardware. It provides GPIO, I2C, SPI, UART, and PWM tools, plus SWD debugging and SWO trace through OpenOCD.

The MCP client communicates with the server over standard input and output. The server connects to the Multitool over binary WebSocket.

## Requirements

- Python 3.11 or later. ELF analysis uses the optional `symbols` extra.
- A reachable WE Multitool running firmware that supports the binary WebSocket protocol.
- An OpenOCD build with the CMSIS-DAP TCP backend for SWD and SWO.

## Install from source

Run these commands in the Python environment you want the MCP client to use.

```sh
git clone https://github.com/we-devices/multitool-mcp.git
cd multitool-mcp
python -m pip install .
```

The installation provides the `multitool-mcp` command. If your client cannot find it, make the command available on the client's `PATH` or configure the client to launch the same Python interpreter with `-m dut_mcp`.

## Connect an MCP client

Configure a stdio server that launches `multitool-mcp`. For clients that use an `mcpServers` JSON object:

```json
{
  "mcpServers": {
    "we_multitool_dut": {
      "command": "multitool-mcp"
    }
  }
}
```

For clients that use a TOML `mcp_servers` table:

```toml
[mcp_servers.we_multitool_dut]
command = "multitool-mcp"
env_vars = ["WE_MULTITOOL_URL", "WE_MULTITOOL_TIMEOUT_SECONDS", "WE_MULTITOOL_CA", "WE_MULTITOOL_TOKEN"]
tool_timeout_sec = 150
```

Set these variables in the environment your client passes to the server to override the defaults.

| Variable | Default | Purpose |
| --- | --- | --- |
| `WE_MULTITOOL_URL` | `ws://we-multitool.local/ws` | Device WebSocket endpoint. If the hostname does not resolve, use the device's LAN address and keep the `/ws` suffix. |
| `WE_MULTITOOL_TOKEN` | unset | Operator token from the running build's private `mcp-auth.json`. Required for protected WebSockets. Leave unset for legacy devices. |
| `WE_MULTITOOL_CA` | unset | Path to the trusted device `ca.crt`. Selects `wss://we-multitool.local/ws` by default and rejects plaintext URLs. |
| `WE_MULTITOOL_TIMEOUT_SECONDS` | `5` | Device communication timeout in seconds. The MCP client's tool timeout is separate. |

For a TLS build, obtain the CA file from the trusted provisioning machine. Use `wss://` with a name or IP listed in the device certificate. Without an explicit CA, WSS uses the system trust store. Verification failures stop the connection before authentication. TLS firmware carries CMSIS-DAP commands over a second authenticated WSS connection on the same device.

Pass the token through the bridge environment. Keep it out of URLs, logs and checked-in configuration. The bridge sends it on every WebSocket upgrade. Use an isolated bench network because `ws://` is unencrypted.

Restart the MCP client after changing its configuration. Run `device_status` to check connectivity or `pins_get` to inspect GPIO ownership before assigning pins.

## Hardware tools

| Interface | What you can do |
| --- | --- |
| GPIO | Inspect pin ownership, configure inputs and outputs, and read or drive pin levels. Open-drain mode requires firmware support and an appropriate pull-up. |
| I2C | Configure the master, scan for responding addresses, and read or write device registers. |
| SPI | Configure the master and transfer up to 8,192 bytes in either direction, with an 8,224-byte combined limit per transfer. |
| UART | Configure the port, send bytes, and read received data. Incoming bytes are buffered while the server waits for another command's reply. |
| PWM | Configure PWM outputs and set their duty cycle. |

Check pin assignments, voltage levels, bus roles, and DUT limits before driving signals. A successful `gpio_write` means the server dispatched the command. The firmware does not acknowledge GPIO writes.

The Multitool allows one WebSocket control session at a time. If a connection returns HTTP 409 (`session_busy`), close the browser tab or other MCP client that owns the session and try again. After an abrupt disconnect, the device may need time to release the session.

## SWD and SWO

Use a 3.3 V-compatible target with a shared ground. Call `swd_enable` with the SWCLK and SWDIO pins and, if wired, the nRESET and SWO pins.

Start OpenOCD with `swd_session_start`. Pass the OpenOCD executable and trusted configuration files for the adapter and target. Select the CMSIS-DAP TCP backend in the adapter config and defer `init` until the configs have loaded. With `wss://` the bridge starts a one-client relay on a dynamic loopback port, directs stock OpenOCD to it and forwards commands over `/dap`. A failed tunnel ends startup. With `ws://` the standard firmware uses plaintext TCP port 4441 at `WE_MULTITOOL_HOST`. The target configuration supplies the flash algorithm and any SWO pin routing.

For standalone OpenOCD with the TLS browser UI, keep the browser signed in and enable SWD on the same IPv4 host. Set the URL, operator token and CA as above, run `python -m dut_mcp.tunnel`, then connect OpenOCD to `127.0.0.1:4441`. The local endpoint accepts one client and exits on disconnect. Restart the relay for the next session. Only use a trusted workstation because local processes can connect to the loopback port. TLS firmware has no raw listener on port 4441.

| Tools | Purpose |
| --- | --- |
| `swd_status`, `swd_enable`, `swd_disable` | Inspect the probe and reserve or release its pins. |
| `swd_session_start`, `swd_session_status`, `swd_session_stop` | Start, inspect, or stop the OpenOCD process managed by this server. |
| `swd_control`, `swd_set_speed` | Halt, resume, single-step, reset and halt, or request an SWD clock speed. |
| `swd_read_memory`, `swd_write_memory`, `swd_flash` | Access target memory or program, verify, and reset from an ELF file. |
| `swd_symbolize` | Map up to 64 instruction addresses to functions, offsets, files and lines offline. |
| `swd_backtrace` | Unwind a halted 64 KiB nRF52832 through host OpenOCD or an embedded MCP session. |
| `swo_start`, `swo_read`, `swo_stop` | Capture UART/NRZ SWO and decode ITM software ports. |

OpenOCD listens on loopback for GDB, Tcl, and trace on ports 3333, 6666, and 3443 by default. Disconnect any other OpenOCD client from the probe before starting a session. By default, stopping a session resumes a halted target. Call `swd_disable` to release the probe pins after stopping.

Memory writes and flashing are marked as destructive operations. Flashing erases the affected pages. Allow at least 150 seconds in the MCP client's tool timeout for a flash operation.

For SWO, provide the target's actual trace clock and let the target run to emit trace. `swo_read` returns raw bytes as Base64 and hex, decoded ITM port data, overflow counts, and decoder errors. The decoder handles packets split across reads. The overflow counter only reports ITM overflow packets.

### Source-level debugging

Install from this repository with `python -m pip install -e ".[symbols]"`
and restart the stdio server. Keep a trusted, unstripped Arm ELF32 file
from the exact firmware build on the host. Compile with `-g` and retain
DWARF call-frame information (`.debug_frame` or `.eh_frame`). No ELF
contents are uploaded to the probe. The server cannot confirm that the
image matches the running application.

For a saved fault PC, call `swd_symbolize` with
`{"image_path":"build/app.elf","addresses":[65536,65541]}`.
Addresses are instruction locations. Thumb bit zero is cleared for
lookup. Unavailable symbols or source lines are returned as null.

For a live stack, halt the target first. Call `swd_backtrace` with
`{"image_path":"build/app.elf","max_frames":16,"stack_bytes":2048}`.
The default transport is this server's owned OpenOCD session. To use
the Multitool's embedded OpenOCD instead, supply `embedded_session` from
its `swd_session_start` and set `WE_MULTITOOL_URL` to that device's
`wss://host/ws` address for TLS or `ws://host/ws` for HTTP. The tool sends
the operator token to `/mcp` with the matching transport and port
without opening a WebSocket. Close competing connections first.
Use the embedded endpoint only on a trusted bench network.

For an autonomous nRF52832 capture, call `swd_crash_arm` on the embedded
endpoint and save the session key. Once captured, pass that key as
`capture_session` to the host's `swd_backtrace` alongside the matching
`image_path`. Omit `embedded_session`. This path only reads the retained
report from the probe. It works after SWD detach or target restart and
does not require halting the target again. By default the probe retains
one report in volatile RAM. Set `flash_limit` (1–8) when arming for
automatic rearming and persistent reports. Use embedded `swd_crash_list`
with the original key, then supply a listed ID as `capture_id` alongside
`capture_session`. The trace returns `capture_unix_ms` when the client
provided `unix_time_s` at arm time. The embedded `swd_crash_clear` erases
all reports associated with that session key. A `stack_limit`
stop can mean the stored stack was too short for another frame.

Live analysis leaves the CPU halted. The tool reports `halted_location`
separately from `frames`, ordered innermost first. During fault exceptions
3–6 it attempts to recover the interrupted context from MSP or PSP,
accounting for floating-point state and stack padding. Treat
`candidate_exception_frame` as provisional, especially after the handler
changes registers. Caller PCs point two bytes before the Thumb return
address, inside the calling instruction. Limits are 64 frames and 8192
bytes of stack above the initial SP. Inspect `stop_reason` for truncated
traces. Unsupported DWARF expressions, missing unwind information,
exception boundaries and out-of-range reads stop the unwind. There is
no heuristic stack scan, Arm EHABI unwinding or inline frame expansion.

## Development

From the repository root, install the test extra and run the test suite.

```sh
python -m pip install -e ".[test]"
python -m pytest
```

Report bugs and request features in [GitHub Issues](https://github.com/we-devices/multitool-mcp/issues).

## License

[GNU General Public License v3.0 or later](LICENSE).
