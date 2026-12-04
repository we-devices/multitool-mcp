import struct
from unittest.mock import Mock

import pytest

from dut_mcp.device import DeviceClient, DeviceError
from dut_mcp.server import DutTools
from dut_mcp.websocket import WebSocket
from dut_mcp.wire import decode, encode

CONFIG = {
    "cs_pin": 7, "sck_pin": 6, "mosi_pin": 5, "miso_pin": 15,
    "frequency_hz": 20_000_000, "mode": 0,
}


def make_tools():
    socket = Mock(spec=WebSocket, connected=True)
    socket.receive_binary.return_value = encode({"type": "spi_response", "error": False})
    tools = DutTools(DeviceClient("ws://test/ws", transport=socket))
    tools.spi_configure(CONFIG)
    setup = decode(socket.send_binary.call_args.args[0])
    assert setup == {
        "type": "spi_setup", "mode": "Master", "conn_mode": 1, "cs": 7,
        "sck": 6, "mosi": 5, "miso": 15, "freq": 20_000_000,
    }
    socket.send_binary.reset_mock()
    return tools, socket


def test_spi_uses_binary_and_buffers_interleaved_uart():
    tools, socket = make_tools()
    data = bytes(range(256)) * 32
    socket.receive_binary.side_effect = [
        b"\x01\x02hi",
        struct.pack("<BBHI", 1, 1, len(data), 0) + data,
    ]
    result = tools.spi_transfer({"write_data": [3, 0, 0, 0], "read_length": len(data)})

    socket.send_binary.assert_called_once_with(b"\x01\x01\x04\x00\x00\x20\x03\x00\x00\x00")
    assert result["data"] == list(data)
    assert tools.client.read_uart(0.1, 2) == b"hi"


def test_spi_binary_write_keeps_the_existing_result_shape():
    tools, socket = make_tools()
    socket.receive_binary.return_value = struct.pack("<BBHI", 1, 1, 0, 0)
    result = tools.spi_transfer({"write_data": [0x06], "read_length": 0})
    socket.send_binary.assert_called_once_with(b"\x01\x01\x01\x00\x00\x00\x06")
    assert result["result_type"] == 1 and result["data"] == [0x06]


def test_cbor_interoperability_vector():
    message = {"t": "x", "b": [0, 255], "n": 1.5}
    packet = bytes.fromhex("01 00 A3 61 74 61 78 61 62 42 00 FF 61 6E FB 3F F8 00 00 00 00 00 00")
    assert encode(message) == packet
    assert decode(packet) == message
    with pytest.raises(ValueError):
        decode(packet[:-1])
    with pytest.raises(ValueError):
        decode(bytes.fromhex("01 00 A2 61 78 01 61 78 02"))


def test_binary_error_does_not_replay_transfer():
    tools, socket = make_tools()
    socket.receive_binary.return_value = struct.pack("<BBHI", 1, 1, 0, 0x103)
    with pytest.raises(DeviceError, match="0x103"):
        tools.spi_transfer({"write_data": [0x06], "read_length": 0})
    socket.send_binary.assert_called_once()
