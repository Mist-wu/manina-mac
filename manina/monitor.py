"""./board monitor: the service's live state in the terminal."""

import json
import select
import shutil
import socket
import sys
import termios
import time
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


def ago(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} 秒前"
    if seconds < 3600:
        return f"{seconds // 60} 分钟前"
    return f"{seconds // 3600} 小时前"


def agent_state():
    """The Mac agent's last run: (lines, "running" | "done" | "stopped" | "broken", seconds since its last line)."""
    path = STATE / "agent.log"
    try:
        lines = path.read_text().splitlines()
        idle = time.time() - path.stat().st_mtime
    except OSError:
        return [], "", 0
    if not lines:
        return [], "", 0
    if lines[-1] == "done":
        return lines, "done", idle
    if lines[-1].startswith("stopped"):
        return lines, "stopped", idle
    # A step takes a few seconds; a log that stays open this long lost its agent.
    return lines, "running" if idle < 120 else "broken", idle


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
        rule,
    ]
    # What is being done to the phone right now, whoever does it: the original app or the Mac's own agent.
    now = state.get("now", time.time())
    activity = state.get("activity") or []
    quiet = now - activity[-1][0] if activity else None
    who = {"App": "原版 App", "Mac": "Mac agent"}
    if quiet is not None and quiet < 12:  # a driver thinks for seconds between steps
        head = f"{GREEN}● {who[activity[-1][1]]} 正在操作{RESET}"
    elif quiet is not None:
        head = f"{DIM}○ 空闲 · 上次操作 {ago(quiet)}{RESET}"
    else:
        head = f"{DIM}○ 空闲 · 还没有操作{RESET}"
    lines.append(
        f" {BOLD}操作{RESET}  {head}  {DIM}共 {state.get('inputs', 0)} 次{RESET}"
    )
    for stamp, source, text, repeats in activity[-6:]:
        fresh = now - stamp < 4
        text = clip(text + (f" ×{repeats}" if repeats > 1 else ""), room - 30)
        lines.append(
            f"   {'' if fresh else DIM}{who[source]}{' ' * (10 - width(who[source]))}{text}{RESET}"
            f" {DIM}{ago(now - stamp)}{RESET}"
        )
    lines.append(rule)
    log, phase, idle = agent_state()
    label = {
        "running": f"{GREEN}● 运行中{RESET}",
        "done": f"{DIM}○ 上次任务已完成 · {ago(idle)}{RESET}",
        "stopped": f"{YELLOW}○ 上次任务到步数上限 · {ago(idle)}{RESET}",
        "broken": f"{YELLOW}○ 上次任务中断 · {ago(idle)}{RESET}",
        "": f'{DIM}○ 尚无任务：./board agent "目标"{RESET}',
    }[phase]
    lines.append(f" {BOLD}Mac agent{RESET}  {label}")
    for line in log[-max(3, rows - len(lines) - 2) :]:
        line = clip(line, room - 2)
        # A finished run is history: dimmed, so its "done" is not read as the current state.
        lines.append(" " + (colour(line) if phase == "running" else DIM + line + RESET))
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
