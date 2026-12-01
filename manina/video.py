"""H.264/AAC from UxPlay to the native app's BLE and authenticated TCP records."""

import asyncio
import hashlib
import hmac
import re
import secrets
import struct
import time
from collections import deque
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .hid import InputError

START, END, IDR, CONFIG, BENCH, SNAP, RESUME, AUDIO = (1 << n for n in range(8))
STARTCODE = re.compile(b"\x00\x00(?:\x00)?\x01")
MAX_CACHE = 8 << 20


@dataclass(frozen=True)
class Unit:
    flags: int
    ms: int
    data: bytes


def mac(token, message):
    return hmac.new(token.encode(), message.encode(), hashlib.sha256).digest()


class Link:
    def __init__(self, writer, token, nonce):
        self.writer = writer
        key = mac(token, "video key " + nonce)[:16]
        self.crypt = Cipher(algorithms.AES(key), modes.CTR(bytes(16))).encryptor()
        self.audio = False
        self.sound = False
        self.audio_seq = 0

    def record(self, data):
        self.writer.write(struct.pack("<H", len(data)) + self.crypt.update(data))


class Media:
    def __init__(self, ble_send, set_owner, allowed, now_ms, pinned_owner=None):
        self.ble_send, self.set_owner, self.allowed, self.now_ms = (
            ble_send,
            set_owner,
            allowed,
            now_ms,
        )
        self.token = secrets.token_hex(16)
        self.link = None
        self.seq = 0
        self.received_frames = 0
        self.mtu = 20
        self.pinned_owner = pinned_owner
        self.owner = pinned_owner
        self.streaming = False
        self.epoch = 0
        self.frames = deque()
        self.bytes_queued = 0
        self.wanted = asyncio.Event()
        self.path_lock = asyncio.Lock()
        self.sound_timer = None
        self.reset()

    def reset(self):
        self.epoch += 1
        self.clear_queue()
        self.config = b""
        self.gop = []
        self.gop_bytes = 0
        self.frozen = False
        self.last_frame = None
        self.latest_ts = -1
        self.ap = "idle"
        self.model = ""
        self.need_key = True
        if self.sound_timer:
            self.sound_timer.cancel()
            self.sound_timer = None
        if self.link:
            self.audio_end()

    def clear_queue(self):
        self.frames.clear()
        self.bytes_queued = 0

    def disconnect(self):
        self.streaming = False
        if self.link:
            self.link.writer.close()
            self.link = None
        self.token = secrets.token_hex(16)
        if self.pinned_owner:
            self.epoch += 1
            self.clear_queue()
        else:
            self.owner = None
            self.set_owner("127.0.0.1")
            self.reset()

    def enqueue(self, units):
        for unit in units:
            self.frames.append(unit)
            self.bytes_queued += len(unit.data)
        self.wanted.set()

    def accept_video(self, data):
        nals = [n for n in STARTCODE.split(data)[1:] if n]
        if not nals:
            return
        cfg = b"".join(b"\0\0\0\1" + n for n in nals if n[0] & 31 in (7, 8))
        if cfg and cfg != self.config:
            self.config, self.gop, self.gop_bytes = cfg, [], 0
            self.need_key = True
        content = [n for n in nals if n[0] & 31 not in (7, 8)]
        if not any(n[0] & 31 in (1, 5) for n in content):
            return
        key = any(n[0] & 31 == 5 for n in content)
        self.received_frames += 1
        self.last_frame = time.monotonic()
        self.ap = "streaming"
        stamp = max(self.now_ms(), self.latest_ts + 1)
        self.latest_ts = stamp
        unit = Unit(
            IDR if key else 0,
            stamp & 0xFFFFFFFF,
            b"".join(b"\0\0\0\1" + n for n in content),
        )
        if key:
            self.gop, self.gop_bytes, self.frozen = [], 0, False
            if not self.config:
                return
            self.need_key = False
        if self.need_key:
            return
        if self.gop_bytes + len(unit.data) > MAX_CACHE:
            self.gop, self.gop_bytes, self.frozen = [], 0, True
        if not self.frozen:
            self.gop.append(unit)
            self.gop_bytes += len(unit.data)
        units = [Unit(CONFIG, unit.ms, self.config), unit] if key else [unit]
        if self.link:
            self.send_tcp(units)
        elif self.streaming:
            if self.bytes_queued + len(data) > 2 << 20:
                self.clear_queue()
                self.need_key = not key
            if not self.need_key:
                self.enqueue(units)

    def cached(self, at=None):
        if not self.gop:
            return []
        if at is not None:
            for i, unit in enumerate(self.gop):
                if unit.ms == at:
                    tail = self.gop[i + 1 :]
                    if tail:
                        first, *rest = tail
                        return [Unit(first.flags | RESUME, first.ms, first.data), *rest]
                    # At the live edge: replay from IDR; this also sets up a fresh decoder.
                    break
        return [Unit(CONFIG, self.gop[0].ms, self.config), *self.gop]

    def chunks(self, unit, room, flags):
        body = struct.pack("<I", unit.ms) + unit.data
        for i in range(0, len(body), room - 3):
            part = body[i : i + room - 3]
            f = (
                unit.flags
                | flags
                | (START if not i else 0)
                | (END if i + len(part) == len(body) else 0)
            )
            packet = struct.pack("<HB", self.seq, f) + part
            self.seq = (self.seq + 1) & 65535
            yield packet

    def send_tcp(self, units, flags=0):
        link = self.link
        if not link or link.writer.is_closing():
            return False
        for unit in units:
            if link.writer.transport.get_write_buffer_size() > MAX_CACHE + (2 << 20):
                link.writer.close()
                return False
            for part in self.chunks(unit, 1400, flags):
                link.record(part)
        return True

    async def send_ble(self, units, flags=0):
        epoch = self.epoch
        async with self.path_lock:
            for unit in units:
                for part in self.chunks(unit, max(8, self.mtu), flags):
                    if epoch != self.epoch or self.link or not self.allowed():
                        raise InputError("video path changed")
                    await self.ble_send(part)

    async def ble_worker(self):
        while True:
            await self.wanted.wait()
            self.wanted.clear()
            while self.frames:
                unit = self.frames.popleft()
                self.bytes_queued -= len(unit.data)
                try:
                    await self.send_ble([unit])
                except InputError:
                    self.clear_queue()
                    break

    async def snap(self):
        units = self.cached()
        if not units:
            raise InputError(
                "video frozen (restart screen mirroring)"
                if self.frozen
                else "no video (start screen mirroring)"
            )
        if self.link:
            if not self.send_tcp(units, SNAP):
                raise InputError("video send failed")
        else:
            await self.send_ble(units, SNAP)

    def audio_frame(self, data, ts):
        link = self.link
        if (
            not link
            or not link.audio
            or not data
            or data == b"\x00\x68\x34\x00"
            or len(data) > 65524
        ):
            return
        if (
            link.writer.is_closing()
            or link.writer.transport.get_write_buffer_size() > MAX_CACHE
        ):
            return
        flags = AUDIO | (0 if link.sound else START)
        link.record(
            struct.pack("<HBII", link.audio_seq, flags, self.now_ms() & 0xFFFFFFFF, ts)
            + data
        )
        link.audio_seq = (link.audio_seq + 1) & 65535
        link.sound = True
        if self.sound_timer:
            self.sound_timer.cancel()
        self.sound_timer = asyncio.get_running_loop().call_later(0.5, self.audio_end)

    def audio_end(self):
        link = self.link
        if link and link.sound and not link.writer.is_closing():
            link.record(
                struct.pack(
                    "<HBII", link.audio_seq, AUDIO | END, self.now_ms() & 0xFFFFFFFF, 0
                )
            )
            link.sound = False
            link.audio_seq = (link.audio_seq + 1) & 65535

    async def serve(self, reader, writer):
        local = None

        async def line(timeout):
            data = await asyncio.wait_for(reader.readline(), timeout)
            if not data or len(data) > 256:
                raise ValueError("invalid line")
            return data.decode("ascii").strip().split()

        try:
            peer = writer.get_extra_info("peername")[0]
            if self.pinned_owner and self.pinned_owner != peer:
                return
            if not self.allowed() or await line(4) != ["chal"]:
                return
            epoch_token = self.token
            nonce = secrets.token_hex(16)
            writer.write(b"\x24\0chal" + nonce.encode())
            await writer.drain()
            cmd = await line(5)
            if (
                not self.allowed()
                or self.token != epoch_token
                or len(cmd) not in (2, 4)
                or cmd[0] != "auth"
                or not hmac.compare_digest(
                    cmd[1], mac(self.token, "video " + nonce).hex()
                )
            ):
                return
            at = int(cmd[3]) if len(cmd) == 4 and cmd[2] == "at" else None
            local = Link(writer, self.token, nonce)
            if self.link:
                self.link.writer.close()
            self.link = local
            self.epoch += 1
            self.clear_queue()
            self.owner = peer
            self.set_owner(self.owner)
            local.record(b"")
            self.send_tcp(self.cached(at))
            while self.link is local:
                cmd = await line(9)
                if self.link is not local:
                    break
                if cmd == ["ka"]:
                    local.record(b"")
                elif cmd == ["audio"]:
                    local.audio = True
                elif cmd == ["resync"] or cmd[:1] == ["resume"]:
                    if cmd[0] == "resume":
                        local.record(b"")
                    self.send_tcp(
                        self.cached(
                            int(cmd[2]) if len(cmd) == 3 and cmd[1] == "at" else None
                        )
                    )
                else:
                    break
                await writer.drain()
        except (ValueError, OSError, TimeoutError):
            pass
        finally:
            if local is not None and self.link is local:
                self.link = None
                if self.streaming:
                    self.enqueue(self.cached())
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
