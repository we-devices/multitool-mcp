import shutil
import struct
import subprocess
from contextlib import contextmanager

import pytest

from dut_mcp.backtrace import Stack
from dut_mcp.symbols import Stop
from test_debug import call
from test_dut_mcp import make_server


@pytest.fixture
def program(tmp_path):
    gcc = shutil.which("arm-none-eabi-gcc")
    if not gcc:
        pytest.skip("Arm GNU compiler required for ELF integration test")
    src = tmp_path / "trace.S"
    src.write_text(""".syntax unified
.thumb
.global main
.thumb_func
main:
    .cfi_startproc
    .cfi_undefined lr
    bl parent
    b .
    .cfi_endproc
    .size main, .-main
.thumb_func
parent:
    .cfi_startproc
    push {r4, lr}
    .cfi_def_cfa_offset 8
    .cfi_offset lr, -4
    bl leaf
    b .
    .cfi_endproc
    .size parent, .-parent
.thumb_func
leaf:
    .cfi_startproc
    udf #0
    .cfi_endproc
    .size leaf, .-leaf
""")
    path = tmp_path / "linked test.elf"
    subprocess.run([gcc, "-g", "-mcpu=cortex-m4", "-mthumb", "-nostdlib",
                    "-Wl,-Ttext=0x1000,-e,main", src, "-o", path], check=True)
    return str(path)


def test_offline_symbolize(program):
    server, ws = make_server()
    result = call(server, "swd_symbolize", image_path=program, addresses=[0x100f,0x1002,0x100f,0])
    leaf, main, duplicate, missing = result["structuredContent"]["locations"]
    assert leaf == duplicate and leaf["function"] == "leaf" and leaf["line"] == 25
    assert main["function"] == "main" and main["file"].endswith("trace.S")
    assert missing["function"] is missing["line"] is None
    assert not ws.sent


@pytest.mark.parametrize("psp,extended", [(False,False),(True,True)])
def test_halted_fault_backtrace(program, psp, extended, monkeypatch):
    server, ws = make_server()
    sp = 0x20000200
    top = sp + (104 if extended else 32) + 4
    lr = (0xfffffffd if psp else 0xfffffff9) - (16 if extended else 0)
    regs = {f"r{i}":0 for i in range(13)}
    regs.update(pc=0x3000, xpsr=3, lr=lr, sp=0x20000100, msp=0x20000100 if psp else sp, psp=sp)
    data = {0x10000100:[0x52832], 0x1000010c:[64], 0xe000ed28:[65536,1<<30],
            sp:[0,0,0,0,0,0x100d,0x100e,0x01000200], top:[0,0x1005]}

    def command(text):
        if text == "[target current] curstate":
            return "halted"
        assert text.startswith("get_reg {")
        return " ".join(f"{k} {v:#x}" for k,v in regs.items())

    def read(address, length):
        values = data[address]
        return {"hex":struct.pack(f"<{len(values)}I",*values).ljust(length,bytes(1)).hex()}

    monkeypatch.setattr(server.tools.debug,"command",command)
    monkeypatch.setattr(server.tools.debug,"read_memory",read)
    report = call(server,"swd_backtrace",image_path=program)["structuredContent"]
    assert report["origin"] == "candidate_exception_frame"
    assert [r["function"] for r in report["frames"]] == ["leaf","parent","main"]
    assert report["stop_reason"] == "end_of_stack"
    assert not ws.sent
    regs["lr"] = 123
    report = call(server,"swd_backtrace",image_path=program)["structuredContent"]
    assert report["origin"] == "halted_cpu" and report["stop_reason"] == "outside_elf_code"


def test_bounds_and_invalid_requests():
    server, ws = make_server()
    for addresses in ([], [-1], [True], [0]*65):
        assert call(server,"swd_symbolize",image_path="bad.elf",addresses=addresses)["isError"]
    assert call(server,"swd_backtrace",image_path="missing.elf")["isError"]
    assert not ws.sent
    stack = Stack(lambda *_: pytest.fail("read outside capture"),0x2000fff8,2048)
    for address in (0x2000fff4,0x2000fff9,0x20010000):
        with pytest.raises(Stop):
            stack.word(address)


@pytest.mark.parametrize("sp,target", [
    (0x20000200, None),
    (0x20027fd8, dict(family="stm32l452re", ram_base=0x20000000, ram_kib=160)),
    (0x20005fd8, dict(family="nrf52", ram_base=0x20000000, ram_kib=24)),
])
def test_detached_snapshot(program, monkeypatch, sp, target):
    server, ws = make_server()
    regs = {f"r{i}":0 for i in range(13)}
    regs.update(pc=0x3000,xpsr=3,lr=0xfffffff9,sp=sp,msp=sp)
    stack = struct.pack("<10I",0,90,0,0,0,0x100d,0x100e,0x01000000,0,0x1005)
    fault = dict(cfsr=65536,hfsr=1<<30,flags=["UNDEFINSTR","FORCED"])
    saved = dict(status="captured",stack_address=sp,stack_hex=stack.hex(),
                 snapshot=dict(registers=regs,uptime_us=12345,fault=fault))
    if target is not None:
        saved["snapshot"]["target"] = target
    reads = []

    @contextmanager
    def embedded(url,session):
        assert session == "a"*32
        def request(name,**kwargs):
            reads.append((name,kwargs))
            return saved
        yield request

    monkeypatch.setattr("dut_mcp.backtrace._embedded",embedded)
    args = dict(image_path=program,capture_session="a"*32)
    trace = call(server,"swd_backtrace",**args)["structuredContent"]
    assert reads == [("crash_read",{})] and not ws.sent
    assert trace["capture_uptime_us"] == 12345
    assert [f["function"] for f in trace["frames"]] == ["leaf","parent","main"]
    saved.update(id=7)
    saved["snapshot"]["unix_ms"]=1700000000123
    trace=call(server,"swd_backtrace",capture_id=7,**args)["structuredContent"]
    assert reads[-1] == ("crash_read",{"id":7})
    assert trace["capture_id"]==7 and trace["capture_unix_ms"]==1700000000123
    assert call(server,"swd_backtrace",image_path=program,capture_id=7)["isError"]
    if target is not None:
        saved["stack_hex"] = (stack + b"extra").hex()
        assert call(server,"swd_backtrace",**args)["isError"]
        saved["snapshot"]["target"] = {"ram_kib": 160}
        assert call(server,"swd_backtrace",**args)["isError"]
        saved["snapshot"]["target"] = target
    saved["stack_hex"] = stack[:32].hex()
    assert call(server,"swd_backtrace",**args)["structuredContent"]["stop_reason"]=="stack_limit"
    saved["status"]="expired"
    assert call(server,"swd_backtrace",**args)["isError"]
    assert call(server,"swd_backtrace",embedded_session="b"*32,**args)["isError"]
