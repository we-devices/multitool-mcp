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
