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
from pathlib import Path

from .agent import ask, run
from .service import (
    ROOT,
    SOCKET,
    STATE,
    Board,
    cfg_read,
    cfg_save,
    clear_le_pairing,
)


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
            help="auto, macos (built-in Bluetooth), or usb:INDEX (dedicated controller)",
        )
        p.add_argument(
            "--serial", help="CH9329 UART device, e.g. /dev/cu.usbserial-123"
        )
        p.add_argument("--baud", type=int, choices=[9600, 19200, 38400, 57600, 115200])
        p.add_argument(
            "--standalone",
            action="store_true",
            help="no app: accept AirPlay from the phone that was connected last",
        )
        p.add_argument(
            "--open-link",
            action="store_true",
            help="macos radio: serve the app without BLE link encryption",
        )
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
        ("forget", "clear the saved phone, so another one can pair"),
        ("monitor", "watch the live state in the terminal"),
    ]:
        action.add_parser(name, help=help_)
    send = action.add_parser(
        "input", help="send one board input command, e.g. move 120 300"
    )
    send.add_argument("line", nargs="+")
    shot = action.add_parser("frame", help="save the mirrored screen as a JPEG file")
    shot.add_argument("path", type=Path)
    agent = action.add_parser(
        "agent", help="let the Mac carry out a task on the mirrored iPhone"
    )
    agent.add_argument("goal")
    agent.add_argument("--steps", type=int, default=30, help="most actions to take")
    args = parser.parse_args()
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.cmd == "input":
        print(ask("input " + " ".join(args.line)))
        return
    if args.cmd == "monitor":
        from .monitor import run as watch

        watch()
        return
    if args.cmd == "frame":
        ask(f"frame {args.path.resolve()}")
        return
    if args.cmd == "agent":
        run(args.goal, args.steps)
        return
    if args.cmd == "run":
        while True:
            board = Board(args)
            asyncio.run(board.run())
            if not board.restart:
                return
    if args.cmd == "forget":
        with (STATE / "service.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise RuntimeError("Stop the service with ./board stop first.") from e
            cfg = cfg_read()
            cfg.pop("peer", None)
            cfg.pop("owner", None)
            clear_le_pairing(cfg)
            cfg_save(cfg)
        return
    if args.cmd in ("status", "stop"):
        try:
            state = control(args.cmd)
        except (ConnectionRefusedError, FileNotFoundError):
            print("stopped")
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
