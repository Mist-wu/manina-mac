"""Board GATT and HID over GATT on a dedicated standard Bluetooth controller."""

import asyncio
import base64
import json
import os
import struct
import sys
import time

from bumble import att, gatt, hci
from bumble.core import UUID, AdvertisingData, BaseBumbleError
from bumble.device import Device
from bumble.keys import JsonKeyStore
from bumble.pairing import PairingConfig, PairingDelegate
from bumble.transport import open_transport
from bumble.transport.common import TransportInitError
from usb1 import USBError

from .service import STATE

C = gatt.Characteristic
R, W, N, FAST = C.READ, C.WRITE, C.NOTIFY, C.WRITE_WITHOUT_RESPONSE
READ = C.READABLE | C.READ_REQUIRES_ENCRYPTION
WRITE = C.WRITEABLE | C.WRITE_REQUIRES_ENCRYPTION
NOTIFY_IDS = (2, 3, 4)
MOUSE = bytes.fromhex(
    "05 01 09 02 a1 01 85 01 09 01 a1 00 05 09 19 01 29 05 15 00 25 01 75 01 95 05 81 02 75 03 95 01 81 01 05 01 09 30 09 31 09 38 15 81 25 7f 75 08 95 03 81 06 05 0c 0a 38 02 95 01 81 06 c0 c0"
)
ABS_MOUSE = bytes.fromhex(
    "05 01 09 02 a1 01 85 01 09 01 a1 00 05 09 19 01 29 03 15 00 25 01 75 01 95 03 81 02 95 05 81 03 05 01 09 30 09 31 15 00 26 ff 7f 35 00 46 ff 7f 75 10 95 02 81 02 09 38 15 81 25 7f 35 00 45 00 75 08 95 01 81 06 c0 c0"
)
KEYBOARD = bytes.fromhex(
    "05 01 09 06 a1 01 85 02 05 07 19 e0 29 e7 15 00 25 01 75 01 95 08 81 02 95 01 75 08 81 01 95 05 75 01 05 08 19 01 29 05 91 02 95 01 75 03 91 01 95 06 75 08 15 00 26 ff 00 05 07 19 00 2a ff 00 81 00 c0"
)
CONSUMER = bytes.fromhex(
    "05 0c 09 01 a1 01 85 03 15 00 26 ff 03 19 00 2a ff 03 75 10 95 01 81 00 c0"
)


def board_uuid(index):
    return UUID(f"6e400001-a9e8-4b1b-9c39-6d6f8a3c{index:04x}")


def short(code):
    return UUID.from_16_bits(code)


def encoded(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def emit(**message):
    print(json.dumps(message, separators=(",", ":")), flush=True)


class PairingWindow(PairingDelegate):
    def __init__(self, board, connection):
        super().__init__()
        self.board = board
        self.connection = connection

    async def accept(self):
        if self.connection is not self.board.connection:
            return False
        if self.board.owner:
            return str(self.connection.peer_address) == self.board.owner
        return time.monotonic() < self.board.pair_until


class BoardPeripheral:
    def __init__(self, device, config, event=emit):
        self.device, self.event = device, event
        self.name = config["name"]
        self.owner = config.get("owner")
        self.net, self.status = config["net"], config["status"]
        self.ble = config["ble"]
        self.absolute = self.status.get("ptr") == "abs"
        self.pair_until = time.monotonic() + 180
        self.connection = None
        self.session = 0
        self.active = False
        self.bonded = asyncio.Event()
        self.subscriptions = set()
        self.reports = {}
        self.cccd_updates = {}
        self.saved_cccd = config.get("subscriptions") or {}
        self.profile = ("ble-" + self.status.get("ptr", "rel")) if self.ble else "usb"
        self.saved_profile = self.peer_profile = config.get("peer_profile")
        self.change_task = None
        self.protocol = 1
        self.suspended = False
        self.app = {
            1: C(
                board_uuid(1),
                W | FAST,
                WRITE,
                gatt.CharacteristicValue(write=self.command),
            ),
            2: C(board_uuid(2), N, 0, b""),
            3: C(
                board_uuid(3),
                R | N,
                READ,
                gatt.CharacteristicValue(read=lambda _: encoded(self.status)),
            ),
            4: C(board_uuid(4), N, 0, b""),
            5: C(
                board_uuid(5),
                R | W,
                READ | WRITE,
                gatt.CharacteristicValue(read=self.read_net, write=self.write_net),
            ),
        }
        device.add_service(gatt.Service(board_uuid(0), list(self.app.values())))
        if self.ble:
            self.add_hid()
        self.changed = device.gatt_service.service_changed_characteristic
        self.cccd_chars = {f"app-{i}": self.app[i] for i in NOTIFY_IDS}
        self.cccd_chars.update({f"hid-{rid}": ch for rid, ch in self.reports.items()})
        self.cccd_chars["service-changed"] = self.changed
        self.cccd_names = {ch.handle: key for key, ch in self.cccd_chars.items()}
        appearance = device.gatt_server.get_characteristic_attributes(
            gatt.GATT_GENERIC_ACCESS_SERVICE, gatt.GATT_APPEARANCE_CHARACTERISTIC
        )
        if appearance:
            appearance[1].value = struct.pack("<H", 0x03C2 if self.ble else 0)
        device.pairing_config_factory = lambda c: PairingConfig(
            sc=True,
            mitm=False,
            bonding=True,
            identity_address_type=hci.AddressType.RANDOM_DEVICE,
            delegate=PairingWindow(self, c),
        )
        device.on(device.EVENT_CONNECTION, self.connected)
        device.gatt_server.on(
            device.gatt_server.EVENT_CHARACTERISTIC_SUBSCRIPTION, self.subscription
        )

    def add_hid(self):
        def mode(_, value):
            if value != b"\x01":
                raise att.ATT_Error(att.ErrorCode.VALUE_NOT_ALLOWED)
            self.protocol = 1

        def control(_, value):
            if value not in (b"\0", b"\x01"):
                raise att.ATT_Error(att.ErrorCode.VALUE_NOT_ALLOWED)
            self.suspended = value == b"\0"

        chars = [
            C(short(0x2A4A), R, READ, b"\x11\x01\0\x03"),
            C(
                short(0x2A4B),
                R,
                READ,
                (ABS_MOUSE if self.absolute else MOUSE) + KEYBOARD + CONSUMER,
            ),
            C(short(0x2A4C), FAST, WRITE, gatt.CharacteristicValue(write=control)),
            C(
                short(0x2A4E),
                R | FAST,
                READ | WRITE,
                gatt.CharacteristicValue(
                    read=lambda _: bytes([self.protocol]), write=mode
                ),
            ),
        ]
        for internal, wire_id, length in (
            (4 if self.absolute else 2, 1, 6 if self.absolute else 5),
            (1, 2, 8),
            (3, 3, 2),
        ):
            report = C(
                short(0x2A4D),
                R | N,
                READ,
                bytes(length),
                [gatt.Descriptor(short(0x2908), READ, bytes([wire_id, 1]))],
            )
            self.reports[internal] = report
            chars.append(report)
        chars.append(
            C(
                short(0x2A4D),
                R | W | FAST,
                READ | WRITE,
                b"\0",
                [gatt.Descriptor(short(0x2908), READ, b"\x02\x02")],
            )
        )
        self.device.add_service(gatt.Service(short(0x1812), chars))
        self.device.add_service(
            gatt.Service(short(0x180F), [C(short(0x2A19), R | N, C.READABLE, b"\0")])
        )
        self.device.add_service(
            gatt.Service(
                short(0x180A),
                [
                    C(short(0x2A29), R, C.READABLE, b"ESP32 iPhone Agent"),
                    C(
                        short(0x2A50),
                        R,
                        C.READABLE,
                        struct.pack("<BHHH", 2, 0x303A, 0x841F, 0x0101),
                    ),
                ],
            )
        )

    def advertising(self):
        fields = [
            (AdvertisingData.FLAGS, b"\x06"),
            (
                AdvertisingData.COMPLETE_LIST_OF_128_BIT_SERVICE_CLASS_UUIDS,
                bytes(board_uuid(0)),
            ),
        ]
        if self.ble:
            fields.extend(
                [
                    (
                        AdvertisingData.COMPLETE_LIST_OF_16_BIT_SERVICE_CLASS_UUIDS,
                        bytes(short(0x1812)) + bytes(short(0x180F)),
                    ),
                    (AdvertisingData.APPEARANCE, struct.pack("<H", 0x03C2)),
                ]
            )
        return bytes(AdvertisingData(fields)), bytes(
            AdvertisingData(
                [(AdvertisingData.COMPLETE_LOCAL_NAME, self.name.encode()[:29])]
            )
        )

    def connected(self, conn):
        if self.connection is not None:
            asyncio.ensure_future(conn.cancel_on_disconnection(conn.disconnect()))
            return
        self.connection = conn
        self.cccd_updates.clear()
        self.bonded = asyncio.Event()
        self.subscriptions.clear()
        self.suspended = False
        self.event(
            event="setup", stage="BLE connected; waiting for encrypted configuration"
        )
        conn.on(conn.EVENT_PAIRING, lambda *_: self.bonded.set())
        conn.on(
            conn.EVENT_CONNECTION_ENCRYPTION_CHANGE, lambda: self.restore_cccd(conn)
        )
        conn.on(conn.EVENT_DISCONNECTION, lambda *_: self.disconnected(conn))
        conn.on(
            conn.EVENT_CONNECTION_ATT_MTU_UPDATE,
            lambda: self.event(event="mtu", mtu=conn.att_mtu - 3),
        )

    def disconnected(self, conn):
        if conn is not self.connection:
            return
        self.connection = None
        if self.change_task:
            self.change_task.cancel()
            self.change_task = None
        self.bonded.set()
        self.subscriptions.clear()
        for ch in self.reports.values():
            ch.value = bytes(len(ch.value))
        if self.active:
            self.active = False
            self.net = {}
            self.session += 1
            self.event(event="down", session=self.session)
        else:
            self.event(
                event="setup", stage="disconnected before encrypted configuration"
            )

    def restore_cccd(self, conn):
        if (
            conn is not self.connection
            or not conn.encryption
            or str(conn.peer_address) != self.owner
        ):
            return
        observed = dict(self.cccd_updates)
        for key, bits in self.saved_cccd.items():
            if key in self.cccd_chars and key not in observed:
                self.device.gatt_server.write_cccd(
                    conn, self.cccd_chars[key], bytes((bits, 0))
                )
        if (
            self.peer_profile
            and self.profile != self.peer_profile
            and self.cccd_updates.get("service-changed") == 2
            and self.change_task is None
        ):
            self.change_task = asyncio.create_task(self.indicate_profile_change(conn))

    async def indicate_profile_change(self, conn):
        try:
            await self.device.indicate_subscriber(
                conn, self.changed, struct.pack("<HH", 1, 0xFFFF)
            )
            if conn is self.connection:
                self.peer_profile = self.profile
                self.save_cccd()
        except (TimeoutError, RuntimeError, BaseBumbleError) as exc:
            self.event(
                event="setup",
                stage=f"Service Changed indication failed: {type(exc).__name__}",
            )

    def save_cccd(self):
        current = {key: bits for key, bits in self.cccd_updates.items() if bits}
        if current != self.saved_cccd or self.peer_profile != self.saved_profile:
            self.saved_cccd = current
            self.saved_profile = self.peer_profile
            self.event(
                event="subscriptions",
                id=self.owner,
                values=current,
                profile=self.peer_profile,
            )

    def subscription(self, bearer, ch, notify, indicate):
        conn = getattr(bearer, "connection", bearer)
        if conn is not self.connection:
            return
        if notify:
            self.subscriptions.add(ch.handle)
        else:
            self.subscriptions.discard(ch.handle)
        key = self.cccd_names.get(ch.handle)
        if key:
            self.cccd_updates[key] = int(notify) | (int(indicate) << 1)
            if self.active:
                self.save_cccd()

    async def read_net(self, conn):
        if (
            not self.net
            or conn is not self.connection
            or not conn.encryption
            or not all(self.app[i].handle in self.subscriptions for i in NOTIFY_IDS)
        ):
            raise att.ATT_Error(att.ErrorCode.INSUFFICIENT_AUTHORIZATION)
        if not self.bonded.is_set() and not await self.device.keystore.get(
            str(conn.peer_address)
        ):
            try:
                await asyncio.wait_for(self.bonded.wait(), 3)
            except TimeoutError as exc:
                raise att.ATT_Error(att.ErrorCode.INSUFFICIENT_AUTHENTICATION) from exc
        peer = str(conn.peer_address)
        if self.connection is not conn or (self.owner and self.owner != peer):
            raise att.ATT_Error(att.ErrorCode.INSUFFICIENT_AUTHORIZATION)
        keys = await self.device.keystore.get(peer)
        if not keys or not (keys.ltk or keys.ltk_peripheral):
            raise att.ATT_Error(att.ErrorCode.INSUFFICIENT_AUTHENTICATION)
        if not self.active:
            self.owner, self.active = peer, True
            self.session += 1
            self.event(event="up", id=peer, session=self.session, mtu=conn.att_mtu - 3)
            if self.peer_profile is None:
                self.peer_profile = self.profile
            self.save_cccd()
        return encoded(self.net)

    def command(self, conn, data):
        if not self.active or conn is not self.connection:
            raise att.ATT_Error(att.ErrorCode.INSUFFICIENT_AUTHORIZATION)
        try:
            line = data.decode()
        except UnicodeError as exc:
            raise att.ATT_Error(att.ErrorCode.INVALID_ATTRIBUTE_LENGTH) from exc
        self.event(event="cmd", session=self.session, line=line)

    def write_net(self, conn, data):
        if not self.active or conn is not self.connection:
            raise att.ATT_Error(att.ErrorCode.INSUFFICIENT_AUTHORIZATION)
        try:
            config = json.loads(data)
        except (ValueError, UnicodeError) as exc:
            raise att.ATT_Error(att.ErrorCode.INVALID_ATTRIBUTE_LENGTH) from exc
        if (
            not isinstance(config, dict)
            or config.get("mode") != "sta"
            or not self.net.get("ssid")
            or config.get("ssid") != self.net["ssid"]
        ):
            raise att.ATT_Error(att.ErrorCode.WRITE_NOT_PERMITTED)

    @property
    def ready(self):
        mouse = self.reports.get(4 if self.absolute else 2)
        return bool(
            self.active
            and self.connection
            and self.connection.encryption
            and not self.suspended
            and mouse
            and mouse.handle in self.subscriptions
        )

    async def input(self, message):
        op = message["op"]
        if op == "state":
            if message["session"] != self.session:
                return
            self.net, self.status = message["net"], message["status"]
            self.event(
                event="hid",
                ready=self.ready,
                detail="HID over GATT ready"
                if self.ready
                else "waiting for encrypted HID subscription",
                listening=self.ble,
            )
            if self.active and self.app[3].handle in self.subscriptions:
                compact = self.status.copy()
                for key in (
                    "name",
                    "udp",
                    "kbps",
                    "idr",
                    "ovf",
                    "fps",
                    "gop",
                    "vage",
                    "h",
                    "w",
                    "ip",
                    "src",
                    "up",
                    "tchunk",
                ):
                    if len(encoded(compact)) <= self.connection.att_mtu - 3:
                        break
                    compact.pop(key, None)
                if len(encoded(compact)) <= self.connection.att_mtu - 3:
                    await self.device.notify_subscriber(
                        self.connection, self.app[3], encoded(compact)
                    )
            return
        if "ticket" not in message:
            return
        data = base64.b64decode(message["data"])
        ch = (
            self.reports.get(message.get("report"))
            if op == "hid"
            else self.app.get(message.get("ch"))
        )
        accepted = bool(
            self.active
            and message["session"] == self.session
            and ch
            and ch.handle in self.subscriptions
            and self.connection.encryption
            and len(data) <= self.connection.att_mtu - 3
        )
        if op == "hid":
            accepted = bool(accepted and self.ready and len(data) == len(ch.value))
        if accepted:
            await self.device.notify_subscriber(self.connection, ch, data)
            if op == "hid":
                ch.value = data
        self.event(event="ack", ticket=message["ticket"], ok=accepted)


async def serve(transport_name):
    reader = asyncio.StreamReader(limit=1 << 17)
    await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    config = json.loads(await reader.readline())
    address = bytearray.fromhex(config["identity"].replace(":", ""))
    address[0] |= 0xC0
    async with await open_transport(transport_name) as transport:
        device = Device.with_hci(
            config["name"],
            hci.Address(address.hex(":")),
            transport.source,
            transport.sink,
        )
        device.keystore = JsonKeyStore(filename=str(STATE / "le-bonds.json"))
        device.irk = bytes.fromhex(config["irk"])
        board = BoardPeripheral(device, config)
        await device.power_on()
        adv, scan = board.advertising()
        await device.start_advertising(
            advertising_data=adv, scan_response_data=scan, auto_restart=True
        )
        emit(event="radio", state=5)
        emit(event="advertising")
        while line := await reader.readline():
            message = json.loads(line)
            if message["op"] == "stop":
                break
            await board.input(message)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        asyncio.run(serve(sys.argv[1]))
    except (
        OSError,
        ValueError,
        USBError,
        BaseBumbleError,
        TransportInitError,
        RuntimeError,
    ) as exc:
        emit(
            event="error",
            message=f"Bluetooth controller {sys.argv[1]} unavailable: {exc}",
        )
        sys.exit(1)
