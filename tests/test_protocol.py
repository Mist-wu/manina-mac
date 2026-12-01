import asyncio
import json
import os
import pty
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from manina.hid import CH9329, InputError, Pointer, keyboard
from manina.service import RADIO, ROOT
from manina.video import CONFIG, IDR, RESUME, SNAP, STARTCODE, Media, mac

TOKEN = "00112233445566778899aabbccddeeff"
NONCE = "0f0e0d0c0b0a09080706050403020100"
UPSTREAM = (
    Path(os.environ.get("MANINA_UPSTREAM", ROOT.parent / "esp32-iphone-agent"))
    / "ios/IPhoneAgent"
)
CODE = b"\0\0\0\1"


class Protocol(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owners = []
        self.media = Media(None, self.owners.append, lambda: True, lambda: 1234)
        self.media.token = TOKEN

    @unittest.skipUnless(RADIO.exists(), "run ./build first")
    async def test_status_never_starts_bluetooth_pairing(self):
        radio = await asyncio.create_subprocess_exec(
            RADIO, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
        )
        try:
            # Exercise the native state loop without starting BLE advertising.
            for request in [
                *(
                    {"op": "state", "session": 0, "ble": enabled}
                    for enabled in (True, True, False, True, True)
                ),
            ]:
                radio.stdin.write(json.dumps(request).encode() + b"\n")
                await radio.stdin.drain()
                if request["op"] == "state":
                    event = json.loads(
                        await asyncio.wait_for(radio.stdout.readline(), 5)
                    )
                    self.assertFalse(event["ready"])
                    if not request["ble"]:
                        self.assertFalse(event["listening"])
        finally:
            radio.stdin.close()
            await asyncio.wait_for(radio.wait(), 5)

    async def test_known_vectors(self):
        self.assertEqual(
            mac(TOKEN, "video " + NONCE).hex(),
            "df20947056845d461c448d63b048d4ba21b3d9bf15ca7fda2be7177c74184655",
        )
        key = mac(TOKEN, "video key " + NONCE)[:16]
        cipher = Cipher(algorithms.AES(key), modes.CTR(bytes(16))).encryptor()
        self.assertEqual(
            (
                cipher.update(b"LAN video test: one stream, ")
                + cipher.update(b"two records.")
            ).hex(),
            "b037da6112e1e944aa5fd0a4deeccaf1f01160c01da943a1d4cd0e907946ef384efbd4183b60b93d",
        )

    async def auth(self, port, valid=True):
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"chal\n")
        self.assertEqual(await r.readexactly(6), b"\x24\0chal")
        nonce = (await r.readexactly(32)).decode()
        digest = mac(TOKEN, "video " + nonce).hex() if valid else "00" * 32
        w.write(f"auth {digest}\n".encode())
        self.assertEqual(await r.read(2), b"\0\0" if valid else b"")
        return r, w, nonce

    async def test_auth_and_reconnect(self):
        async with await asyncio.start_server(
            self.media.serve, "127.0.0.1", 0
        ) as server:
            p = server.sockets[0].getsockname()[1]
            _, w, _ = await self.auth(p, False)
            w.close()
            self.assertIsNone(self.media.owner)
            r, w, _ = await self.auth(p)
            r2, w2, _ = await self.auth(p)
            self.assertEqual(await r.read(), b"")
            self.assertIsNotNone(self.media.link)
            w2.write(b"ka\n")
            self.assertEqual(await r2.readexactly(2), b"\0\0")
            self.media.disconnect()
            self.assertNotEqual(self.media.token, TOKEN)
            self.assertEqual(await r2.read(), b"")
            w.close()
            w2.close()
            await w.wait_closed()
            await w2.wait_closed()

    async def test_pinned_airplay_before_app_pairing(self):
        for peer, linked in [("127.0.0.2", True), ("127.0.0.1", False)]:
            with self.subTest(peer=peer, linked=linked):
                media = Media(
                    None,
                    self.owners.append,
                    lambda linked=linked: linked,
                    lambda: 15,
                    peer,
                )
                media.accept_video(
                    CODE + b"\x67\x42" + CODE + b"\x68\x10" + CODE + b"\x65\x88"
                )
                self.assertEqual(media.ap, "streaming")
                self.assertEqual(media.received_frames, 1)
                cached = media.cached()
                self.assertTrue(cached)
                async with await asyncio.start_server(
                    media.serve, "127.0.0.1", 0
                ) as server:
                    r, w = await asyncio.open_connection(
                        "127.0.0.1", server.sockets[0].getsockname()[1]
                    )
                    self.assertEqual(await asyncio.wait_for(r.read(1), 2), b"")
                    w.close()
                    await w.wait_closed()
                media.disconnect()
                self.assertEqual(media.owner, peer)
                self.assertEqual(media.cached(), cached)
                self.assertIsNone(media.link)

    async def test_snapshot_after_stop_and_first_keyframe_after_restart(self):
        m = self.media
        m.model = "iPhone16,2"
        m.begin_mirror()
        self.assertEqual(m.model, "iPhone16,2")
        m.accept_video(CODE + b"\x41\xaa")
        with self.assertRaisesRegex(InputError, "waiting for keyframe"):
            await m.snap()
        m.accept_video(CODE + b"\x67\x42" + CODE + b"\x68\x10" + CODE + b"\x65\x88")
        cached, last = m.cached(), m.last_frame
        m.end_mirror()
        self.assertEqual((m.ap, m.model, m.last_frame), ("idle", "", last))
        self.assertEqual([unit.flags for unit in cached], [CONFIG, IDR])
        m.send_ble = AsyncMock()
        await m.snap()
        m.send_ble.assert_awaited_once_with(cached, SNAP)
        m.begin_mirror()
        self.assertEqual(m.cached(), [])
        with self.assertRaisesRegex(InputError, "no video"):
            await m.snap()

    async def test_frozen_gop_and_resume_at_live_edge(self):
        m = self.media
        m.link = Mock(sound=False, resume_next=False, following=False)
        m.send_tcp = Mock(return_value=True)
        with patch("manina.video.MAX_CACHE", 12), patch("manina.video.MAX_TAIL", 12):
            m.accept_video(CODE + b"\x67\x42" + CODE + b"\x68\x10" + CODE + b"\x65\x88")
            for i in (1, 2):
                m.accept_video(CODE + bytes([0x41, i]))
            self.assertTrue(m.frozen)
            self.assertEqual(m.gop_bytes, 12)
            self.assertEqual(m.cached(), [])
            with self.assertRaisesRegex(InputError, "video frozen"):
                await m.snap()
            m.replay_tcp(m.gop[-1].ms)
            self.assertEqual(m.send_tcp.call_args_list[-2].args, ([m.tail[0]], RESUME))
            m.replay_tcp(m.tail[-1].ms)
            self.assertTrue(m.link.resume_next)
            m.accept_video(CODE + b"\x41\x03")
            self.assertEqual(m.send_tcp.call_args.args, ([m.tail[-1]], RESUME))
            self.assertFalse(m.link.resume_next)
            m.accept_video(CODE + b"\x41\x04")
            self.assertTrue(m.tail_trimmed)
            m.replay_tcp(m.gop[-1].ms)
            self.assertFalse(m.link.following)
            m.send_tcp.reset_mock()
            m.accept_video(CODE + b"\x41\x05")
            m.send_tcp.assert_not_called()
            m.accept_video(CODE + b"\x65\x06")
            self.assertTrue(m.link.following)
            self.assertFalse(m.frozen)
            self.assertFalse(m.tail)
            m.send_tcp.assert_called_once()

    async def test_hid(self):
        calls = []

        async def send(r, d):
            calls.append((r, d))

        pointer = Pointer(send, lambda: "ble", lambda: False)
        await pointer.run("move", "13 -11 8")
        moves = [struct.unpack("<Bbbbb", d) for r, d in calls]
        self.assertEqual(
            (sum(m[1] for m in moves), sum(m[2] for m in moves)), (13, -11)
        )
        await pointer.run("press_for", "10")
        await asyncio.sleep(0.03)
        self.assertEqual(calls[-1], (2, bytes(5)))
        self.assertEqual(keyboard("cmd+shift+a"), bytes([10, 0, 4, 0, 0, 0, 0, 0]))
        await pointer.run("key", "eject")
        self.assertEqual(calls[-2:], [(3, b"\xb8\0"), (3, b"\0\0")])
        with self.assertRaises(InputError):
            await pointer.run("type", "汉")

    async def test_firmware_gesture_steps(self):
        reports = []

        async def collect(_, data):
            reports.append(data)

        relative = Pointer(collect, lambda: "ble", lambda: False)
        await relative.run("move", "5 -1 3")
        self.assertEqual(
            [struct.unpack("<Bbbbb", data)[1:3] for data in reports], [(3, -1), (2, 0)]
        )
        reports.clear()
        absolute = Pointer(collect, lambda: "ble", lambda: True)
        await absolute.run("press", "")
        await absolute.run("abs", "133 5 64")
        self.assertEqual(
            [struct.unpack("<BHHb", data)[1:3] for data in reports],
            [(0, 0), (44, 1), (88, 3), (133, 5)],
        )
        reports.clear()
        await absolute.run("move", "100000 0 40")
        self.assertEqual(len(reports), 17)
        self.assertEqual(struct.unpack("<BHHb", reports[-1]), (1, 32767, 5, 0))

    async def test_wch_serial(self):
        master, slave = pty.openpty()
        dev = CH9329(os.ttyname(slave), 9600)
        captured = []

        def chip():
            f = os.fdopen(os.dup(master), "rb", buffering=0)
            for cmd in (1, 2, 5, 4, 3):
                head = f.read(5)
                body = f.read(head[4] + 1)
                captured.append(head + body)
                data = b"\x30\1" + bytes(6) if cmd == 1 else bytes(1)
                os.write(master, CH9329.frame(cmd | 128, data))
            f.close()

        t = threading.Thread(target=chip, daemon=True)
        t.start()
        try:
            await dev.probe()
            self.assertTrue(dev.ready)
            await dev.report(1, keyboard("a"))
            await dev.report(2, struct.pack("<Bbbbb", 1, -1, 2, 0, 0))
            await dev.report(4, struct.pack("<BHHb", 0, 32767, 0, 0))
            await dev.report(3, b"\xb8\0")
            self.assertEqual(captured[0], bytes.fromhex("57 ab 00 01 00 03"))
            self.assertEqual(captured[2][5:-1], bytes.fromhex("01 01 ff 02 00"))
            self.assertEqual(captured[3][5:-1], bytes.fromhex("02 00 ff 0f 00 00 00"))
            self.assertEqual(captured[4][5:-1], bytes.fromhex("02 80 00 00"))
        finally:
            if dev.device:
                dev.device.close()
            t.join(1)
            os.close(master)
            os.close(slave)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and (UPSTREAM / "Video/VideoAssembler.swift").exists(),
        "comparison needs ffmpeg and the original checkout",
    )
    async def test_original_app_decoder(self):
        def run(args, **kwargs):
            return subprocess.check_output(args, **kwargs)

        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            await asyncio.to_thread(
                run,
                [
                    "swiftc",
                    ROOT / "tests/Decode.swift",
                    UPSTREAM / "Video/VideoAssembler.swift",
                    UPSTREAM / "Board/LanAuth.swift",
                    UPSTREAM / "Board/BoardProtocol.swift",
                    UPSTREAM / "Audio/AudioRecord.swift",
                    "-o",
                    tmp / "decode",
                ],
            )
            stream = await asyncio.to_thread(
                run,
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=480x320:rate=5",
                    "-frames:v",
                    "4",
                    "-threads",
                    "1",
                    "-c:v",
                    "libx264",
                    "-x264-params",
                    "aud=1:bframes=0",
                    "-f",
                    "h264",
                    "pipe:1",
                ],
            )
            (tmp / "original.h264").write_bytes(stream)
            aus = []
            for nal in filter(None, STARTCODE.split(stream)):
                if nal[0] & 31 == 9:
                    aus.append(bytearray())
                aus[-1].extend(CODE + nal)
            async with await asyncio.start_server(
                self.media.serve, "127.0.0.1", 0
            ) as server:
                r, w, nonce = await self.auth(server.sockets[0].getsockname()[1])
                w.write(b"audio\nka\n")
                self.assertEqual(await r.readexactly(2), b"\0\0")
                for au in aus:
                    self.media.accept_video(au)
                self.media.audio_frame(bytes([1, 2, 3, 4]), 480)
                self.media.audio_end()
                w.write(b"ka\n")
                raw = bytearray()
                while True:
                    size = await asyncio.wait_for(r.readexactly(2), 3)
                    n = int.from_bytes(size, "little")
                    if not n:
                        break
                    raw.extend(size + await r.readexactly(n))
                (tmp / "records").write_bytes(raw)
                w.close()
                await w.wait_closed()
            out = await asyncio.to_thread(
                run,
                [tmp / "decode", tmp / "records", tmp / "decoded.h264", TOKEN, nonce],
                text=True,
            )
            self.assertIn("0 chunk gaps", out)

            def digest(path):
                return run(
                    ["ffmpeg", "-v", "error", "-i", path, "-f", "framemd5", "pipe:1"]
                )

            self.assertEqual(
                digest(tmp / "original.h264"), digest(tmp / "decoded.h264")
            )
