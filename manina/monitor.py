"""./board monitor: the service's live state in the terminal."""

import json
import select
import shutil
import socket
import sys
import termios
import tty
import unicodedata

from .service import SOCKET, STATE

DIM, BOLD, RESET = "\x1b[2m", "\x1b[1m", "\x1b[0m"
GREEN, YELLOW, RED, CYAN = "\x1b[32m", "\x1b[33m", "\x1b[31m", "\x1b[36m"
BARS = "▁▂▃▄▅▆▇█"


def status():
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect(str(SOCKET))
            s.sendall(b"status\n")
            return json.loads(s.makefile("rb").readline())
    except (OSError, ValueError):
        return None


def width(text):
    """Terminal columns a string takes: Chinese characters are two wide."""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def clip(text, room):
    out = ""
    for char in text:
        if width(out + char) > room:
            return out[:-1] + "…"
        out += char
    return out


def lamp(state):
    """A coloured dot: True good, None waiting, False off."""
    return {True: GREEN + "●", None: YELLOW + "●", False: RED + "○"}[state] + RESET


def row(state, label, detail, room):
    label = label + " " * (12 - width(label))
    return f" {lamp(state)} {BOLD}{label}{RESET}{DIM}{clip(detail, room - 16)}{RESET}"


def clock(seconds):
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02}:{rest % 60:02}"


def spark(values, room):
    values = values[-room:]
    top = max(values, default=0) or 1
    return "".join(BARS[min(7, int(8 * v / top))] for v in values)


def agent_lines(count):
    try:
        return (STATE / "agent.log").read_text().splitlines()[-count:]
    except OSError:
        return []


def colour(line):
    if line.startswith(("goal ", "plan ")):
        return CYAN + line + RESET
    if line == "done":
        return GREEN + BOLD + line + RESET
    if line.startswith("stopped") or "did NOT change" in line:
        return YELLOW + line + RESET
    return line


def picture(state, rates, room, rows):
    rule = DIM + "─" * room + RESET
    if state is None:
        return [
            f" {BOLD}Manina Mac{RESET}",
            rule,
            row(False, "服务", "未运行：./board start", room),
        ]
    radio = "内置蓝牙" if state["radio_backend"] == "macos" else state["radio_backend"]
    title = f" {BOLD}{state['name']}{RESET}"
    side = f"{radio} · 已运行 {clock(state.get('uptime', 0))} "
    gap = room - width(state["name"]) - 1 - width(side)
    streaming = state["airplay"] == "streaming"
    hid = state["bluetooth_hid"] if state["input"] == "ble" else state["usb_hid"]
    lines = [
        title + " " * max(1, gap) + DIM + side + RESET,
        rule,
        row(
            state["ble"] == "powered on" and (state["advertising"] or None),
            "蓝牙",
            state["ble"] + (" · 广播中" if state["advertising"] else ""),
            room,
        ),
        row(
            hid or None,
            "键鼠",
            ("蓝牙 · " + state["bluetooth_detail"])
            if state["input"] == "ble"
            else "有线 CH9329",
            room,
        ),
        row(
            state["app_connected"] or None,
            "原版 App",
            "已连接" if state["app_connected"] else "未连接（不用 App 也可运行）",
            room,
        ),
        row(
            streaming or None,
            "AirPlay",
            f"{state.get('airplay_peer') or ''} · {state.get('airplay_fps', 0)} fps · "
            f"{state.get('airplay_kbps', 0)} kbps · {state['airplay_video_frames']} 帧"
            if streaming
            else "等待手机选择「屏幕镜像 → Manina Mac」",
            room,
        ),
        row(
            state["authenticated_video"] or None,
            "视频回传",
            "已鉴权 TCP " + state["video_tcp"]
            if state["authenticated_video"]
            else "App 未取流",
            room,
        ),
        rule,
        f" {DIM}码率{RESET} {CYAN}{spark(rates, room - 8)}{RESET}",
        (
            f" {DIM}输入{RESET} {state.get('inputs', 0)} 次"
            f"  {DIM}最近{RESET} {clip(state.get('last_input') or '—', room - 22)}"
        ),
        rule,
        f" {BOLD}Agent{RESET}",
    ]
    log = agent_lines(max(3, rows - len(lines) - 2))
    lines += [" " + colour(clip(line, room - 2)) for line in log] or [
        f' {DIM}尚无任务：./board agent "目标"{RESET}'
    ]
    return lines


def run():
    out = sys.stdout
    if not out.isatty():
        raise RuntimeError("./board monitor needs a terminal.")
    saved = termios.tcgetattr(sys.stdin)
    rates = []
    out.write("\x1b[?1049h\x1b[?25l")  # the alternate screen, no cursor
    try:
        tty.setcbreak(sys.stdin)
        while True:
            state = status()
            rates.append(state.get("airplay_kbps", 0) if state else 0)
            del rates[:-200]
            size = shutil.get_terminal_size()
            room = min(size.columns, 72)
            lines = picture(state, rates, room, size.lines)[: size.lines - 1]
            lines.append(f" {DIM}q 退出{RESET}")
            out.write("\x1b[H" + "".join(line + "\x1b[K\n" for line in lines)[:-1])
            out.write("\x1b[J")
            out.flush()
            if select.select([sys.stdin], [], [], 0.5)[0] and sys.stdin.read(1) in (
                "q",
                "Q",
                "\x1b",
            ):
                return
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)
        out.write("\x1b[?25h\x1b[?1049l")
        out.flush()
