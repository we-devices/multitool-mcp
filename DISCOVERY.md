# Selective tool discovery

Set `WE_MCP_TOOLS` in the environment of the stdio server before launch.
Omit it to advertise the full tool catalog. Restart the server and
refresh your client's tool list when changing the setting.

| Task | Value |
| --- | --- |
| Check pin ownership and probe state | `pins_get,swd_status` |
| Use I²C | `pins_get,i2c_*` |
| Inspect SWD memory | `pins_get,swd_status,swd_enable,swd_session_start,swd_session_status,swd_set_speed,swd_read_memory,swd_session_stop,swd_disable` |

The filter is a comma-separated list of exact names or prefixes with
a final `*`. Use lowercase letters, digits and underscores without
spaces. The limit is 256 characters. Unknown names return no matches.
An invalid environment setting prevents startup.

Custom clients can narrow the current selection for one request.

```json
{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"_meta":{"we.multitool/tools":"pins_get,swd_*"}}}
```

This request returns only tools matching both filters. Overlapping
patterns preserve catalog order without duplicates. Invalid request
filters return JSON-RPC error `-32602`. Filtering changes discovery
only. It does not prevent calling an omitted tool by name.
