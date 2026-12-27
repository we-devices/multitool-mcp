from unittest.mock import Mock, patch

import pytest

from dut_mcp.websocket import WebSocket, WebSocketError


def test_busy_handshake_is_actionable_and_closes_socket():
    sock = Mock()
    ws = WebSocket('ws://device/ws')
    with patch('dut_mcp.websocket.socket.create_connection', return_value=sock), \
         patch.object(WebSocket, '_receive_headers', return_value='HTTP/1.1 409 Conflict\r\n\r\n'):
        with pytest.raises(WebSocketError, match='Close the other browser tab'):
            ws.connect()
    sock.close.assert_called_once()
    assert not ws.connected


def test_other_upgrade_failures_preserve_status():
    sock = Mock()
    ws = WebSocket('ws://device/ws')
    with patch('dut_mcp.websocket.socket.create_connection', return_value=sock), \
         patch.object(WebSocket, '_receive_headers', return_value='HTTP/1.1 503 Unavailable\r\n\r\n'):
        with pytest.raises(WebSocketError, match='503 Unavailable'):
            ws.connect()
    sock.close.assert_called_once()
    assert not ws.connected


@pytest.mark.parametrize("status", ["401 Unauthorized", "403 Forbidden"])
def test_operator_token_sent_on_each_upgrade(monkeypatch, status):
    token = "a" * 64
    monkeypatch.setenv("WE_MULTITOOL_TOKEN", token)
    sock = Mock()
    ws = WebSocket("ws://device/ws")
    with patch("dut_mcp.websocket.socket.create_connection", return_value=sock), \
         patch.object(WebSocket, "_receive_headers", return_value=f"HTTP/1.1 {status}\r\n\r\n"):
        for _ in range(2):
            with pytest.raises(WebSocketError, match="WE_MULTITOOL_TOKEN") as error:
                ws.connect()
            assert token not in str(error.value)
    assert sock.close.call_count == sock.sendall.call_count == 2
    for call in sock.sendall.call_args_list:
        request = call.args[0].decode("ascii")
        assert request.startswith("GET /ws HTTP/1.1\r\n")
        assert f"\r\nAuthorization: Bearer {token}\r\n" in request
        assert request.count(token) == 1


def test_invalid_token_fails_before_connect(monkeypatch):
    monkeypatch.setenv("WE_MULTITOOL_TOKEN", "a" * 64 + "\r\n")
    with patch("dut_mcp.websocket.socket.create_connection") as connect:
        with pytest.raises(WebSocketError, match="WE_MULTITOOL_TOKEN"):
            WebSocket("ws://device/ws").connect()
        connect.assert_not_called()


@pytest.mark.parametrize("token", ["", "a" * 64])
def test_successful_upgrade_with_or_without_operator(monkeypatch, token):
    monkeypatch.setenv("WE_MULTITOOL_TOKEN", token)
    sock = Mock()
    # RFC 6455 handshake example.
    sock.recv.return_value = (b"HTTP/1.1 101 Switching Protocols\r\n"
                              b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n")
    ws = WebSocket("ws://device/ws")
    with patch("dut_mcp.websocket.socket.create_connection", return_value=sock), \
         patch("dut_mcp.websocket.os.urandom", return_value=b"the sample nonce"):
        ws.connect()
    assert ws.connected
    assert (b"Authorization:" in sock.sendall.call_args.args[0]) == bool(token)
    ws.close()


@pytest.mark.parametrize("ca", ["", "device-ca.crt"])
def test_configured_ca_forbids_plaintext(monkeypatch, ca):
    from dut_mcp.backtrace import _embedded
    from dut_mcp.device import DeviceError

    monkeypatch.setenv("WE_MULTITOOL_CA", ca)
    monkeypatch.setenv("WE_MULTITOOL_TOKEN", "a" * 64)
    with patch("socket.create_connection") as connect:
        with pytest.raises(WebSocketError, match="WE_MULTITOOL_CA"):
            WebSocket("ws://device/ws").connect()
        with pytest.raises(DeviceError, match="WE_MULTITOOL_CA"):
            with _embedded("ws://device/ws", "b" * 32):
                pytest.fail("opened plaintext session")
        connect.assert_not_called()


def test_wss_verifies_before_sending_token(monkeypatch):
    import ssl

    monkeypatch.setenv("WE_MULTITOOL_CA", "device-ca.crt")
    monkeypatch.setenv("WE_MULTITOOL_TOKEN", "a" * 64)
    raw = Mock()
    with patch("socket.create_connection", return_value=raw), patch("ssl.create_default_context") as create:
        context = create.return_value
        context.wrap_socket.side_effect = ssl.SSLCertVerificationError("wrong identity")
        with pytest.raises(ssl.SSLCertVerificationError):
            WebSocket("wss://device/ws").connect()
        create.assert_called_once_with(cafile="device-ca.crt")
        context.wrap_socket.assert_called_once_with(raw, server_hostname="device")
        raw.sendall.assert_not_called()
        raw.close.assert_called_once()
