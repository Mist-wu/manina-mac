"""Single-owner macOS board service. Local pipes carry media and GATT messages."""

import asyncio
import base64
import contextlib
import fcntl
import ipaddress
import json
import re
import secrets
import signal
import struct
import subprocess
import sys
import time
from collections import OrderedDict, deque
from pathlib import Path

from .hid import CH9329, InputError, Pointer, numbers
from .video import BENCH, Media, Unit

ROOT = Path(__file__).resolve().parents[1]
STATE = Path.home() / "Library/Application Support/ManinaMac"
SOCKET = STATE / "control.sock"
RADIO = ROOT / ".build/Manina Mac.app/Contents/MacOS/Radio"
RECEIVER = ROOT / ".build/receiver"


def cfg_read():
    path = STATE / "config.json"
    if path.exists():
        return json.loads(path.read_text())
    addr = bytes([2]) + secrets.token_bytes(5)
    return {
        "identity": addr.hex(":"),
        "mode": "ble",
        "pointer": "rel",
        "w": 480,
        "h": 1040,
        "fps": 5,
    }


def cfg_save(cfg):
    path = STATE / "config.tmp"
    path.write_text(json.dumps(cfg, ensure_ascii=False))
    path.replace(STATE / "config.json")


def clear_le_pairing(cfg):
    # Called under the service lock while the radio process is stopped.
    (STATE / "le-bonds.json").unlink(missing_ok=True)
    for key in ("le_owner", "le_peer_profile", "le_subscriptions", "le_forget_pending"):
        cfg.pop(key, None)


def physical_network(interface=None):
    if interface:
        interfaces = [interface]
    else:
        listing = subprocess.check_output(
            ["/usr/sbin/networksetup", "-listnetworkserviceorder"], text=True
        )
        interfaces = re.findall(r"Device: (en\d+)\)", listing)
    for dev in interfaces:
        r = subprocess.run(
            ["/usr/sbin/ipconfig", "getifaddr", dev],
            capture_output=True,
            text=True,
            check=False,
        )
        if r.returncode == 0 and r.stdout.strip():
            return str(ipaddress.IPv4Address(r.stdout.strip()))
    raise RuntimeError(
        "Mac has no LAN IPv4 address; connect Wi-Fi/Ethernet or pass --interface"
    )


def detect_usb_radio():
    import usb1
    from bumble.transport.usb import USB_BT_HCI_CLASS_TUPLE

    with usb1.USBContext() as context:
        for device in context.getDeviceIterator(skip_on_error=True):
            signature = (
                device.getDeviceClass(),
                device.getDeviceSubClass(),
                device.getDeviceProtocol(),
            )
            if signature == USB_BT_HCI_CLASS_TUPLE:
                return "usb:0"
            if signature[0] in (0, 0xEF):
                for setting in device.iterSettings():
                    if (
                        setting.getClass(),
                        setting.getSubClass(),
                        setting.getProtocol(),
                    ) == USB_BT_HCI_CLASS_TUPLE:
                        return "usb:0"
    return "macos"


async def write_pipe(child, data):
    if child is None or child.returncode is not None:
        raise RuntimeError("helper stopped")
    child.stdin.write(data)
    await child.stdin.drain()


async def save_frame(media, path):
    """Write the current mirrored screen to a JPEG file, by decoding what the video cache holds."""
    backlog = media.backlog()
    if backlog is None:
        raise InputError(
            "no video to decode (start or restart screen mirroring to Manina Mac)"
        )
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            *"-loglevel error -y -f h264 -i pipe:0 -update 1 -q:v 3 -f image2".split(),  # noqa: SIM905
            str(path),
            stdin=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise InputError("ffmpeg is not installed (brew install ffmpeg)") from exc
    _, err = await proc.communicate(backlog)
    if proc.returncode:
        raise InputError("ffmpeg: " + err.decode(errors="replace").strip()[-200:])


class Board:
    def __init__(self, args):
        self.cfg = cfg_read()
        self.args = args
        self.radio_backend = getattr(args, "radio", None) or "auto"
        if self.radio_backend == "auto":
            self.radio_backend = detect_usb_radio()
        self.single_link = self.radio_backend.startswith("usb:")
        self.owner_key = "le_owner" if self.single_link else "owner"
        if self.single_link and "le_irk" not in self.cfg:
            self.cfg["le_irk"] = secrets.token_hex(16)
        for field in ("serial", "interface", "ssid", "baud"):
            val = getattr(args, field, None)
            if val is not None:
                self.cfg[field] = val
        self.ip = physical_network(self.cfg.get("interface"))
        self.ssid = self.cfg.get("ssid", "")
        self.name = "Manina Mac " + self.cfg["identity"].replace(":", "")[-4:].upper()
        self.usb = CH9329(self.cfg.get("serial"), self.cfg.get("baud", 9600))
        self.bt_ready = self.linked = False
        self.bt_detail = "starting"
        self.app_setup = "waiting for app"
        self.bt_listening = False
        self.began = time.monotonic()
        self.inputs = 0  # keyboard and pointer commands carried out, for the monitor
        self.last_input = ""
        self.activity = deque(
            maxlen=12
        )  # [unix time, "App" or "Mac", command, repeats]
        airplay_peer = getattr(args, "airplay_peer", None)
        if airplay_peer:
            self.cfg["phone_ip"] = str(airplay_peer)
            cfg_save(self.cfg)
        elif getattr(args, "standalone", False):
            # No app: mirror from the phone that was here last.
            airplay_peer = self.cfg.get("phone_ip")
        self.media = Media(
            self.ble_video,
            self.set_owner,
            lambda: self.linked,
            self.now_ms,
            str(airplay_peer) if airplay_peer else None,
        )
        self.pointer = Pointer(self.report, lambda: self.cfg["mode"], self.absolute)
        self.radio = self.air = None
        self.advertising = False
        self.radio_failed = False
        self.radio_state = "starting"
        if self.radio_backend == "unavailable":
            self.radio_state = "USB Bluetooth controller missing"
            self.bt_detail = (
                "Connect a dedicated USB Bluetooth HCI controller and restart."
            )
            self.app_setup = "waiting for USB Bluetooth controller"
        self.air_port = None
        self.air_connections = self.air_mirror_starts = 0
        self.session = self.ticket = 0
        self.pending = {}
        self.sent = OrderedDict()
        self.requests = asyncio.Queue(maxsize=64)
        self.notify_lock = asyncio.Lock()
        self.input_lock = asyncio.Lock()
        self.running_command = None
        self.stop = asyncio.Event()
        self.restart = False

    def now_ms(self):
        return int((time.monotonic() - self.began) * 1000)

    def absolute(self):
        return (self.single_link or self.cfg["mode"] == "usb") and self.cfg[
            "pointer"
        ] == "abs"

    def status(self):
        m = self.media
        fresh = time.monotonic() - m.window_start < 3
        data = {
            "hidm": self.cfg["mode"],
            "usb": "ok" if self.usb.ready else "off",
            "net": "sta",
            "ip": self.ip,
            "ap": m.ap,
            "own": int(m.owner is not None),
            "w": self.cfg["w"],
            "h": self.cfg["h"],
            "up": self.now_ms(),
            "tchunk": 1,
            "ptr": "abs" if self.absolute() else "rel",
            "abs": int(self.absolute()),
            "gop": m.gop_bytes,
            "kbps": m.kbps if fresh else 0,
            "fps": m.fps if fresh else 0,
            "idr": m.idr_ms,
            "ovf": m.overflows,
            "src": m.model,
            "vage": int((time.monotonic() - m.last_frame) * 1000)
            if m.last_frame
            else 0,
            "owner": "app" if self.linked else "none",
            "udp": {"n": int(m.link is not None)},
            "name": self.name,
            "fz": int(m.frozen),
        }
        if self.cfg["mode"] == "ble":
            data["hid"] = "ok" if self.bt_ready else "off"
        return data

    def net(self):
        return {
            "mode": "sta",
            "ip": self.ip,
            "ssid": self.ssid,
            "pass": "",
            "vtok": self.media.token,
        }

    def local_status(self):
        return {
            "name": self.name,
            "ble": self.radio_state,
            "radio_backend": self.radio_backend,
            "advertising": self.advertising,
            "app_connected": self.linked,
            "app_setup": self.app_setup,
            "bluetooth_hid": self.bt_ready,
            "bluetooth_detail": self.bt_detail,
            "bluetooth_listening": self.bt_listening,
            "usb_hid": self.usb.ready,
            "input": self.cfg["mode"],
            "airplay_name": "Manina Mac",
            "airplay_port": self.air_port,
            "airplay_control_connections": self.air_connections,
            "airplay_mirror_starts": self.air_mirror_starts,
            "airplay": self.media.ap,
            "airplay_video_frames": self.media.received_frames,
            "airplay_fps": self.media.fps if self.media.ap == "streaming" else 0,
            "airplay_kbps": self.media.kbps if self.media.ap == "streaming" else 0,
            "inputs": self.inputs,
            "last_input": self.last_input,
            "activity": list(self.activity),
            "now": time.time(),
            "uptime": int(time.monotonic() - self.began),
            "airplay_peer": self.media.owner,
            "video_tcp": f"{self.ip}:7201",
            "authenticated_video": self.media.link is not None,
        }

    async def radio_send(self, **fields):
        if (self.radio_backend == "unavailable" or self.radio_failed) and fields[
            "op"
        ] in ("state", "init"):
            return
        try:
            await write_pipe(self.radio, json.dumps(fields).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError, RuntimeError):
            if fields["op"] != "state":
                raise

    async def request(self, data, **fields):
        if not self.linked and fields.get("op") != "hid":
            raise InputError("app is disconnected")
        self.ticket += 1
        t = self.ticket
        future = asyncio.get_running_loop().create_future()
        self.pending[t] = future
        try:
            await self.radio_send(
                **fields,
                ticket=t,
                session=self.session,
                data=base64.b64encode(data).decode(),
            )
            if not await asyncio.wait_for(future, 4):
                raise InputError("Bluetooth report was not accepted")
        except TimeoutError as exc:
            raise InputError("Bluetooth acknowledgement timed out") from exc
        finally:
            self.pending.pop(t, None)

    async def notify(self, ch, data):
        async with self.notify_lock:
            await self.request(data, op="notify", ch=ch)

    async def ble_video(self, data):
        await self.notify(4, data)

    async def report(self, rid, data):
        if self.cfg["mode"] == "usb":
            await self.usb.report(rid, data)
        elif self.bt_ready:
            await self.request(data, op="hid", report=rid)
        else:
            raise InputError("Bluetooth HID not paired")

    def air_cmd(self, line):
        if self.air and self.air.returncode is None:
            self.air.stdin.write(line.encode() + b"\n")

    def set_owner(self, ip):
        ip = str(ipaddress.IPv4Address(ip))
        if ip != "127.0.0.1" and self.cfg.get("phone_ip") != ip:
            self.cfg["phone_ip"] = ip
            cfg_save(self.cfg)
        self.air_cmd("owner " + ip)

    async def state(self):
        await self.radio_send(
            op="state",
            session=self.session,
            net=self.net(),
            status=self.status(),
            ble=self.cfg["mode"] == "ble",
        )

    async def tick(self):
        next_network_check = time.monotonic() + 5
        while True:
            if time.monotonic() >= next_network_check:
                next_network_check = time.monotonic() + 5
                with contextlib.suppress(RuntimeError):
                    current = await asyncio.to_thread(
                        physical_network, self.cfg.get("interface")
                    )
                    if current != self.ip:
                        self.restart = True
                        self.stop.set()
                        return
            await self.usb.probe()
            await self.state()
            await asyncio.sleep(1)

    async def radio_events(self):
        if self.radio is None:
            await self.stop.wait()
            return
        while line := await self.radio.stdout.readline():
            m = json.loads(line)
            event = m.get("event")
            if event == "setup":
                self.app_setup = m["stage"]
            elif event == "up":
                self.session = m["session"]
                self.cfg[self.owner_key] = m["id"]
                cfg_save(self.cfg)
                self.linked = True
                self.app_setup = "encrypted configuration read"
                self.media.mtu = m["mtu"]
                self.sent.clear()
            elif (
                event == "subscriptions"
                and self.single_link
                and self.cfg.get("le_owner") == m["id"]
            ):
                self.cfg["le_subscriptions"] = m["values"]
                self.cfg["le_peer_profile"] = m["profile"]
                cfg_save(self.cfg)
            elif event == "mtu":
                self.media.mtu = m["mtu"]
            elif event == "down":
                self.session = m["session"]
                await self.disconnect_app()
                await self.state()
            elif event == "hid":
                self.bt_ready = m["ready"]
                self.bt_detail = m["detail"]
                self.bt_listening = m["listening"]
            elif event == "radio":
                self.radio_state = {
                    0: "unknown",
                    1: "resetting",
                    2: "unsupported",
                    3: "permission denied",
                    4: "powered off",
                    5: "powered on",
                }.get(m["state"], "unknown")
                self.advertising = False
            elif event == "advertising":
                self.advertising = True
            elif event == "error":
                self.radio_state = m["message"]
                self.advertising = False
            elif event == "ack":
                f = self.pending.get(m["ticket"])
                if f and not f.done():
                    f.set_result(m["ok"])
            elif event == "cmd" and self.linked and m["session"] == self.session:
                try:
                    self.requests.put_nowait((self.session, m["line"]))
                except asyncio.QueueFull:
                    # The app serializes normal commands. Ignore overflow without blocking acknowledgements.
                    pass
        self.radio_failed = True
        self.bt_ready = self.bt_listening = self.advertising = False
        if self.radio_state in ("starting", "powered on", "unknown"):
            self.radio_state = "Bluetooth helper exited"
        if self.linked:
            await self.disconnect_app()
        self.bt_detail = self.app_setup = self.radio_state
        await self.stop.wait()

    async def pairing_watch(self):
        """Built-in radio: follow bluetoothd's pairing decisions.

        bluetoothd denies a pairing request from a phone identity no session is attached to, and it names
        that identity only in its log. The helper attaches to it, so the phone's next request is shown.
        macOS then asks its user to confirm; within the pairing window the service confirms for them.
        """
        if self.radio_backend != "macos":
            await self.stop.wait()
            return
        log = await asyncio.create_subprocess_exec(
            "/usr/bin/log",
            "stream",
            "--style",
            "compact",
            "--predicate",
            'process == "bluetoothd" AND (eventMessage CONTAINS "Denying pairing request from device"'
            ' OR eventMessage CONTAINS "Displaying pairing request alert")',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            while line := await log.stdout.readline():
                text = line.decode(errors="replace")
                if "Denying pairing request" in text:
                    if m := re.search(r'device "([0-9A-Fa-f-]{36})"', text):
                        await self.radio_send(op="identity", id=m[1])
                elif "local.manina.mac-board" in text and (
                    self.cfg.get(self.owner_key) or time.monotonic() - self.began < 180
                ):
                    asyncio.create_task(self.confirm_pairing())
        finally:
            if log.returncode is None:
                log.kill()

    async def confirm_pairing(self):
        # The phone shows the same request and its user confirms it there.
        script = (
            'tell application "System Events" to tell process "BluetoothUIServer" to '
            "click (first button of window 1 whose name is in "
            '{"连接", "Connect", "配对", "Pair"})'
        )
        for _ in range(10):
            await asyncio.sleep(1)
            p = await asyncio.create_subprocess_exec(
                "/usr/bin/osascript",
                "-e",
                script,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if await p.wait() == 0:
                self.app_setup = "confirmed the pairing request on this Mac"
                return

    async def disconnect_app(self):
        self.linked = False
        self.app_setup = "disconnected"
        self.bt_ready = False
        if self.running_command:
            self.running_command.cancel()
        self.pointer.cancel_timer()
        self.media.disconnect()
        if self.cfg["mode"] == "usb" and self.usb.ready:
            with contextlib.suppress(InputError):
                await self.pointer.reset()
        self.pointer.held = 0

    async def air_events(self):
        while True:
            header = await self.air.stdout.readexactly(9)
            typ, n, ts = struct.unpack("<cII", header)
            if n > 16 << 20:
                raise RuntimeError("oversized AirPlay frame")
            data = await self.air.stdout.readexactly(n)
            if typ == b"R":
                self.air_port = ts
            elif typ == b"C":
                self.air_connections += 1
            elif typ == b"B":
                self.air_mirror_starts += 1
                self.media.begin_mirror()
            elif typ == b"E":
                self.media.end_mirror()
            elif typ == b"M":
                self.media.model = data.decode("ascii", errors="ignore")
            elif typ == b"V" and (self.linked or self.media.pinned_owner):
                self.media.accept_video(data)
            elif typ == b"A" and self.linked:
                self.media.audio_frame(data, ts)

    async def handle(self, cmd, arg, source="App"):
        if cmd == "ping":
            return "ok"
        if cmd == "unpair":
            if arg or not self.single_link:
                raise InputError("unpair requires the dedicated Bluetooth controller")
            self.cfg["le_forget_pending"] = True
            cfg_save(self.cfg)
            self.restart = True
            return "ok"
        if cmd == "pace":
            return "ok 3"
        if cmd == "result":
            if arg not in self.sent:
                raise InputError("unknown id " + arg)
            return "ok " + self.sent[arg]
        if cmd == "snap":
            await self.media.snap()
        elif cmd == "stream" and arg in ("on", "off"):
            self.media.streaming = arg == "on"
            if not self.media.link:
                self.media.restart_ble()
        elif cmd == "bench":
            (kb,) = numbers(arg, 1, 1)
            if not 1 <= kb <= 4096:
                raise InputError("usage: bench KB (1-4096)")
            start = self.now_ms()
            for _ in range(kb):
                units = [Unit(BENCH, self.now_ms(), bytes(1024))]
                if self.media.link:
                    if not self.media.send_tcp(units):
                        raise InputError("video send failed")
                    await self.media.link.writer.drain()
                else:
                    await self.media.send_ble(units)
            return f"ok {self.now_ms() - start}"
        elif cmd in ("res", "fps"):
            if cmd == "res":
                w, h = numbers(arg, 2, 2)
                if not (160 <= w <= 1920 and 160 <= h <= 2560):
                    raise InputError("usage: res W H")
                self.cfg.update(w=w, h=h)
            else:
                (fps,) = numbers(arg, 1, 1)
                if not 1 <= fps <= 60:
                    raise InputError("usage: fps 1..60")
                self.cfg["fps"] = fps
            self.air_cmd("display {w} {h} {fps}".format_map(self.cfg))
            cfg_save(self.cfg)
        elif cmd in ("hidmode", "ptrmode"):
            field = "mode" if cmd == "hidmode" else "pointer"
            if not arg:
                return "ok " + (
                    self.cfg[field] if cmd == "hidmode" or self.absolute() else "rel"
                )
            if arg not in (("usb", "ble") if cmd == "hidmode" else ("rel", "abs")):
                raise InputError("invalid mode")
            if (
                cmd == "ptrmode"
                and arg == "abs"
                and self.cfg["mode"] == "ble"
                and not self.single_link
            ):
                raise InputError("absolute pointer requires USB HID or HID over GATT")
            if self.cfg[field] != arg:
                if self.bt_ready or (self.cfg["mode"] == "usb" and self.usb.ready):
                    await self.pointer.reset()
                self.pointer.cancel_timer()
                self.pointer.held = 0
                self.cfg[field] = arg
                cfg_save(self.cfg)
                self.restart = True
                return "ok " + arg + ", restarting"
            return "ok " + arg
        elif cmd == "log":
            pass  # Phone debug lines may contain private app content; discard.
        elif cmd == "vdbg":
            return "ok " + self.media.ap
        elif cmd == "own" and not arg:
            return "ok " + (
                self.media.owner + " locked" if self.media.owner else "none"
            )
        elif cmd in ("hear", "heard") and arg:
            pass  # Local transcription stays in the app; there is no CLI relay.
        else:
            reply = await self.pointer.run(cmd, arg)
            self.inputs += 1
            # Typed text may be private: the monitor shows only that something was typed.
            self.last_input = cmd if cmd == "type" else f"{cmd} {arg}".strip()
            self.note(source, self.last_input)
            return reply
        if cmd == "snap":
            self.note(source, "snap")
        return "ok"

    def note(self, source, text):
        """One line of the monitor's activity list; a run of the same command is one line."""
        last = self.activity[-1] if self.activity else None
        if last and last[1] == source and last[2].split()[0] == text.split()[0]:
            last[0], last[2], last[3] = time.time(), text, last[3] + 1
        else:
            self.activity.append([time.time(), source, text, 1])

    async def command(self, session, line):
        ident, sep, body = line.partition(" ")
        if not sep or not re.fullmatch(r"\d{1,12}", ident):
            return
        cmd, _, arg = body.partition(" ")
        try:
            async with self.input_lock:
                if session != self.session or not self.linked or self.restart:
                    return
                reply = await self.handle(cmd, arg)
        except InputError as exc:
            reply = "err " + str(exc)
        if session != self.session or not self.linked:
            return
        if cmd != "result":
            self.sent[ident] = reply
            while len(self.sent) > 8:
                self.sent.popitem(last=False)
        raw = (ident + " " + reply).encode()
        try:
            with contextlib.suppress(InputError):
                await self.notify(2, raw[: self.media.mtu])
        finally:
            # The app may disconnect immediately after receiving the acknowledgement.
            if self.restart:
                asyncio.get_running_loop().call_later(0.35, self.stop.set)

    async def commands(self):
        while True:
            session, line = await self.requests.get()
            if session == self.session and self.linked:
                self.running_command = asyncio.create_task(self.command(session, line))
                try:
                    await self.running_command
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                finally:
                    self.running_command = None

    async def local(self, reader, writer):
        try:
            error = None
            cmd = (await asyncio.wait_for(reader.readline(), 2)).strip()
            if cmd == b"stop":
                self.restart = False
                self.stop.set()
            elif cmd.startswith(b"frame "):
                # The current mirrored screen as a JPEG file, for a controller on this Mac.
                try:
                    await save_frame(self.media, Path(cmd[6:].decode()))
                    writer.write(json.dumps({"reply": "ok"}).encode() + b"\n")
                except (InputError, OSError) as exc:
                    writer.write(json.dumps({"error": str(exc)}).encode() + b"\n")
                await writer.drain()
                return
            elif cmd.startswith(b"input "):
                # The same commands the app sends, from this Mac: ./board input move 120 300
                name, _, arg = cmd[6:].decode().strip().partition(" ")
                try:
                    async with self.input_lock:
                        reply = await self.handle(name, arg.strip(), "Mac")
                    writer.write(json.dumps({"reply": reply or "ok"}).encode() + b"\n")
                except InputError as exc:
                    writer.write(json.dumps({"error": str(exc)}).encode() + b"\n")
                await writer.drain()
                return
            reply = {"error": error} if error else self.local_status()
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        except (TimeoutError, OSError, ValueError):
            pass
        finally:
            writer.close()

    async def run(self):
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.stop.set)
        # Hold the process lock until teardown to keep socket/config ownership unique.
        with (STATE / "service.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise RuntimeError("service already running") from e
            if self.cfg.get("le_forget_pending"):
                clear_le_pairing(self.cfg)
                cfg_save(self.cfg)
            async with await asyncio.start_server(
                self.media.serve, self.ip, 7201, limit=512
            ):
                cfg_save(self.cfg)
                SOCKET.unlink(missing_ok=True)
                async with await asyncio.start_unix_server(
                    self.local, SOCKET, limit=128
                ):
                    try:
                        await self.run_helpers()
                    finally:
                        if self.cfg.get("le_forget_pending"):
                            clear_le_pairing(self.cfg)
                            cfg_save(self.cfg)

    async def run_helpers(self):
        from asyncio.subprocess import PIPE

        tasks = []
        try:
            self.air = await asyncio.create_subprocess_exec(
                str(RECEIVER),
                "Manina Mac",
                self.cfg["identity"],
                str(STATE / "airplay.pem"),
                str(self.cfg["w"]),
                str(self.cfg["h"]),
                str(self.cfg["fps"]),
                self.ip,
                stdin=PIPE,
                stdout=PIPE,
            )
            if self.media.pinned_owner:
                self.set_owner(self.media.pinned_owner)
            if self.radio_backend != "unavailable":
                helper = (
                    [sys.executable, "-m", "manina.le", self.radio_backend]
                    if self.single_link
                    else [str(RADIO)]
                )
                self.radio = await asyncio.create_subprocess_exec(
                    *helper, stdin=PIPE, stdout=PIPE
                )
            await self.radio_send(
                op="init",
                name=self.name,
                net=self.net(),
                status=self.status(),
                open=bool(getattr(self.args, "open_link", False)),
                owner=self.cfg.get(self.owner_key),
                **(
                    {
                        "irk": self.cfg["le_irk"],
                        "identity": self.cfg["identity"],
                        "subscriptions": self.cfg.get("le_subscriptions"),
                        "peer_profile": self.cfg.get("le_peer_profile"),
                    }
                    if self.single_link
                    else {}
                ),
                ble=self.cfg["mode"] == "ble",
            )
            tasks = [
                asyncio.create_task(fn())
                for fn in (
                    self.radio_events,
                    self.air_events,
                    self.commands,
                    self.media.ble_worker,
                    self.tick,
                    self.pairing_watch,
                    self.stop.wait,
                )
            ]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.pointer.cancel_timer()
            self.linked = False
            self.media.disconnect()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.usb.ready and self.cfg["mode"] == "usb":
                with contextlib.suppress(InputError):
                    await self.pointer.reset()
            for p in (self.radio, self.air):
                if p and p.returncode is None:
                    p.stdin.close()
                    try:
                        await asyncio.wait_for(p.wait(), 2)
                    except TimeoutError:
                        p.kill()
                        await p.wait()
            SOCKET.unlink(missing_ok=True)
