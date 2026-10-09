import base64
import json
import socket
import subprocess

import pytest

from dut_mcp.debug import DebugSession, ItmDecoder, tcl_word
from dut_mcp.device import DeviceError
from test_dut_mcp import FakeSocket, make_server


def call(server, name, **args):
    return server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                          'params': {'name': name, 'arguments': args}})['result']


def test_probe_matches_event_and_preserves_uart_data():
    server, transport = make_server([
        {'type': 'swd_status', 'event': 'status', 'enabled': False},
        {'type': 'uart_response', 'data': base64.b64encode(b'log').decode()},
        {'type': 'swd_status', 'event': 'enable', 'error': False, 'enabled': True, 'swo': 17},
    ])
    result = call(server, 'swd_enable', swclk_pin=8, swdio_pin=3, nreset_pin=18, swo_pin=17)
    assert result['structuredContent']['enabled']
    assert transport.sent == [{'type': 'swd_enable', 'swclk': 8, 'swdio': 3, 'nreset': 18, 'swo': 17}]
    assert call(server, 'uart_read', timeout_ms=0)['structuredContent']['text_utf8'] == 'log'


@pytest.mark.parametrize('args', [
    {'swclk_pin': 8, 'swdio_pin': 8},
    {'swclk_pin': 8, 'swdio_pin': 3, 'swo_pin': 18, 'nreset_pin': 18},
    {'swclk_pin': 26, 'swdio_pin': 3},
    {'swclk_pin': True, 'swdio_pin': 3},
])
def test_invalid_probe_pins_do_not_access_device(args):
    server, transport = make_server()
    assert call(server, 'swd_enable', **args)['isError']
    assert not transport.sent


def test_probe_defaults_and_occupied_pin_error():
    server, transport = make_server([{'type': 'swd_status', 'event': 'enable', 'error': True, 'data': 'ESP_ERR_INVALID_STATE'}])
    assert call(server, 'swd_enable', swclk_pin=8, swdio_pin=3)['isError']
    assert transport.sent[0]['nreset'] == -1
    assert transport.sent[0]['swo'] == -1


def test_session_rejects_another_debug_client():
    server, _ = make_server([{'type': 'swd_status', 'event': 'status', 'enabled': True, 'client_connected': True}])
    result = call(server, 'swd_session_start', executable='openocd.exe', config_files=['target.cfg'])
    assert result['isError']
    assert server.tools.debug.process is None


def test_swo_requires_selected_pin():
    server, _ = make_server([{'type': 'swd_status', 'event': 'status', 'enabled': True, 'swo': -1}])
    assert call(server, 'swo_start', tpiu_name='stm32l4x.tpiu', trace_clock_hz=80000000)['isError']


def test_debug_annotations_and_argument_limits():
    server, _ = make_server()
    tools = server.tools.tools
    assert tools['swd_status'].definition()['annotations']['readOnlyHint']
    assert tools['swd_read_memory'].definition()['annotations']['readOnlyHint']
    assert not tools['swo_read'].definition()['annotations']['readOnlyHint']
    assert tools['swd_flash'].definition()['annotations']['destructiveHint']
    assert tools['swd_write_memory'].definition()['annotations']['destructiveHint']
    assert call(server, 'swd_session_stop', resume_target='true')['isError']
    assert call(server, 'swd_session_start', executable='x', config_files=[])['isError']
    assert call(server, 'swd_write_memory', address=0, data=[])['isError']
    assert call(server, 'swo_read', timeout_ms=30001)['isError']


def test_itm_fragmentation_hardware_packets_sync_and_utf8():
    decoder = ItmDecoder()
    assert decoder.feed(b'\x01\xc3')['itm_ports']['0']['text'] == ''
    assert decoder.feed(b'\x01\xa9')['itm_ports']['0']['text'] == 'é'
    assert decoder.feed(b'\x09')['itm_ports'] == {}
    assert decoder.feed(b'X\x05Y')['itm_ports']['1']['text'] == 'X'
    decoder.feed(b'\x00' * 5)
    result = decoder.feed(b'\x80\x01Z\x70')
    assert result['itm_ports']['0']['text'] == 'Z'
    assert result['overflow_packets'] == 1
    assert decoder.feed(b'\xc0')['itm_ports'] == {}
    assert decoder.feed(b'\x01\x01Q')['itm_ports']['0']['text'] == 'Q'


def test_swo_read_bounds_without_discarding_following_packets():
    debug = DebugSession()
    debug.trace = FakeSocket(b'\x01A\x01B')
    one = debug.read_swo(timeout_ms=0, max_bytes=1)
    assert one['length'] == 1 and not one['itm_ports']
    two = debug.read_swo(timeout_ms=0, max_bytes=1)
    assert two['itm_ports']['0']['text'] == 'A'
    three = debug.read_swo(timeout_ms=0, max_bytes=2)
    assert three['itm_ports']['0']['text'] == 'B'


class ControlSocket(FakeSocket):
    def __init__(self, incoming):
        super().__init__(incoming)
        self.closed = False
    def close(self):
        self.closed = True


def test_tcl_greeting_errors_and_late_reply_cleanup():
    debug = DebugSession()
    debug.control = ControlSocket(b'\x1aMCP:0\nhello\x1a')
    assert debug.command('version') == 'hello'
    debug.control = ControlSocket(b'MCP:1\nprotected\x1a')
    with pytest.raises(DeviceError, match='protected'):
        debug.command('halt')
    sock = ControlSocket(b'')
    debug.control = sock
    with pytest.raises(DeviceError, match='closed'):
        debug.command('halt')
    assert sock.closed and debug.control is None
    with pytest.raises(DeviceError, match='session'):
        debug.command('halt')


def test_tcl_quote_prevents_substitution_and_group_escape():
    tkinter = pytest.importorskip('tkinter')
    interpreter = tkinter.Tcl()
    path = 'C:/my {target}/$config/[wrong]/file; puts bad.elf'
    # Execute the same nested catch form used by the transport.
    assert interpreter.eval('catch {set value ' + tcl_word(path) + '} result; set result') == path


def test_memory_response_and_range_validation():
    debug = DebugSession()
    debug.control = ControlSocket(b'MCP:0\n0x00 0xff 0x10\x1a')
    assert debug.read_memory(0x08000000, 3)['hex'] == '00ff10'
    with pytest.raises(DeviceError, match='32-bit'):
        debug.read_memory(0xffffffff, 2)
    debug.control = ControlSocket(b'MCP:0\n0xff\x1a')
    with pytest.raises(DeviceError, match='incomplete'):
        debug.read_memory(0, 2)


def test_startup_failure_terminates_owned_process(monkeypatch, tmp_path):
    executable = tmp_path / 'openocd.exe'; executable.write_text('test')
    config = tmp_path / 'target.cfg'; config.write_text('test')
    class Process:
        terminated = False
        def poll(self): return None
        def wait(self, timeout):
            if not self.terminated: raise subprocess.TimeoutExpired('openocd', timeout)
            return 0
        def terminate(self): self.terminated = True
    process = Process()
    args = {}
    def spawn(argv, **kwargs):
        args.update(argv=argv, **kwargs)
        return process
    monkeypatch.setattr(subprocess, 'Popen', spawn)
    def refused(*args, **kwargs): raise ConnectionRefusedError('test')
    monkeypatch.setattr(socket, 'create_connection', refused)
    debug = DebugSession()
    with pytest.raises(DeviceError, match='startup timed out'):
        debug.start('ws://192.168.0.128/ws', str(executable), [str(config)],
                    gdb_port=54331, tcl_port=54332, startup_timeout_ms=10)
    assert process.terminated and debug.process is None
    assert args['env']['WE_MULTITOOL_HOST'] == '192.168.0.128'
    assert 'shell' not in args  # Popen defaults to shell=False.


def test_swo_setup_error_rolls_back_target_state(monkeypatch):
    debug = DebugSession()
    commands = []
    def command(text, timeout=10):
        commands.append(text)
        if text.endswith(' enable'): raise DeviceError('unsupported')
        return ''
    debug.control = ControlSocket(b'')
    monkeypatch.setattr(debug, 'command', command)
    with pytest.raises(DeviceError, match='unsupported'):
        debug.start_swo('stm32l4x.tpiu', 80000000, 100000, [0], 54333)
    assert commands[-1] == 'stm32l4x.tpiu disable'
    assert debug.tpiu is None and debug.trace is None


def test_single_step_waits_for_halt_before_reporting_state(monkeypatch):
    debug = DebugSession()
    commands = []
    def command(text, timeout=10):
        commands.append(text)
        return 'halted' if text == '[target current] curstate' else ''
    monkeypatch.setattr(debug, 'command', command)
    assert debug.control_target('step')['state'] == 'halted'
    assert commands == ['step', 'wait_halt 5000', '[target current] curstate']
