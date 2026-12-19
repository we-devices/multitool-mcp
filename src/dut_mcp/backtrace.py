"""Unwind saved Cortex-M captures or a live nRF52832 through OpenOCD or an embedded session."""
from __future__ import annotations

from contextlib import contextmanager
import http.client
import json
import re
import struct
from urllib.parse import urlsplit

from .device import DeviceError
from .websocket import WebSocketError, device_context, operator_token
from .symbols import Stop, image, unwind


@contextmanager
def _embedded(url, session):
    if not re.fullmatch("[0-9a-fA-F]{32}", session):
        raise DeviceError("Expected a 32-digit embedded session key")
    endpoint = urlsplit(url)
    if endpoint.scheme not in {"ws", "wss"} or not endpoint.hostname:
        raise DeviceError("Configure WE_MULTITOOL_URL with the Multitool ws:// or wss:// address")
    try:
        context = device_context(endpoint.scheme)
        token = operator_token()
    except (WebSocketError, OSError) as exc:
        raise DeviceError(str(exc)) from exc
    if not token:
        raise DeviceError("Set WE_MULTITOOL_TOKEN for embedded MCP access")
    if context:
        conn = http.client.HTTPSConnection(endpoint.hostname, endpoint.port, timeout=10, context=context)
    else:
        conn = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=10)

    def call(name, **kw):
        body = {"jsonrpc":"2.0", "id":1, "method":"tools/call",
                "params":{"name":"swd_"+name, "arguments":{"session":session, **kw}}}
        try:
            conn.request("POST", "/mcp", json.dumps(body),
                         {"Content-Type":"application/json", "Accept":"application/json, text/event-stream",
                          "Authorization": "Bearer " + token})
            response = conn.getresponse()
            raw = response.read(65537)
            if response.status != 200 or len(raw) > 65536:
                raise DeviceError("Invalid embedded HTTP response")
            result = json.loads(raw)["result"]
            text = result["content"][0]["text"]
            if result["isError"]:
                raise DeviceError(text)
            return json.loads(text)
        except (OSError, http.client.HTTPException, KeyError, IndexError, ValueError) as exc:
            raise DeviceError("Cannot read embedded MCP session") from exc
    try:
        yield call
    finally:
        conn.close()


class Stack:
    def __init__(self, read, start, limit, ram_end=0x20010000):
        self.start = start
        self.end = min(ram_end, start + limit)
        self.read = read
        self.cache = {}

    def word(self, addr):
        if addr % 4 or addr < self.start or addr + 4 > self.end:
            raise Stop("stack_limit")
        base = self.start + (addr-self.start)//128 * 128
        if base not in self.cache:
            self.cache[base] = self.read(base, min(128, self.end-base))
        return struct.unpack_from("<I", self.cache[base], addr-base)[0]


def _host_registers(debug):
    if debug.command("[target current] curstate").strip() != "halted":
        raise DeviceError("Halt before requesting a backtrace")
    names = [f"r{i}" for i in range(13)] + ["sp","lr","pc","msp","psp","xpsr"]
    words = debug.command("get_reg {" + " ".join(names) + "}").split()
    if len(words) != 2*len(names) or set(words[::2]) != set(names):
        raise DeviceError("Incomplete Cortex-M register set")
    return dict(zip(words[::2], (int(x,0) for x in words[1::2])))


def _capture(elf, registers, memory, max_frames, stack_bytes, saved=None):
    def read(addr, size):
        data = bytes.fromhex(memory(addr, size)["hex"])
        if len(data) != size:
            raise DeviceError("Short debug read")
        return data

    ram_base, ram_end = saved["ram_range"] if saved is not None else (0x20000000, 0x20010000)
    r = registers()
    if saved is None and (read(0x10000100,4) != bytes.fromhex("32280500")
                          or int.from_bytes(read(0x1000010c,4),"little") != 64):
        raise DeviceError("Backtrace requires an nRF52832 with 64 KiB SRAM")
    exception = r["xpsr"] & 511
    context = {n:r[f"r{n}"] for n in range(4,12)}
    context.update({13:r["sp"], 14:r["lr"], 15:r["pc"]})
    report = {"exception":exception, "origin":"halted_cpu"}
    # Reconstruct the interrupted context only at a plausible fault entry.
    # The floating-point extension follows the eight core words.
    if 3 <= exception <= 6:
        if saved is None:
            cf, hf = struct.unpack("<II", read(0xe000ed28,8))
        else:
            cf, hf = saved["fault"]["cfsr"], saved["fault"]["hfsr"]
        report.update(cfsr=cf,hfsr=hf)
        lr = r["lr"]
        if lr in (0xfffffff1,0xfffffff9,0xfffffffd,0xffffffe1,0xffffffe9,0xffffffed) and not cf & 0x3838:
            sp = r["psp" if lr & 4 else "msp"]
            size = 32 if lr & 16 else 104
            if sp % 4 == 0 and ram_base <= sp <= ram_end-size:
                words = struct.unpack("<8I",read(sp,32))
                xpsr = words[7]
                before = sp + size + (4 if xpsr & 512 else 0)
                if (before <= ram_end and xpsr & (1<<24) and not words[6] & 1
                        and bool(xpsr & 511) != bool(lr & 8)):
                    context.update({13:before, 14:words[5], 15:words[6]})
                    report["origin"] = "candidate_exception_frame"
        if report["origin"] == "halted_cpu":
            report["warning"] = "Could not validate interrupted context. Showing handler frames only."
    sp = context[13]
    if sp % 4 or not ram_base <= sp <= ram_end:
        raise DeviceError("SP outside aligned target SRAM")
    if saved is not None:
        stack_bytes = min(stack_bytes, max(0, saved["stack_end"] - sp))
    frames, reason = unwind(elf,context,Stack(read,sp,stack_bytes,ram_end),max_frames)
    if registers() != r:
        raise DeviceError("Register context changed during capture")
    locations = elf.lookup([r["pc"]] + [frame["pc"] for frame in frames])
    for frame, location in zip(frames,locations[1:]):
        frame.update(location)
    return dict(report, halted_location=locations[0], frames=frames, stop_reason=reason)


def _retained(elf, result, max_frames, stack_bytes):
    if result["status"] != "captured":
        raise DeviceError(f"No complete crash capture ({result['status']})")
    saved = result["snapshot"]
    base = result["stack_address"]
    data = bytes.fromhex(result["stack_hex"])
    # Legacy reports predate target metadata and were restricted to the 64 KiB nRF52832.
    target = saved.get("target", {"ram_base": 0x20000000, "ram_kib": 64})
    if not isinstance(target, dict):
        raise DeviceError("Invalid saved target map")
    start, kib = target.get("ram_base"), target.get("ram_kib")
    if type(start) is not int or type(kib) is not int or start < 0 or start % 4 or kib <= 0:
        raise DeviceError("Invalid saved target map")
    end = start + 1024*kib
    if (end > 1 << 32 or type(base) is not int or base % 4 or
            not start <= base < base+len(data) <= end or len(data) > 8192):
        raise DeviceError("Invalid saved stack range")

    def memory(addr, size):
        offset = addr-base
        if offset < 0 or offset+size > len(data):
            raise DeviceError("Frame outside captured stack")
        return {"hex":data[offset:offset+size].hex()}

    trace = _capture(elf,lambda: saved["registers"],memory,max_frames,stack_bytes,
                     dict(saved,stack_end=base+len(data),ram_range=(start,end)))
    trace.update(capture_uptime_us=saved["uptime_us"],flags=saved["fault"]["flags"])
    if "id" in result:
        trace["capture_id"] = result["id"]
    if "unix_ms" in saved:
        trace["capture_unix_ms"] = saved["unix_ms"]
    if "resume_error" in result:
        trace["resume_error"] = result["resume_error"]
    return trace


def backtrace(debug, url, image_path, embedded_session=None, max_frames=16, stack_bytes=2048,
              capture_session=None, capture_id=None):
    if capture_id is not None and capture_session is None:
        raise DeviceError("capture_id requires capture_session")
    if capture_session is not None and embedded_session is not None:
        raise DeviceError("Choose either a retained capture or a live session")
    with image(image_path) as elf:
        if capture_session is not None:
            with _embedded(url,capture_session) as call:
                result = call("crash_read") if capture_id is None else call("crash_read",id=capture_id)
            return _retained(elf,result,max_frames,stack_bytes)
        if embedded_session is None:
            return _capture(elf, lambda: _host_registers(debug), debug.read_memory, max_frames, stack_bytes)
        with _embedded(url,embedded_session) as call:
            return _capture(elf, lambda: call("read_registers")["registers"],
                            lambda a,n: call("read_memory",address=a,length=n), max_frames, stack_bytes)
