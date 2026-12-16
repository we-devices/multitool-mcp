"""Read trusted local Cortex-M ELFs. No target code or debugger scripts are executed."""
from __future__ import annotations

from bisect import bisect_right
from contextlib import contextmanager
from pathlib import Path
import posixpath
import struct

from .device import DeviceError


@contextmanager
def image(image_path: str):
    try:
        from elftools.elf.elffile import ELFFile
        from elftools.common.exceptions import ELFError, DWARFError
    except ImportError as exc:
        raise DeviceError("Install multitool-mcp[symbols] for ELF support") from exc
    path = Path(image_path)
    try:
        if not path.is_file() or path.suffix.lower() != ".elf":
            raise DeviceError("Expected a trusted local .elf file")
        with path.open("rb") as stream:
            elf = ELFFile(stream)
            if (elf.elfclass != 32 or not elf.little_endian or elf["e_machine"] != "EM_ARM"
                    or elf["e_type"] != "ET_EXEC"):
                raise DeviceError("Expected a linked little-endian Arm ELF32 executable")
            yield Image(elf)
    except (OSError, ELFError, DWARFError, struct.error, IndexError, AssertionError) as exc:
        raise DeviceError(f"ELF or DWARF read failed: {exc}") from exc


def _text(value):
    return value.decode(errors="replace").replace(chr(92), "/")


def _source(cu, program, state):
    # DWARF 5 indexes both tables from zero. Earlier versions reserve
    # directory zero for the compilation directory and number files from 1.
    base = int(program.header.version < 5)
    idx = state.file - base
    if not 0 <= idx < len(program.header.file_entry):
        return {}
    entry = program.header.file_entry[idx]
    comp = cu.get_top_DIE().attributes.get("DW_AT_comp_dir")
    path = _text(comp.value) if comp else ""
    for part in ((program.header.include_directory[entry.dir_index-base]
                  if entry.dir_index >= base else b""), entry.name):
        name = _text(part)
        path = name if name[1:3] == ":/" else posixpath.join(path, name)
    return {"file": posixpath.normpath(path), "line": state.line}


class Image:
    def __init__(self, elf):
        self.dwarf = elf.get_dwarf_info(follow_links=False)
        self.code = []
        self.functions = {}
        for section in elf.iter_sections():
            if section["sh_flags"] & 6 == 6:
                self.code.append((section["sh_addr"], section["sh_addr"] + section["sh_size"]))
            if section["sh_type"] == "SHT_SYMTAB":
                for sym in section.iter_symbols():
                    if sym["st_info"]["type"] == "STT_FUNC" and sym["st_shndx"] != "SHN_UNDEF":
                        addr = sym["st_value"] & ~1
                        if addr not in self.functions or sym["st_size"] > self.functions[addr][1]:
                            self.functions[addr] = (sym.name, sym["st_size"])
        self.starts = sorted(self.functions)
        self._unwind = None

    def executable(self, pc):
        return any(lo <= pc < hi for lo, hi in self.code)

    def lookup(self, addresses):
        unique = sorted({a & ~1 for a in addresses if self.executable(a & ~1)})
        lines = {}
        for cu in self.dwarf.iter_CUs():
            program = self.dwarf.line_program_for_CU(cu)
            if not program:
                continue
            prev = None
            for item in program.get_entries():
                row = item.state
                if row is None:
                    continue
                if prev and prev.line:
                    i = bisect_right(unique, prev.address - 1)
                    while i < len(unique) and unique[i] < row.address:
                        lines[unique[i]] = _source(cu, program, prev)
                        i += 1
                prev = None if row.end_sequence else row
        results = []
        for a in addresses:
            pc = a & ~1
            result = {"address": a, "pc": pc, "function": None, "file": None, "line": None}
            idx = bisect_right(self.starts, pc) - 1
            if idx >= 0 and self.executable(pc):
                start = self.starts[idx]
                name, size = self.functions[start]
                if pc == start or pc < start + size:
                    result.update(function=name, offset=pc-start)
            result.update(lines.get(pc, {}))
            results.append(result)
        return results

    def rules(self, pc):
        from elftools.dwarf.callframe import FDE
        d = self.dwarf
        if self._unwind is None:
            entries = d.CFI_entries() if d.has_CFI() else []
            if d.has_EH_CFI():
                entries = entries + d.EH_CFI_entries()
            self._unwind = [e for e in entries if isinstance(e, FDE)]
        for entry in self._unwind:
            start = entry["initial_location"]
            if start <= pc < start + entry["address_range"]:
                rows = entry.get_decoded().table
                return next((r for r in reversed(rows) if r["pc"] <= pc), None)
        return None


def symbolize(image_path, addresses):
    with image(image_path) as elf:
        return {"locations": elf.lookup(addresses)}


class Stop(Exception):
    """An unwind boundary. Keep already recovered frames."""


def _caller(row, regs, stack):
    cfa = row["cfa"]
    if cfa.expr is not None or cfa.reg not in regs:
        raise Stop("unsupported_cfa")
    sp = regs[cfa.reg] + cfa.offset
    if sp < regs[13] or sp % 4:
        raise Stop("invalid_caller_sp")
    if sp > stack.end:
        raise Stop("stack_limit")
    # All rules in one row refer to the same original register set.
    caller = {13: sp}
    for n in range(4, 15):
        if n == 13:
            continue
        rule = row.get(n)
        if rule is None or rule.type == "SAME_VALUE":
            if n in regs:
                caller[n] = regs[n]
        elif rule.type == "OFFSET":
            caller[n] = stack.word(sp + rule.arg)
        elif rule.type == "VAL_OFFSET":
            caller[n] = sp + rule.arg
        elif rule.type == "REGISTER" and rule.arg in regs:
            caller[n] = regs[rule.arg]
        elif rule.type != "UNDEFINED":
            raise Stop("unsupported_register_rule")
    if 14 not in caller:
        raise Stop("end_of_stack")
    ret = caller.pop(14)
    if not ret & 1 or ret >= 0xffffff00 or ret < 3:
        raise Stop("invalid_return_or_exception_boundary")
    # Thumb return addresses point past the call. Look inside it, including
    # when the instruction immediately precedes a function boundary.
    caller[15] = (ret & ~1) - 2
    return caller


def unwind(elf, regs, stack, max_frames):
    frames, seen = [], set()
    reason = "frame_limit"
    try:
        for _ in range(max_frames):
            pc, sp = regs[15] & ~1, regs[13]
            if (pc, sp) in seen:
                raise Stop("cycle")
            if not elf.executable(pc):
                raise Stop("outside_elf_code")
            seen.add((pc, sp))
            frames.append({"pc": pc, "sp": sp})
            row = elf.rules(pc)
            if row is None:
                raise Stop("missing_unwind_info")
            regs = _caller(row, regs, stack)
    except Stop as exc:
        reason = str(exc)
    return frames, reason
