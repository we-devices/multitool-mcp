"""Versioned CBOR messages carried in binary WE Multitool WebSocket frames."""

import math
import struct

VERSION = 1
MESSAGE = 0
SPI = 1
UART_RX = 2
MAX_PACKET = 16384
MAX_DEPTH = 12
MAX_INT = (1 << 53) - 1


def encode(message: dict) -> bytes:
    packet = bytearray((VERSION, MESSAGE))

    def head(major: int, value: int) -> None:
        if value < 24:
            packet.append((major << 5) | value)
            return
        width = 1 if value <= 0xff else 2 if value <= 0xffff else 4 if value <= 0xffffffff else 8
        packet.append((major << 5) | (23 + width.bit_length()))
        packet.extend(value.to_bytes(width, "big"))

    def write(value, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise ValueError("Device message is nested too deeply")
        if value is None or isinstance(value, bool):
            packet.append(0xf6 if value is None else 0xf5 if value else 0xf4)
        elif type(value) is int and abs(value) <= MAX_INT:
            head(0 if value >= 0 else 1, value if value >= 0 else -1 - value)
        elif type(value) is float and math.isfinite(value):
            packet.extend(b"\xfb" + struct.pack(">d", value))
        elif isinstance(value, str):
            if "\0" in value:
                raise ValueError("Use byte strings for data containing NUL")
            data = value.encode("utf-8")
            head(3, len(data))
            packet.extend(data)
        elif isinstance(value, bytes):
            head(2, len(value))
            packet.extend(value)
        elif isinstance(value, list):
            if value and all(type(byte) is int and 0 <= byte <= 255 for byte in value):
                write(bytes(value), depth)
            else:
                head(4, len(value))
                for item in value:
                    write(item, depth + 1)
        elif isinstance(value, dict):
            head(5, len(value))
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError("Device messages require text keys")
                write(key, depth + 1)
                write(item, depth + 1)
        else:
            raise ValueError("Unsupported device message value")
        if len(packet) > MAX_PACKET:
            raise ValueError("Device message is too large")

    write(message, 0)
    return bytes(packet)


def decode(packet: bytes) -> dict:
    if len(packet) < 2 or len(packet) > MAX_PACKET or packet[0] != VERSION:
        raise ValueError("Invalid device packet header")
    if packet[1] == UART_RX:
        return {"type": "uart_response", "event": "rx", "data": packet[2:]}
    if packet[1] != MESSAGE:
        raise ValueError("Unexpected device packet type")
    offset = 2

    def take(length: int) -> bytes:
        nonlocal offset
        if length > len(packet) - offset:
            raise ValueError("Truncated device message")
        data = packet[offset:offset + length]
        offset += length
        return data

    def read(depth: int):
        if depth > MAX_DEPTH:
            raise ValueError("Device message is nested too deeply")
        tag = take(1)[0]
        major, info = tag >> 5, tag & 31
        if major == 7:
            if info in (20, 21, 22):
                return {20: False, 21: True, 22: None}[info]
            if info == 27:
                value = struct.unpack(">d", take(8))[0]
                if math.isfinite(value):
                    return value
            raise ValueError("Unsupported CBOR simple value")
        if info < 24:
            value = info
        elif info <= 27:
            value = int.from_bytes(take(1 << (info - 24)), "big")
        else:
            raise ValueError("Invalid CBOR length")
        if major in (0, 1):
            result = value if major == 0 else -1 - value
            if abs(result) <= MAX_INT:
                return result
        elif major == 2:
            return list(take(value))
        elif major == 3:
            return take(value).decode("utf-8")
        elif major == 4 and value <= len(packet) - offset:
            return [read(depth + 1) for _ in range(value)]
        elif major == 5 and value * 2 <= len(packet) - offset:
            result = {}
            for _ in range(value):
                key = read(depth + 1)
                if not isinstance(key, str) or key in result:
                    raise ValueError("Invalid CBOR map key")
                result[key] = read(depth + 1)
            return result
        raise ValueError("Unsupported or malformed CBOR item")

    result = read(0)
    if not isinstance(result, dict) or offset != len(packet):
        raise ValueError("Device response must contain one CBOR map")
    return result
