# WE Multitool MCP server

`multitool-mcp` connects a [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) client to a Wise Electronics WE Multitool for testing and debugging embedded hardware. It provides GPIO, I2C, SPI, UART, and PWM tools, plus SWD debugging and SWO trace through OpenOCD.

The MCP client communicates with the server over standard input and output. The server connects to the Multitool over binary WebSocket.

## Requirements

- Python 3.11 or later. The server has no third-party runtime dependencies.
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
env_vars = ["WE_MULTITOOL_URL", "WE_MULTITOOL_TIMEOUT_SECONDS"]
tool_timeout_sec = 150
```

Set these variables in the environment your client passes to the server to override the defaults.

| Variable | Default | Purpose |
| --- | --- | --- |
| `WE_MULTITOOL_URL` | `ws://we-multitool.local/ws` | Device WebSocket endpoint. If the hostname does not resolve, use the device's LAN address and keep the `/ws` suffix. |
| `WE_MULTITOOL_TIMEOUT_SECONDS` | `5` | Device communication timeout in seconds. The MCP client's tool timeout is separate. |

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

Start OpenOCD with `swd_session_start`. Pass the OpenOCD executable and trusted configuration files for the adapter and target. Configure the CMSIS-DAP adapter for TCP port 4441 and have it read the probe hostname from `WE_MULTITOOL_HOST`. The server sets this variable from `WE_MULTITOOL_URL`. The target configuration supplies the flash algorithm and any SWO pin routing.

| Tools | Purpose |
| --- | --- |
| `swd_status`, `swd_enable`, `swd_disable` | Inspect the probe and reserve or release its pins. |
| `swd_session_start`, `swd_session_status`, `swd_session_stop` | Start, inspect, or stop the OpenOCD process managed by this server. |
| `swd_control`, `swd_set_speed` | Halt, resume, single-step, reset and halt, or request an SWD clock speed. |
| `swd_read_memory`, `swd_write_memory`, `swd_flash` | Access target memory or program, verify, and reset from an ELF file. |
| `swo_start`, `swo_read`, `swo_stop` | Capture UART/NRZ SWO and decode ITM software ports. |

OpenOCD listens on loopback for GDB, Tcl, and trace on ports 3333, 6666, and 3443 by default. Disconnect any other OpenOCD client from the probe before starting a session. By default, stopping a session resumes a halted target. Call `swd_disable` to release the probe pins after stopping.

Memory writes and flashing are marked as destructive operations. Flashing erases the affected pages. Allow at least 150 seconds in the MCP client's tool timeout for a flash operation.

For SWO, provide the target's actual trace clock and let the target run to emit trace. `swo_read` returns raw bytes as Base64 and hex, decoded ITM port data, overflow counts, and decoder errors. The decoder handles packets split across reads. The overflow counter only reports ITM overflow packets.

## Development

From the repository root, install the test extra and run the test suite.

```sh
python -m pip install -e ".[test]"
python -m pytest
```

Report bugs and request features in [GitHub Issues](https://github.com/we-devices/multitool-mcp/issues).

## License

[GNU General Public License v3.0 or later](LICENSE).
