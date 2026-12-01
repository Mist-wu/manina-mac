"""Handshake using a temporary identity against the real native receiver on loopback."""

import asyncio
import hashlib
import plistlib
import struct
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from manina.service import RECEIVER


@unittest.skipUnless(RECEIVER.exists(), "run ./build first")
class Receiver(unittest.IsolatedAsyncioTestCase):
    async def test_rtsp_pairing(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = await asyncio.create_subprocess_exec(
                RECEIVER,
                "Manina Protocol Test",
                "02:00:00:00:AE:01",
                str(Path(tmp) / "key"),
                "480",
                "1040",
                "5",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
            )
            try:
                typ, n, port = struct.unpack(
                    "<cII", await asyncio.wait_for(proc.stdout.readexactly(9), 5)
                )
                self.assertEqual((typ, n), (b"R", 0))
                r, w = await asyncio.open_connection("127.0.0.1", port)
                connected = await asyncio.wait_for(proc.stdout.readexactly(9), 3)
                self.assertEqual(struct.unpack("<cII", connected), (b"C", 0, 0))
                seq = 0

                async def request(method, path, body=b""):
                    nonlocal seq
                    seq += 1
                    head = f"{method} {path} RTSP/1.0\r\nCSeq: {seq}\r\n"
                    if body:
                        head += f"Content-Length: {len(body)}\r\nContent-Type: application/octet-stream\r\n"
                    w.write((head + "\r\n").encode() + body)
                    hdr = (
                        (await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 3))
                        .decode()
                        .split("\r\n")
                    )
                    self.assertIn("200 OK", hdr[0])
                    fields = dict(
                        x.lower().split(": ", 1) for x in hdr[1:] if ": " in x
                    )
                    return await r.readexactly(int(fields.get("content-length", 0)))

                info = plistlib.loads(await request("GET", "/info"))
                self.assertEqual(
                    (info["name"], info["displays"][0]["maxFPS"]),
                    ("Manina Protocol Test", 5),
                )
                signing = ed25519.Ed25519PrivateKey.generate()
                ident = signing.public_key().public_bytes_raw()
                device_key = await request("POST", "/pair-setup", ident)
                self.assertEqual(device_key, info["pk"])
                exchange = x25519.X25519PrivateKey.generate()
                pub = exchange.public_key().public_bytes_raw()
                reply = await request("POST", "/pair-verify", b"\1\0\0\0" + pub + ident)
                self.assertEqual(len(reply), 96)
                other = reply[:32]
                shared = exchange.exchange(
                    x25519.X25519PublicKey.from_public_bytes(other)
                )

                def derive(label):
                    return hashlib.sha512(label + shared).digest()[:16]

                ctr = Cipher(
                    algorithms.AES(derive(b"Pair-Verify-AES-Key")),
                    modes.CTR(derive(b"Pair-Verify-AES-IV")),
                ).encryptor()
                ed25519.Ed25519PublicKey.from_public_bytes(device_key).verify(
                    ctr.update(reply[32:]), other + pub
                )
                sig = ctr.update(signing.sign(pub + other))
                await request("POST", "/pair-verify", bytes(4) + sig)
                w.close()
                await w.wait_closed()
            finally:
                proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), 3)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
                self.assertEqual(proc.returncode, 0)
