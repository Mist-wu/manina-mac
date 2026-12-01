import asyncio
import base64
import json
import unittest

from bumble import att, hci
from bumble.device import Peer
from bumble.keys import MemoryKeyStore
from bumble.pairing import PairingConfig
from bumble.testing.test_utils import TwoDevices

from manina.le import BoardPeripheral, board_uuid, short


class BoardLink(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, mode, pointer, reconnect=False):
        devices = TwoDevices()
        central, peripheral = devices[0], devices[1]
        central.keystore, peripheral.keystore = MemoryKeyStore(), MemoryKeyStore()
        central.pairing_config_factory = lambda _: PairingConfig(
            sc=True, mitm=False, identity_address_type=hci.AddressType.RANDOM_DEVICE
        )
        events = []
        board = BoardPeripheral(
            peripheral,
            {
                "name": "Manina Mac 1234",
                "ble": mode == "ble",
                "net": {"mode": "sta", "ip": "192.0.2.1", "vtok": "fixture"},
                "status": {"ptr": pointer},
            },
            lambda **event: events.append(event),
        )
        advertising, scan = board.advertising()
        self.assertEqual(len(advertising), 31 if mode == "ble" else 21)
        self.assertIn(b"Manina Mac 1234", scan)
        await devices.setup_connection()
        conn = devices.connections[0]
        try:
            peer = Peer(conn)
            await peer.request_mtu(247)
            await peer.discover_all()
            (app,) = peer.get_services_by_uuid(board_uuid(0))

            def char(i):
                return app.get_required_characteristic_by_uuid(board_uuid(i))

            incoming = asyncio.get_running_loop().create_future()
            await char(2).subscribe(incoming.set_result)
            await char(3).subscribe()
            await char(4).subscribe()
            with self.assertRaises(att.ATT_Error) as denied:
                await char(5).read_value()
            self.assertEqual(
                denied.exception.error_code, att.ErrorCode.INSUFFICIENT_ENCRYPTION
            )
            self.assertFalse(board.active)
            await conn.pair()
            self.assertTrue(conn.encryption)
            self.assertEqual(json.loads(await char(5).read_value()), board.net)
            self.assertTrue(
                peripheral.keystore and await peripheral.keystore.get(board.owner)
            )
            self.assertTrue(board.active)
            await char(1).write_value(b"@17 ping", with_response=True)
            self.assertIn(
                {"event": "cmd", "line": "@17 ping", "session": board.session}, events
            )

            async def send(op, data, **target):
                await board.input(
                    dict(
                        op=op,
                        ticket=7,
                        session=board.session,
                        data=base64.b64encode(data).decode(),
                        **target,
                    )
                )
                self.assertEqual(events[-1], {"event": "ack", "ticket": 7, "ok": True})

            await send("notify", b"@17 ok", ch=2)
            services = peer.get_services_by_uuid(short(0x1812))
            if mode == "ble":
                (hid,) = services
                reports = {}
                for characteristic in hid.get_characteristics_by_uuid(short(0x2A4D)):
                    ref = characteristic.get_descriptor(short(0x2908))
                    report_id, direction = await ref.read_value()
                    if direction == 1:
                        reports[report_id] = characteristic
                self.assertEqual(set(reports), {1, 2, 3})
                for wire_id, internal, data in [
                    (
                        1,
                        4 if pointer == "abs" else 2,
                        bytes(range(6 if pointer == "abs" else 5)),
                    ),
                    (2, 1, b"\0\0\x04\0\0\0\0\0"),
                    (3, 3, b"\xb8\0"),
                ]:
                    future = asyncio.get_running_loop().create_future()
                    await reports[wire_id].subscribe(future.set_result)
                    await send("hid", data, report=internal)
                    self.assertEqual(await asyncio.wait_for(future, 1), data)
                self.assertTrue(board.ready)
            else:
                self.assertFalse(services)
            self.assertEqual(await asyncio.wait_for(incoming, 1), b"@17 ok")
        finally:
            down = asyncio.Event()
            devices.connections[1].once(conn.EVENT_DISCONNECTION, lambda *_: down.set())
            await conn.disconnect()
            await asyncio.wait_for(down.wait(), 1)
        self.assertFalse(board.active)
        self.assertFalse(board.ready)

        if reconnect:
            board.net = {"vtok": "next-session"}
            await peripheral.start_advertising(advertising_interval_min=1)
            opened = asyncio.get_running_loop().create_future()
            peripheral.once(peripheral.EVENT_CONNECTION, opened.set_result)
            again = await central.connect(peripheral.random_address)
            await opened
            await again.encrypt()
            client = Peer(again)
            await client.discover_all()
            (app,) = client.get_services_by_uuid(board_uuid(0))
            net = app.get_required_characteristic_by_uuid(board_uuid(5))
            self.assertEqual(
                json.loads(await net.read_value()), {"vtok": "next-session"}
            )
            self.assertTrue(board.ready)
            self.assertEqual(board.session, 3)
            await again.disconnect()

    async def test_bond_reconnect_restores_hid_subscriptions(self):
        await asyncio.wait_for(self.exercise("ble", "rel", reconnect=True), 8)

    async def test_single_encrypted_control_and_relative_hid(self):
        await asyncio.wait_for(self.exercise("ble", "rel"), 8)

    async def test_single_encrypted_control_and_absolute_hid(self):
        await asyncio.wait_for(self.exercise("ble", "abs"), 8)

    async def test_usb_mode_keeps_app_service_without_bluetooth_hid(self):
        await asyncio.wait_for(self.exercise("usb", "rel"), 8)
