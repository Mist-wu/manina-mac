"""Exercise numbered app commands through the coordinator and a bonded ATT link."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bumble import hci
from bumble.device import Peer
from bumble.keys import JsonKeyStore, MemoryKeyStore
from bumble.pairing import PairingConfig
from bumble.testing.test_utils import TwoDevices

from manina import service
from manina.le import BoardPeripheral, board_uuid, short


class AppConnection(unittest.IsolatedAsyncioTestCase):
    async def test_app_unpairs_then_a_fresh_phone_pairs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch.multiple(service, STATE=root, SOCKET=root / "control.sock"),
                patch.object(service, "physical_network", return_value="127.0.0.1"),
            ):
                # Reserve an ephemeral video port in tests so a live service can coexist.
                start_server = asyncio.start_server

                async def listen(callback, host, port, **kwargs):
                    return await start_server(callback, host, 0, **kwargs)

                with patch.object(asyncio, "start_server", listen):
                    for cycle in range(2):
                        async with asyncio.timeout(8):
                            await self.session(root, cycle)

    async def session(self, root, cycle):
        board = service.Board(SimpleNamespace(radio="usb:0"))
        devices = TwoDevices()
        phone, radio = devices[0], devices[1]
        if cycle:
            phone.static_address = hci.Address("EF:00:00:00:00:11")
        phone.keystore = MemoryKeyStore()
        bond_file = root / "le-bonds.json"
        radio.keystore = JsonKeyStore(filename=str(bond_file))
        phone.pairing_config_factory = lambda _: PairingConfig(
            sc=True, mitm=False, identity_address_type=hci.AddressType.RANDOM_DEVICE
        )
        events = asyncio.StreamReader()

        def emit(**event):
            events.feed_data(json.dumps(event).encode() + b"\n")

        peripheral = BoardPeripheral(
            radio,
            {
                "name": board.name,
                "net": board.net(),
                "ble": True,
                "status": board.status(),
                "owner": board.cfg.get("le_owner"),
            },
            emit,
        )

        async def send(**message):
            await peripheral.input(message)

        board.radio_send = send
        running = asyncio.Event()

        async def helpers():
            board.radio = SimpleNamespace(stdout=events)
            tasks = [
                asyncio.create_task(board.radio_events()),
                asyncio.create_task(board.commands()),
            ]
            try:
                running.set()
                await board.stop.wait()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        board.run_helpers = helpers
        service_task = asyncio.create_task(board.run())
        try:
            await running.wait()
            await devices.setup_connection()
            conn = devices.connections[0]
            peer = Peer(conn)
            await peer.request_mtu(247)
            await peer.discover_all()
            (app,) = peer.get_services_by_uuid(board_uuid(0))

            def char(i):
                return app.get_required_characteristic_by_uuid(board_uuid(i))

            replies = asyncio.Queue()
            await char(2).subscribe(replies.put_nowait)
            await char(3).subscribe()
            await char(4).subscribe()
            await conn.pair()
            self.assertEqual(json.loads(await char(5).read_value()), board.net())

            async def command(request, expected):
                await char(1).write_value(request, with_response=True)
                self.assertEqual(await replies.get(), expected)

            await command(b"100101 ping", b"100101 ok")
            self.assertTrue(board.linked)
            self.assertEqual(board.cfg["le_owner"], str(phone.static_address))
            self.assertTrue(bond_file.is_file())
            (hid,) = peer.get_services_by_uuid(short(0x1812))
            keyboard = asyncio.Queue()
            for report in hid.get_characteristics_by_uuid(short(0x2A4D)):
                ref = await report.get_descriptor(short(0x2908)).read_value()
                if ref == bytes((1, 1)):
                    await report.subscribe()
                elif ref == bytes((2, 1)):
                    await report.subscribe(keyboard.put_nowait)
            await board.state()
            await command(b"100102 key enter", b"100102 ok")
            self.assertEqual(await keyboard.get(), bytes((0, 0, 40, 0, 0, 0, 0, 0)))
            self.assertEqual(await keyboard.get(), bytes(8))
            if cycle == 0:
                await command(b"100103 unpair", b"100103 ok")
                await (
                    conn.disconnect()
                )  # the unmodified app disconnects immediately on acknowledgement
                await service_task
                self.assertFalse(bond_file.exists())
                cfg = service.cfg_read()
                for key in (
                    "le_owner",
                    "le_peer_profile",
                    "le_subscriptions",
                    "le_forget_pending",
                ):
                    self.assertNotIn(key, cfg)
                self.assertIn("le_irk", cfg)
            else:
                await conn.disconnect()
        finally:
            board.stop.set()
            await service_task
