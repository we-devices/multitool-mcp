import socket

import pytest

from dut_mcp.device import DeviceClient
from dut_mcp.server import DutTools, McpServer
from dut_mcp.websocket import WebSocket, WebSocketError
from dut_mcp.wire import decode, encode


class FakeTransport:
    def __init__(self, responses=()):
        self.responses = list(responses)
        self.sent = []
        self.connected = False

    def connect(self):
        self.connected = True

    def close(self):
        self.connected = False

    def send_binary(self, packet):
        self.connected = True
        self.sent.append(decode(packet))

    def receive_binary(self, timeout=None):
        if not self.responses:
            raise socket.timeout()
        reply = self.responses.pop(0)
        return reply if isinstance(reply, bytes) else encode(reply)


class FakeSocket:
    def __init__(self, incoming=b""):
        self.incoming = bytearray(incoming)
        self.outgoing = b""
        self.timeout = None

    def recv(self, length):
        result = bytes(self.incoming[:length])
        del self.incoming[:length]
        return result

    def sendall(self, data):
        self.outgoing += data

    def gettimeout(self):
        return self.timeout

    def settimeout(self, timeout):
        self.timeout = timeout


def make_server(responses=()):
    transport = FakeTransport(responses)
    client = DeviceClient("ws://test/ws", timeout=0.01, transport=transport)
    return McpServer(DutTools(client)), transport


def test_initialize_and_tool_annotations():
    server, _ = make_server()
    initialized = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert initialized["result"]["protocolVersion"] == "2025-06-18"
    listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
    assert tools["gpio_read"]["annotations"]["readOnlyHint"] is True
    assert tools["gpio_write"]["annotations"]["readOnlyHint"] is False
    assert tools["gpio_configure"]["inputSchema"]["properties"]["direction"]["enum"] == ["input", "output", "open-drain"]
    assert tools["i2c_read"]["inputSchema"]["additionalProperties"] is False


def test_selective_discovery_is_stateless_and_keeps_catalog_order():
    base, transport = make_server()
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    all_tools = base.handle(request)["result"]["tools"]
    server = McpServer(base.tools, "swd_read_*,pins_get,pins_*")
    expected = [t for t in all_tools if t["name"] == "pins_get" or t["name"].startswith("swd_read_")]
    assert server.handle(request)["result"]["tools"] == expected

    def select(value):
        return server.handle({**request, "params": {"_meta": {"we.multitool/tools": value}}})

    assert select("pins_get,swd_enable")["result"]["tools"] == [t for t in expected if t["name"] == "pins_get"]
    assert select("unavailable")["result"]["tools"] == []
    assert select("*")["result"]["tools"] == expected
    assert server.handle(request)["result"]["tools"] == expected
    assert base.handle(request)["result"]["tools"] == all_tools
    assert not transport.sent


@pytest.mark.parametrize("value", ["", "a*b", "a,,b", "*,", "*x", "x**", "x y", "a"*257, 0, None, []])
def test_discovery_validation(value):
    server, _ = make_server()
    with pytest.raises(ValueError):
        McpServer(server.tools, value)
    response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                              "params": {"_meta": {"we.multitool/tools": value}}})
    assert response["error"]["code"] == -32602


def test_i2c_read_translates_wire_contract():
    server, transport = make_server([
        b"\x01\x02boot",
        {"type": "i2c_response", "result_type": 2, "addr": 0x48, "data": [1, 2]},
    ])
    response = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "i2c_read", "arguments": {"address": 0x48, "register": 1, "length": 2}}})
    assert transport.sent == [{"type": "i2c_read", "addr": 0x48, "reg": 1, "len": 2}]
    assert response["result"]["structuredContent"]["data"] == [1, 2]


def test_uart_rx_is_buffered_while_waiting_for_ack():
    server, transport = make_server([
        b"\x01\x02hello",
        {"type": "uart_response", "data": "Data has been sent", "error": False},
    ])
    write = server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "uart_write", "arguments": {"text": "AT\0\r\n"}}})
    assert write["result"].get("isError") is not True
    assert transport.sent == [{"type": "uart_write", "data": [65, 84, 0, 13, 10]}]
    read = server.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "uart_read", "arguments": {"timeout_ms": 0, "max_bytes": 20}}})
    assert read["result"]["structuredContent"]["text_utf8"] == "hello"


def test_gpio_write_reports_unverified_dispatch():
    server, transport = make_server()
    response = server.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "gpio_write", "arguments": {"pin": 4, "level": 1}}})
    assert transport.sent == [{"type": "gpio_set", "pin": 4, "state": 1}]
    assert response["result"]["structuredContent"]["verified"] is False


def test_gpio_configure_forwards_open_drain_direction():
    server, transport = make_server([{"type": "status", "data": "GPIO[4] successfully configured"}])
    response = server.handle({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "gpio_configure", "arguments": {"pin": 4, "direction": "open-drain"}}})
    assert transport.sent == [{"type": "gpio_setup", "pin": 4, "dir": "open-drain"}]
    assert response["result"].get("isError") is not True


def test_device_error_becomes_mcp_tool_error():
    server, _ = make_server([{"type": "i2c_response", "result_type": 0, "data": "not connected"}])
    response = server.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "i2c_scan", "arguments": {}}})
    assert response["result"]["isError"] is True
    assert "not connected" in response["result"]["content"][0]["text"]


def test_uart_write_requires_exactly_one_encoding():
    server, _ = make_server()
    response = server.handle({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "uart_write", "arguments": {"text": "x", "bytes": [1]}}})
    assert response["result"]["isError"] is True


def test_arguments_are_validated_before_device_access():
    server, transport = make_server()
    response = server.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "gpio_write", "arguments": {"pin": -1, "level": 2}}})
    assert response["result"]["isError"] is True
    assert transport.sent == []


def test_websocket_decodes_server_binary_frame():
    websocket = WebSocket("ws://test/ws")
    websocket._socket = FakeSocket(b"\x82\x05hello")
    assert websocket.receive_binary() == b"hello"


def test_websocket_rejects_text_frames():
    websocket = WebSocket("ws://test/ws")
    websocket._socket = FakeSocket(b"\x81\x05hello")
    with pytest.raises(WebSocketError):
        websocket.receive_binary()


def test_websocket_masks_client_binary_frame():
    websocket = WebSocket("ws://test/ws")
    sock = FakeSocket()
    websocket._socket = sock
    websocket.send_binary(b"hello")
    assert sock.outgoing[0] == 0x82
    assert sock.outgoing[1] & 0x80
    length = sock.outgoing[1] & 0x7F
    mask = sock.outgoing[2:6]
    encoded = sock.outgoing[6:6 + length]
    assert bytes(value ^ mask[index % 4] for index, value in enumerate(encoded)) == b"hello"
