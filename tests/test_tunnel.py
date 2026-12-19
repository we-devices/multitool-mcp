"""CMSIS-DAP framing and managed relay lifecycle."""
import socket
import struct
from unittest.mock import Mock, patch

import pytest

from dut_mcp.debug import DebugSession
from dut_mcp.device import DeviceError
from dut_mcp.tunnel import DapTunnel, exchange
from dut_mcp.websocket import WebSocketError


def frame(data, kind=1):
    return struct.pack("<4sHBB", b"DAP\0", len(data), kind, 0) + data


def test_split_and_pipelined_commands():
    payload = bytes(range(256)) * 2
    ws = Mock()
    ws.receive_binary.side_effect = [payload, b"abc"]
    stream = Mock()
    stream.recv.side_effect = [frame(payload)[:3], frame(payload)[3:8], payload[:4], payload[4:],
                               frame(b"xyz")[:8], b"xyz"]
    exchange(stream, ws)
    exchange(stream, ws)
    assert [c.args[0] for c in ws.send_binary.call_args_list] == [payload, b"xyz"]
    assert [c.args[0] for c in stream.sendall.call_args_list] == [frame(payload, 2), frame(b"abc", 2)]


@pytest.mark.parametrize("bad", [frame(b""), frame(bytes(513)), frame(b"x", 2), b"junkdata"])
def test_reject_header_before_forwarding(bad):
    ws = Mock()
    stream = Mock()
    stream.recv.return_value = bad[:8]
    with pytest.raises(WebSocketError):
        exchange(stream, ws)
    ws.send_binary.assert_not_called()


@pytest.mark.parametrize("bad", [b"", bytes(513)])
def test_bad_reply_closes_without_retry(bad):
    ws = Mock()
    ws.receive_binary.return_value = bad
    stream = Mock()
    stream.recv.side_effect = [frame(b"x")[:8], b"x"]
    with pytest.raises(WebSocketError):
        exchange(stream, ws)
    ws.send_binary.assert_called_once_with(b"x")
    stream.sendall.assert_not_called()


def test_require_secure_operator(monkeypatch):
    monkeypatch.delenv("WE_MULTITOOL_TOKEN", raising=False)
    with pytest.raises(WebSocketError, match="WE_MULTITOOL_TOKEN"):
        DapTunnel("wss://device/ws")
    with pytest.raises(WebSocketError, match="wss://"):
        DapTunnel("ws://device/ws")


def test_remote_disconnect_closes_idle_client(monkeypatch):
    monkeypatch.setenv("WE_MULTITOOL_TOKEN", "a" * 64)
    remote, local = socket.socketpair()
    with remote, local, patch("dut_mcp.tunnel.WebSocket.connect", lambda ws: setattr(ws, "_socket", local)):
        relay = DapTunnel("wss://device/ws")
        try:
            with socket.create_connection(("127.0.0.1", relay.port), 2) as client:
                client.sendall(frame(b"abc"))
                remote.settimeout(2)
                assert remote.recv(20)
                remote.close()
                assert relay.done.wait(2)
                assert client.recv(1) == b""
        finally:
            relay.close()


def test_startup_failure_releases_private_relay(tmp_path, monkeypatch):
    config = tmp_path / "adapter.cfg"
    config.touch()
    monkeypatch.setenv("WE_MULTITOOL_TOKEN", "a" * 64)
    monkeypatch.setenv("WE_MCP_TOKEN", "b" * 64)
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    session = DebugSession()
    with patch("dut_mcp.debug.DapTunnel") as relay, patch("subprocess.Popen") as spawn:
        relay.return_value.port = 54001
        spawn.side_effect = OSError("fixture error")
        with pytest.raises(DeviceError, match="fixture error"):
            session.start("wss://device/ws", str(config), [str(config)], gdb_port=0, tcl_port=port)
        relay.return_value.close.assert_called_once()
        assert session.tunnel is None
        assert "cmsis-dap tcp host 127.0.0.1; cmsis-dap tcp port 54001" in spawn.call_args.args[0]
        env = spawn.call_args.kwargs["env"]
        assert env["WE_MULTITOOL_HOST"] == "127.0.0.1"
        assert "WE_MULTITOOL_TOKEN" not in env and "WE_MCP_TOKEN" not in env
