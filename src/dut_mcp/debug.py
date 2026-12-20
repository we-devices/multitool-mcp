"""Owned host OpenOCD sessions and bounded UART-SWO/ITM trace reads."""
from __future__ import annotations

import base64
import codecs
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from .device import DeviceError
from .tunnel import DapTunnel
from .websocket import WebSocketError


# Limit discovery to main array windows. The actual bank may be much smaller.
_FLASH_WINDOWS = ((0x08000000, 0x08400000, 'stm32l4x'), (0, 0x00400000, 'nrf5'))

# Query live metadata on the local Tcl socket, since the active target can
# change within a session. Stock configs leave the size zero until probed.
_FLASH_SIZE = """
set mcp_size 0
if {[catch {
    set mcp_target [target current]
    if {[$mcp_target cget -endian] eq "little"} {
        set mcp_index -1
        foreach mcp_bank [flash list] {
            incr mcp_index
            if {[dict get $mcp_bank target] ne $mcp_target ||
                [dict get $mcp_bank driver] ne "%s" ||
                [dict get $mcp_bank base] != %d} {continue}
            if {[dict get $mcp_bank size] == 0} {
                flash probe $mcp_index
                set mcp_bank [lindex [flash list] $mcp_index]
            }
            set mcp_size [dict get $mcp_bank size]
            break
        }
    }
}]} {set mcp_size 0}
set mcp_size
"""


def tcl_word(value: str) -> str:
    """Quote one Tcl argument, disabling command and variable substitution."""
    return '"' + value.replace('\\', '\\\\').replace('{', '\\{').replace('}', '\\}').replace('$', '\\$').replace('[', '\\[').replace(']', '\\]').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r') + '"'


class ItmDecoder:
    """Incremental software stimulus decoder; raw trace is always returned too."""
    def __init__(self) -> None:
        self.pending = bytearray()
        self.sync_zeros = 0
        self.text_decoders: dict[int, object] = {}

    def feed(self, data: bytes) -> dict:
        self.pending.extend(data)
        ports: dict[int, bytearray] = {}
        overflow = errors = index = 0
        while index < len(self.pending):
            header = self.pending[index]
            if header == 0:
                self.sync_zeros += 1
                index += 1
                continue
            if header == 0x80 and self.sync_zeros >= 5:
                self.sync_zeros = 0
                index += 1
                continue
            self.sync_zeros = 0
            if header & 3:
                size = (1, 2, 4)[(header & 3) - 1]
                if index + 1 + size > len(self.pending):
                    break
                if not header & 4:  # Software source packet; hardware events are not text.
                    ports.setdefault(header >> 3, bytearray()).extend(self.pending[index + 1:index + 1 + size])
                index += 1 + size
            elif header == 0:
                # Synchronization/padding bytes carry no stimulus data.
                index += 1
            elif header == 0x70:
                overflow += 1
                index += 1
            elif header & 0x80:
                end = index + 1
                while end < len(self.pending) and self.pending[end] & 0x80 and end - index < 5:
                    end += 1
                if end == len(self.pending):
                    break
                if end - index >= 5:
                    errors += 1
                index = end + 1
            else:
                index += 1  # Short timestamp/extension packet.
        del self.pending[:index]
        output = {}
        for port, payload in ports.items():
            decoder = self.text_decoders.setdefault(port, codecs.getincrementaldecoder('utf-8')(errors='replace'))
            output[str(port)] = {'length': len(payload), 'base64': base64.b64encode(payload).decode(), 'text': decoder.decode(payload)}
        return {'itm_ports': output, 'overflow_packets': overflow, 'decoder_errors': errors}


class DebugSession:
    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self.tunnel: DapTunnel | None = None
        self.control: socket.socket | None = None
        self.trace: socket.socket | None = None
        self.log_path: Path | None = None
        self.tpiu: str | None = None
        self.decoder = ItmDecoder()
        self.gdb_port = self.tcl_port = self.trace_port = None

    def status(self) -> dict:
        return {'running': self.process is not None and self.process.poll() is None,
                'control_connected': self.control is not None,
                'swo_connected': self.trace is not None, 'tpiu_name': self.tpiu,
                'gdb_port': self.gdb_port, 'tcl_port': self.tcl_port,
                'trace_port': self.trace_port, 'log_tail': self.log_tail()}

    def log_tail(self) -> str:
        if not self.log_path:
            return ''
        try:
            with self.log_path.open('rb') as stream:
                stream.seek(max(0, self.log_path.stat().st_size - 8192))
                return stream.read(8192).decode(errors='replace')
        except OSError:
            return ''

    def start(self, url: str, executable: str, config_files: list[str], scripts_dir: str | None = None,
              gdb_port: int = 3333, tcl_port: int = 6666, startup_timeout_ms: int = 15000) -> dict:
        if self.process is not None:
            raise DeviceError('Stop the existing MCP OpenOCD session first')
        if not config_files:
            raise DeviceError('Provide at least one trusted local OpenOCD configuration file')
        for file in [executable, *config_files]:
            if not Path(file).is_file():
                raise DeviceError(f'File does not exist: {file}')
        if scripts_dir and not Path(scripts_dir).is_dir():
            raise DeviceError('OpenOCD scripts_dir does not exist')
        if gdb_port == tcl_port:
            raise DeviceError('GDB and Tcl ports must be different')
        for port in (gdb_port, tcl_port):
            try:
                with socket.socket() as check:
                    check.bind(('127.0.0.1', port))
            except OSError as exc:
                raise DeviceError(f'Host port {port} is already occupied') from exc
        host = urlsplit(url).hostname
        if not host:
            raise DeviceError('Invalid Multitool URL')
        fd, filename = tempfile.mkstemp(prefix='multitool-openocd-', suffix='.log')
        os.close(fd)
        self.log_path = Path(filename)
        env = os.environ.copy()
        env.pop("WE_MULTITOOL_TOKEN", None)
        env.pop("WE_MCP_TOKEN", None)
        env['WE_MULTITOOL_HOST'] = host
        argv = [str(Path(executable).resolve()), '-c', 'bindto 127.0.0.1',
                '-c', f'gdb port {gdb_port}; tcl port {tcl_port}; telnet port disabled']
        if scripts_dir:
            argv += ['-s', str(Path(scripts_dir).resolve())]
        for file in config_files:
            argv += ['-f', str(Path(file).resolve())]
        self.gdb_port, self.tcl_port = gdb_port, tcl_port
        try:
            if urlsplit(url).scheme == "wss":
                self.tunnel = DapTunnel(url)
                env["WE_MULTITOOL_HOST"] = "127.0.0.1"
                argv += ["-c", f"cmsis-dap tcp host 127.0.0.1; cmsis-dap tcp port {self.tunnel.port}"]
            with self.log_path.open('wb') as log:
                self.process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                                env=env, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            deadline = time.monotonic() + startup_timeout_ms / 1000
            while time.monotonic() < deadline:
                if self.tunnel and self.tunnel.error:
                    raise DeviceError("Debug tunnel failed: " + self.tunnel.error)
                if self.process.poll() is not None:
                    raise DeviceError('OpenOCD exited during startup: ' + self.log_tail())
                try:
                    self.control = socket.create_connection(('127.0.0.1', tcl_port), timeout=.2)
                    self.command('version', timeout=max(.001, deadline - time.monotonic()))
                    return self.status()
                except (OSError, DeviceError):
                    if self.control:
                        self.control.close()
                        self.control = None
                    time.sleep(.05)
            raise DeviceError('OpenOCD startup timed out: ' + self.log_tail())
        except (OSError, DeviceError, WebSocketError) as exc:
            self.close()
            raise DeviceError(str(exc)) from exc

    def command(self, text: str, timeout: float = 10) -> str:
        if self.control is None:
            raise DeviceError('Start an MCP OpenOCD session first')
        if '\x1a' in text:
            raise DeviceError('Tcl arguments cannot contain the protocol delimiter')
        wire = 'set mcp_code [catch {' + text + '} mcp_result]; format "MCP:%d\\n%s" $mcp_code $mcp_result'
        deadline = time.monotonic() + timeout
        data = bytearray()
        try:
            self.control.settimeout(timeout)
            self.control.sendall(wire.encode() + b'\x1a')
            while True:
                self.control.settimeout(max(.001, deadline - time.monotonic()))
                part = self.control.recv(65536)
                if not part:
                    raise OSError('OpenOCD closed the Tcl connection')
                data.extend(part)
                if len(data) > 2 * 1024 * 1024:
                    raise OSError('OpenOCD response exceeds 2 MiB')
                while b'\x1a' in data:
                    frame, _, rest = data.partition(b'\x1a')
                    data = bytearray(rest)
                    reply = frame.decode(errors='replace')
                    if not reply.startswith('MCP:'):  # Ignore greetings/notifications.
                        continue
                    code, _, result = reply.partition('\n')
                    if code != 'MCP:0':
                        raise DeviceError('OpenOCD: ' + (result.strip() or f'command failed: {text}'))
                    return result
        except OSError as exc:
            self.control.close()
            self.control = None  # Discard any late reply; never reuse a timed-out stream.
            raise DeviceError(f'OpenOCD communication failed: {exc}') from exc

    def _read_width(self, address: int, length: int) -> int:
        if address % 4 or length % 4:
            return 8
        for base, limit, driver in _FLASH_WINDOWS:
            if base <= address and address + length <= limit:
                try:
                    size = int(self.command(_FLASH_SIZE % (driver, base)), 0)
                except ValueError:
                    return 8
                if address + length <= base + size <= limit:
                    return 32
        return 8

    def read_memory(self, address: int, length: int) -> dict:
        self._range(address, length)
        width = self._read_width(address, length)
        stride = width // 8
        # Never retry a failed transfer at a different width.
        result = self.command(f'read_memory {address:#x} {width} {length // stride}', timeout=30)
        try:
            if stride == 1:
                data = bytes(int(word, 0) for word in result.split())
            else:
                data = b''.join(int(word, 0).to_bytes(4, 'little') for word in result.split())
        except (ValueError, OverflowError) as exc:
            raise DeviceError('OpenOCD returned invalid memory data') from exc
        if len(data) != length:
            raise DeviceError('OpenOCD returned an incomplete memory read')
        return {'address': address, 'length': len(data), 'base64': base64.b64encode(data).decode(), 'hex': data.hex()}

    @staticmethod
    def _range(address: int, length: int) -> None:
        if length < 1 or address < 0 or address + length > 0x100000000:
            raise DeviceError('Memory range must fit the 32-bit target address space')

    def write_memory(self, address: int, data: list[int]) -> dict:
        self._range(address, len(data))
        self.command(f'write_memory {address:#x} 8 {{' + ' '.join(str(byte) for byte in data) + '}', timeout=30)
        return {'address': address, 'length': len(data), 'written': True}

    def control_target(self, action: str) -> dict:
        command = {'halt': 'halt', 'resume': 'resume', 'step': 'step', 'reset_halt': 'reset halt'}[action]
        output = self.command(command, timeout=30)
        if action == 'step':
            self.command('wait_halt 5000', timeout=10)
        return {'action': action, 'state': self.command('[target current] curstate'), 'output': output}

    def flash(self, image: str) -> dict:
        path = Path(image)
        if not path.is_file() or path.suffix.lower() != '.elf':
            raise DeviceError('image_path must name an existing ELF file')
        output = self.command('program ' + tcl_word(path.resolve().as_posix()) + ' verify reset', timeout=120)
        return {'image_path': str(path.resolve()), 'verified': True, 'output': output}

    def start_swo(self, tpiu_name: str, trace_clock_hz: int, baudrate: int, ports: list[int], trace_port: int = 3443) -> dict:
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', tpiu_name):
            raise DeviceError('Invalid TPIU object name')
        if self.trace is not None or self.tpiu is not None:
            raise DeviceError('Stop the existing SWO capture first')
        if trace_port in (self.gdb_port, self.tcl_port):
            raise DeviceError('Trace port must differ from GDB and Tcl ports')
        try:
            with socket.socket() as check:
                check.bind(('127.0.0.1', trace_port))
        except OSError as exc:
            raise DeviceError('Trace port is occupied') from exc
        self.tpiu = tpiu_name
        try:
            self.command(f'{tpiu_name} configure -protocol uart -traceclk {trace_clock_hz} -pin-freq {baudrate} -output :{trace_port}')
            self.command(f'{tpiu_name} enable', timeout=30)
            # Cortex-M ITM port setup. Target GPIO/clock routing belongs in its config.
            self.command('mmw 0xE000EDFC 0x01000000 0; mww 0xE0000FB0 0xC5ACCE55; mww 0xE0000E80 0x00010001; mww 0xE0000E40 0; itm ports off')
            for port in sorted(set(ports)):
                self.command(f'itm port {port} on')
            self.trace = socket.create_connection(('127.0.0.1', trace_port), timeout=5)
            self.trace_port = trace_port
            self.decoder = ItmDecoder()
            return {'capturing': True, 'trace_clock_hz': trace_clock_hz, 'requested_baudrate': baudrate, 'itm_ports': sorted(set(ports)), 'trace_port': trace_port}
        except (OSError, DeviceError) as exc:
            try:
                self.stop_swo()
            except DeviceError:
                pass
            raise DeviceError(str(exc)) from exc

    def read_swo(self, timeout_ms: int = 1000, max_bytes: int = 4096) -> dict:
        if self.trace is None:
            raise DeviceError('Start SWO capture first')
        data = bytearray()
        deadline = time.monotonic() + timeout_ms / 1000
        try:
            # timeout_ms=0 performs one nonblocking read of already buffered bytes.
            while len(data) < max_bytes:
                remaining = deadline - time.monotonic()
                self.trace.settimeout(max(0, remaining))
                try:
                    part = self.trace.recv(min(4096, max_bytes - len(data)))
                except (socket.timeout, BlockingIOError):
                    break
                if not part:
                    raise DeviceError('OpenOCD closed the SWO stream')
                data.extend(part)
                if remaining <= 0:
                    break
        except OSError as exc:
            raise DeviceError(f'SWO communication failed: {exc}') from exc
        return {'length': len(data), 'base64': base64.b64encode(data).decode(), 'hex': data.hex(), **self.decoder.feed(data)}

    def stop_swo(self) -> dict:
        if self.trace:
            self.trace.close()
            self.trace = None
        name, self.tpiu = self.tpiu, None
        self.trace_port = None
        if name and self.control:
            self.command(f'{name} disable')
        return {'capturing': False}

    def stop(self, resume_target: bool = True) -> dict:
        try:
            self.stop_swo()
            if self.control and resume_target:
                if self.command('[target current] curstate') == 'halted':
                    self.command('resume')
            if self.control:
                try:
                    self.command('shutdown')
                except DeviceError:
                    pass  # OpenOCD can close Tcl without returning a shutdown reply.
        finally:
            self.close()
        return {'running': False}

    def close(self) -> None:
        for stream in (self.trace, self.control):
            if stream:
                stream.close()
        self.trace = self.control = None
        if self.process:
            if self.process.poll() is None:
                try:
                    self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=3)
            self.process = None
        if self.tunnel:
            self.tunnel.close()
            self.tunnel = None
        self.tpiu = None
        self.gdb_port = self.tcl_port = self.trace_port = None
        if self.log_path:
            try:
                self.log_path.unlink(missing_ok=True)
            except OSError:
                pass
            self.log_path = None
