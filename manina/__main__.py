import argparse
import asyncio
import contextlib
import fcntl
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time

from .service import RADIO, ROOT, SOCKET, STATE, Board, cfg_read, cfg_save


def control(cmd="status"):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(2)
        s.connect(str(SOCKET))
        s.sendall(cmd.encode() + b"\n")
        return json.loads(s.makefile("rb").readline())


def peer_addr(value):
    addr = value.replace("-", ":").upper()
    if not re.fullmatch("(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", addr):
        raise argparse.ArgumentTypeError("invalid Bluetooth address")
    return addr


def radio_selector(value):
    if value in ("auto", "macos") or re.fullmatch(r"usb:[0-9]+", value):
        return value
    raise argparse.ArgumentTypeError("use auto, usb:INDEX, or macos")


def main():
    parser = argparse.ArgumentParser(
        description="macOS board service for the original Manina iOS app"
    )
    action = parser.add_subparsers(dest="cmd", required=True)
    for name in ("start", "run"):
        p = action.add_parser(
            name, help="start in background" if name == "start" else "run in foreground"
        )
        p.add_argument(
            "--radio",
            type=radio_selector,
            help="auto, usb:INDEX (combined GATT/HID), or macos (diagnostics)",
        )
        p.add_argument(
            "--bt-peer",
            dest="peer",
            type=peer_addr,
            help="paired iPhone Classic Bluetooth address",
        )
        p.add_argument(
            "--serial", help="CH9329 UART device, e.g. /dev/cu.usbserial-123"
        )
        p.add_argument("--baud", type=int, choices=[9600, 19200, 38400, 57600, 115200])
        p.add_argument("--interface", help="physical LAN interface, e.g. en0")
        p.add_argument(
            "--airplay-peer",
            type=ipaddress.IPv4Address,
            help="accept AirPlay from this iPhone IPv4 before the app connects",
        )
        p.add_argument("--ssid", help="name of the existing Wi-Fi network (optional)")
    for name, help_ in [
        ("status", "print live state"),
        ("stop", "stop service"),
        ("peers", "list paired Bluetooth devices"),
        ("pair", "choose a Classic Bluetooth target in macOS"),
        ("connect-hid", "request one Classic keyboard/mouse connection"),
        (
            "target-from-usb",
            "select the Bluetooth address of the single trusted USB iPhone",
        ),
        ("forget", "clear the saved app owner and Classic target"),
    ]:
        action.add_parser(name, help=help_)
    args = parser.parse_args()
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.cmd == "run":
        while True:
            board = Board(args)
            asyncio.run(board.run())
            if not board.restart:
                return
    if args.cmd == "peers":
        return subprocess.run([RADIO, "--list"], check=False).returncode
    if args.cmd in ("pair", "target-from-usb", "forget"):
        address = None
        if args.cmd == "pair":
            result = subprocess.run(
                [RADIO, "--pair"], capture_output=True, text=True, check=False
            )
            if result.returncode or not result.stdout.strip():
                raise RuntimeError("No paired target selected.")
            address = peer_addr(result.stdout.strip().splitlines()[-1])
        elif args.cmd == "target-from-usb":
            devices = subprocess.check_output(["idevice_id", "-l"], text=True).split()
            if len(devices) != 1:
                raise RuntimeError("Connect exactly one trusted USB iPhone.")
            r = subprocess.run(
                ["idevicepair", "-u", devices[0], "validate"],
                capture_output=True,
                timeout=6,
                check=False,
            )
            if r.returncode:
                raise RuntimeError("Unlock the iPhone and trust this Mac.")
            addr = subprocess.check_output(
                ["ideviceinfo", "-u", devices[0], "-k", "BluetoothAddress"],
                text=True,
                timeout=6,
            )
            address = peer_addr(addr.strip())
        if address:
            with contextlib.suppress(ConnectionRefusedError, FileNotFoundError):
                result = control("peer " + address)
                if not result["bluetooth_target_configured"]:
                    raise RuntimeError(
                        "Restart the service to load the updated target selection."
                    )
                print("Bluetooth target selected.")
                return
        with (STATE / "service.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise RuntimeError("Stop the service with ./board stop first.") from e
            cfg = cfg_read()
            if address:
                cfg["peer"] = address
            else:
                cfg.pop("peer", None)
                cfg.pop("owner", None)
                cfg.pop("le_owner", None)
                cfg.pop("le_subscriptions", None)
                cfg.pop("le_peer_profile", None)
                (STATE / "le-bonds.json").unlink(missing_ok=True)
            cfg_save(cfg)
        return
    if args.cmd in ("status", "stop", "connect-hid"):
        try:
            state = control(args.cmd)
        except (ConnectionRefusedError, FileNotFoundError):
            if args.cmd == "connect-hid":
                raise RuntimeError("Start the service with ./board start first.")
            print("stopped")
            return
        if args.cmd == "connect-hid":
            if state.get("error"):
                raise RuntimeError(state["error"])
            print("Connection request sent. Check ./board status for the result.")
            return
        if args.cmd == "stop":
            for _ in range(60):
                if not SOCKET.exists():
                    print("stopped")
                    return
                time.sleep(0.1)
            raise RuntimeError("Shutdown is still in progress.")
        print(json.dumps(state, indent=2, ensure_ascii=False))
        return
    with contextlib.suppress(ConnectionRefusedError, FileNotFoundError):
        state = control()
        print(json.dumps(state, indent=2, ensure_ascii=False))
        if any(x is not None for k, x in vars(args).items() if k != "cmd"):
            raise RuntimeError(
                "Service is already running. Stop it to apply new options."
            )
        return
    with (STATE / "service.log").open("a") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "manina", "run", *sys.argv[2:]],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    for _ in range(80):
        if proc.poll() is not None:
            raise RuntimeError(f"Start failed. See {STATE}/service.log")
        try:
            state = control()
            if state["airplay_port"] and (
                state["advertising"]
                or state["ble"] not in ("unknown", "starting", "powered on")
            ):
                break
        except (FileNotFoundError, ConnectionRefusedError):
            pass
        time.sleep(0.1)
    print(json.dumps(control(), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, asyncio.IncompleteReadError) as exc:
        sys.exit(str(exc))
