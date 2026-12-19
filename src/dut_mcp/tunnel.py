"""One stock CMSIS-DAP TCP client on loopback, one verified WSS session."""
import argparse
import os
import select
import socket
import struct
import threading
from urllib.parse import urlsplit

from .websocket import WebSocket, WebSocketError, operator_token

HEADER = struct.Struct("<4sHBB")
MAGIC = b"DAP\0"


def _read(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError
        data.extend(chunk)
    return bytes(data)


def exchange(client, ws):
    magic, length, kind, reserved = HEADER.unpack(_read(client, HEADER.size))
    if magic != MAGIC or kind != 1 or reserved or not 1 <= length <= 512:
        raise WebSocketError("Invalid CMSIS-DAP request header")
    ws.send_binary(_read(client, length))
    reply = ws.receive_binary()
    if not 1 <= len(reply) <= 512:
        raise WebSocketError("Invalid CMSIS-DAP response length")
    client.sendall(HEADER.pack(MAGIC, len(reply), 2, 0) + reply)


class DapTunnel:
    def __init__(self, url, port=0):
        uri = urlsplit(url)
        if uri.scheme != "wss" or not uri.hostname or uri.username is not None:
            raise WebSocketError("A wss:// device URL is required for the debug tunnel")
        if not operator_token():
            raise WebSocketError("Set WE_MULTITOOL_TOKEN to the operator token")
        self.ws = WebSocket(uri._replace(path="/dap", query="", fragment="").geturl(), timeout=10)
        self.listener = socket.socket()
        self.client = None
        self.error = None
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        try:
            self.listener.bind(("127.0.0.1", port))
            self.port = self.listener.getsockname()[1]
            self.ws.connect()
            self.listener.listen(1)
            self.thread.start()
        except Exception:
            self.listener.close()
            self.ws.close()
            raise

    def _serve(self):
        try:
            while not self.done.is_set():
                local = self.client or self.listener
                ready, _, _ = select.select([local, self.ws], [], [], 0.25)
                if self.ws in ready:
                    # The probe sends no unsolicited messages. A remote close
                    # revokes the local connection even when OpenOCD is idle.
                    self.ws.receive_binary()
                    raise WebSocketError("Unexpected debug tunnel message")
                if local not in ready:
                    continue
                if self.client is None:
                    self.client, _ = self.listener.accept()
                    self.listener.close()
                    self.client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    self.client.settimeout(10)
                else:
                    exchange(self.client, self.ws)
        except EOFError:
            pass
        except (OSError, WebSocketError) as exc:
            if not self.done.is_set():
                self.error = str(exc)
        finally:
            self.listener.close()
            if self.client:
                self.client.close()
            self.ws.close()
            self.done.set()

    def close(self):
        self.done.set()
        if self.client:
            try:
                self.client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.ws.interrupt()
        self.thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.getenv("WE_MULTITOOL_URL", "wss://we-multitool.local/ws"))
    parser.add_argument("--port", type=int, default=4441)
    args = parser.parse_args()
    try:
        relay = DapTunnel(args.url, args.port)
    except (OSError, ValueError, WebSocketError) as exc:
        parser.error(str(exc))
    print(f"Ready for one OpenOCD client on 127.0.0.1:{relay.port}", flush=True)
    try:
        relay.done.wait()
    except KeyboardInterrupt:
        pass
    finally:
        relay.close()
    if relay.error:
        parser.error(relay.error)


if __name__ == "__main__":
    main()
