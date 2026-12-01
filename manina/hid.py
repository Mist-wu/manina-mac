"""Board HID commands and the CH9329 standard binary protocol."""

import asyncio
import math
import struct
import threading
import time

import serial


class InputError(Exception):
    pass


class CH9329:
    def __init__(self, port, baud):
        self.port, self.baud = port, baud
        self.device = None
        self.lock = threading.Lock()
        self.ready = False

    @staticmethod
    def frame(cmd, payload):
        raw = bytes((0x57, 0xAB, 0, cmd, len(payload))) + payload
        return raw + bytes((sum(raw) & 255,))

    def exchange(self, cmd, payload=b""):
        with self.lock:
            if not self.port:
                raise InputError("configure a CH9329 serial port")
            try:
                if self.device is None:
                    self.device = serial.Serial(
                        self.port,
                        self.baud,
                        timeout=0.3,
                        write_timeout=0.3,
                        exclusive=True,
                    )
                dev = self.device
                dev.write(self.frame(cmd, payload))
                head = dev.read(5)
                if len(head) != 5 or head[:4] != bytes((0x57, 0xAB, 0, cmd | 0x80)):
                    raise InputError("CH9329 missing acknowledgement")
                body = dev.read(head[4] + 1)
                if len(body) != head[4] + 1 or sum(head + body[:-1]) & 255 != body[-1]:
                    raise InputError("CH9329 invalid reply")
                if cmd == 1:
                    if len(body) != 9:
                        raise InputError("CH9329 invalid device status")
                    self.ready = body[1] == 1
                elif body[:-1] != b"\0":
                    raise InputError("CH9329 rejected the report")
            except (OSError, serial.SerialException, InputError) as exc:
                self.ready = False
                if self.device:
                    self.device.close()
                    self.device = None
                raise InputError("USB HID bridge unavailable") from exc

    async def probe(self):
        if self.port:
            try:
                await asyncio.to_thread(self.exchange, 1)
            except InputError:
                pass

    async def report(self, rid, data):
        if not self.ready:
            raise InputError("phone USB is not enumerated")
        if rid == 1:
            cmd, payload = 2, data
        elif rid == 2:
            if data[4]:
                raise InputError("CH9329 does not support horizontal scrolling")
            cmd, payload = 5, bytes([1]) + data[:4]
        elif rid == 4:
            button, x, y, wheel = struct.unpack("<BHHb", data)
            cmd, payload = (
                4,
                struct.pack(
                    "<BBHHb",
                    2,
                    button,
                    round(x * 4095 / 32767),
                    round(y * 4095 / 32767),
                    wheel,
                ),
            )
        else:
            # WCH table, consumer report ID 2, Eject and WWW Home.
            mask = {0: b"\0\0\0", 0xB8: b"\x80\0\0", 0x223: b"\0\x08\0"}.get(
                int.from_bytes(data, "little")
            )
            if mask is None:
                raise InputError("unsupported consumer key")
            cmd, payload = 3, b"\x02" + mask
        await asyncio.to_thread(self.exchange, cmd, payload)


def ascii_key(char):
    if "a" <= char.lower() <= "z" and char.isascii() and char.isalpha():
        return (2 if char.isupper() else 0), ord(char.lower()) - 93
    plain = "1234567890-=[]\\;'`,./"
    shift = '!@#$%^&*()_+{}|:"~<>?'
    usages = [*range(30, 40), 45, 46, 47, 48, 49, 51, 52, 53, 54, 55, 56]
    for mod, chars in [(0, plain), (2, shift)]:
        if char in chars:
            return mod, usages[chars.index(char)]
    specials = {" ": 44, "\n": 40, "\r": 40, "\t": 43}
    if char in specials:
        return 0, specials[char]
    raise InputError("unsupported character")


def keyboard(combo):
    mods = 0
    keys = []
    for key in combo.split("+"):
        if key in ("ctrl", "shift", "alt", "cmd"):
            mods |= {"ctrl": 1, "shift": 2, "alt": 4, "cmd": 8}[key]
            continue
        named = {
            "enter": 40,
            "esc": 41,
            "backspace": 42,
            "tab": 43,
            "space": 44,
            "right": 79,
            "left": 80,
            "down": 81,
            "up": 82,
        }
        if key in named:
            m, k = 0, named[key]
        elif len(key) == 1:
            m, k = ascii_key(key)
        else:
            raise InputError("unknown key")
        mods |= m
        if k not in keys:
            keys.append(k)
    if len(keys) > 6:
        raise InputError("too many keys")
    return bytes([mods, 0, *keys]).ljust(8, b"\0")


def numbers(arg, low, high):
    parts = arg.split()
    if not low <= len(parts) <= high:
        raise InputError("wrong number of arguments")
    try:
        return [int(p) for p in parts]
    except ValueError as exc:
        raise InputError("invalid number") from exc


class Pointer:
    def __init__(self, report, mode, absolute):
        self.report, self.mode, self.absolute = report, mode, absolute
        self.held = 0
        self.x = self.y = 0
        self.timer = None

    async def mouse(self, dx=0, dy=0, wheel=0, pan=0):
        if self.absolute():
            if pan:
                raise InputError("absolute pointer does not support horizontal scroll")
            self.x = min(32767, max(0, self.x + dx * 50))
            self.y = min(32767, max(0, self.y + dy * 50))
            await self.report(4, struct.pack("<BHHb", self.held, self.x, self.y, wheel))
        else:
            await self.report(2, struct.pack("<Bbbbb", self.held, dx, dy, wheel, pan))

    def cancel_timer(self):
        if self.timer and self.timer != asyncio.current_task():
            self.timer.cancel()
        self.timer = None

    async def release(self):
        self.cancel_timer()
        self.held = 0
        await self.mouse()

    async def release_later(self, delay):
        await asyncio.sleep(delay)
        try:
            await self.release()
        except (InputError, OSError):
            pass

    async def move(self, dx, dy, step):
        if self.absolute():
            limit = 32767 // 50 + 1
            dx, dy = (max(-limit, min(limit, value)) for value in (dx, dy))
        length = math.ceil(math.hypot(dx, dy) / min(40, max(1, step)))
        if length > 4096:
            raise InputError("move exceeds 4096 reports")
        x = y = 0

        # pace.c uses lround, which rounds half steps away from zero.
        def upto(delta, i):
            magnitude = (2 * abs(delta) * i + length) // (2 * length)
            return -magnitude if delta < 0 else magnitude

        for i in range(1, length + 1):
            nx, ny = upto(dx, i), upto(dy, i)
            await self.mouse(nx - x, ny - y)
            x, y = nx, ny
            await asyncio.sleep(0.008)

    async def stroke(self, rid, data, duration):
        await self.report(rid, data)
        try:
            await asyncio.sleep(duration)
        finally:
            await self.report(rid, bytes(len(data)))

    async def reset(self):
        await self.release()
        await self.report(1, bytes(8))
        await self.report(3, bytes(2))

    async def run(self, cmd, arg):
        if cmd in ("press", "click", "release", "reset", "homescreen") and arg:
            raise InputError("unexpected argument")
        if cmd in ("press", "press_for", "click", "flick"):
            delay = numbers(arg, 1, 1)[0] if cmd == "press_for" else 0
            if cmd == "press_for" and not 1 <= delay <= 60000:
                raise InputError("hold must be 1..60000 ms")
            if cmd == "flick":
                dx, dy, *speed = numbers(arg, 2, 3)
            self.cancel_timer()
            self.held = 1
            await self.mouse()
            if cmd == "press_for":
                self.timer = asyncio.create_task(self.release_later(delay / 1000))
            elif cmd in ("click", "flick"):
                try:
                    if cmd == "click":
                        await asyncio.sleep(0.06)
                    else:
                        await self.move(dx, dy, speed[0] if speed else 10)
                finally:
                    await self.release()
        elif cmd == "release":
            await self.release()
        elif cmd == "reset":
            await self.reset()
        elif cmd == "move":
            dx, dy, *speed = numbers(arg, 2, 3)
            await self.move(dx, dy, speed[0] if speed else 10)
        elif cmd == "home":
            args = numbers(arg, 0, 2)
            bt = self.mode() == "ble"
            gap = args[0] if args else (4 if bt else 2)
            up = args[1] if len(args) == 2 else (10 if bt else 25)
            if not 1 <= gap <= 30 or not 0 <= up <= 60:
                raise InputError("invalid home interval or count")
            for dx, dy in [(-127, 0)] * 25 + [(0, -127)] * up:
                await self.mouse(dx, dy)
                await asyncio.sleep(gap / 1000)
        elif cmd == "abs" and self.absolute():
            x, y, *step = numbers(arg, 2, 3)
            x, y = max(0, min(x, 32767)), max(0, min(y, 32767))
            ox, oy = self.x, self.y
            count = (
                min(
                    250,
                    1
                    + max(abs(x - ox), abs(y - oy))
                    // max(64, step[0] if step else 245),
                )
                if self.held
                else 1
            )
            for i in range(1, count + 1):
                self.x, self.y = (
                    ox + math.trunc((x - ox) * i / count),
                    oy + math.trunc((y - oy) * i / count),
                )
                await self.mouse()
                await asyncio.sleep(0.008 if self.held else 0.06)
        elif cmd == "scroll":
            wheel, *pan = numbers(arg, 1, 2)
            await self.mouse(
                wheel=max(-127, min(wheel, 127)),
                pan=max(-127, min(pan[0], 127)) if pan else 0,
            )
        elif cmd == "homescreen" or (cmd == "key" and arg == "eject"):
            if cmd == "homescreen" and self.mode() == "ble":
                raise InputError(
                    "no Home key over Bluetooth HID: swipe up from the home bar"
                )
            await self.stroke(
                3, struct.pack("<H", 0x223 if cmd == "homescreen" else 0xB8), 0.04
            )
        elif cmd == "key":
            await self.stroke(1, keyboard(arg), 0.03)
        elif cmd == "type":
            start = time.monotonic()
            total = len(arg.encode())
            for i, char in enumerate(arg):
                try:
                    if time.monotonic() - start > 4:
                        raise InputError("budget")
                    mod, key = ascii_key(char)
                    await self.stroke(1, bytes([mod, 0, key, 0, 0, 0, 0, 0]), 0.01)
                except InputError as exc:
                    raise InputError(f"typed {i} of {total}: {exc}") from exc
        else:
            raise InputError("unknown command")
        return "ok"
