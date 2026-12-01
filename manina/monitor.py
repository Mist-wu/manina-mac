"""./board monitor: the service's live state in the terminal."""

import codecs
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import termios
import time
import tty
import unicodedata

from .service import ROOT, SOCKET, STATE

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


def tail(text, room):
    """The end of a string that fits: what was typed last stays in view."""
    if width(text) <= room:
        return text
    out = ""
    for char in reversed(text):
        if width(char + out) > room - 1:
            break
        out = char + out
    return "…" + out


def edit(text, keys):
    """The task box after a burst of keys: (text, "" while typing | "submit" | "cancel")."""
    if keys.startswith("\x1b"):  # Esc alone cancels; arrows and the like do nothing
        return text, "cancel" if keys == "\x1b" else ""
    for key in keys:
        if key in "\r\n":
            return text.strip(), "submit"
        if key in "\x7f\x08":
            text = text[:-1]
        elif key == "\x15":  # Ctrl-U
            text = ""
        elif key.isprintable():
            text += key
    return text, ""


def launch(goal):
    """Start ./board agent on its own, so it outlives the monitor: (process, what it wrote to stderr)."""
    errors = tempfile.TemporaryFile()
    child = subprocess.Popen(
        [sys.executable, "-m", "manina", "agent", "--", goal],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=errors,
        start_new_session=True,
    )
    return child, errors


def reap(child, errors, halted):
    """An agent that died leaves its log open; close it with the reason, which is returned."""
    if not child.returncode:
        return ""
    errors.seek(0)
    said = errors.read().decode(errors="replace").strip().splitlines()
    reason = "by the monitor" if halted else said[-1] if said else "agent failed"
    with (STATE / "agent.log").open("a") as log:
        log.write(f"stopped: {reason}\n")
    return "" if halted else reason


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
        "stopped": f"{YELLOW}○ 上次任务"
        f"{'到步数上限' if log and log[-1].endswith('step limit') else '已停止'} · {ago(idle)}{RESET}",
        "broken": f"{YELLOW}○ 上次任务中断 · {ago(idle)}{RESET}",
        "": f"{DIM}○ 尚无任务：按回车输入{RESET}",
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
    keyboard = sys.stdin.fileno()
    saved = termios.tcgetattr(keyboard)
    decode = codecs.getincrementaldecoder("utf-8")("ignore").decode
    rates = []
    state, polled = None, 0
    typing = None  # the task being typed, None while the box is closed
    child = errors = None  # the agent this monitor started
    halted = False
    notice, until = "", 0
    out.write("\x1b[?1049h\x1b[?25l")  # the alternate screen, no cursor
    try:
        tty.setcbreak(keyboard)
        while True:
            if time.monotonic() - polled >= 0.5:
                polled = time.monotonic()
                state = status()
                rates.append(state.get("airplay_kbps", 0) if state else 0)
                del rates[:-200]
            if child and child.poll() is not None:
                if reason := reap(child, errors, halted):
                    notice, until = "任务失败：" + reason, time.monotonic() + 15
                errors.close()
                child = None
            size = shutil.get_terminal_size()
            room = min(size.columns, 72)
            foot = []
            if time.monotonic() < until:
                foot.append(f" {YELLOW}{clip(notice, room - 2)}{RESET}")
            if typing is None:
                stop = "s 停止任务 · " if child else ""
                foot.append(f" {DIM}回车 输入任务 · {stop}q 退出{RESET}")
            else:
                shown = tail(typing, room - 9)
                foot.append(f" {BOLD}任务 >{RESET} {shown}")
                foot.append(f" {DIM}回车 运行 · Esc 取消{RESET}")
            lines = picture(state, rates, room, size.lines - len(foot) + 1)
            lines = lines[: size.lines - len(foot)] + foot
            out.write("\x1b[H" + "".join(line + "\x1b[K\n" for line in lines)[:-1])
            out.write("\x1b[J")
            if typing is None:
                out.write("\x1b[?25l")
            else:  # the cursor sits after the text, where an input method composes
                out.write(f"\x1b[{len(lines) - 1};{9 + width(shown)}H\x1b[?25h")
            out.flush()
            wait = max(0, polled + 0.5 - time.monotonic())
            if not select.select([keyboard], [], [], wait)[0]:
                continue
            keys = decode(os.read(keyboard, 4096))
            if typing is None:
                if keys in ("q", "Q", "\x1b"):
                    return
                if keys in ("\r", "\n"):
                    typing = ""
                elif keys in ("s", "S") and child:
                    halted, until = True, 0
                    child.terminate()
                continue
            typing, event = edit(typing, keys)
            if event:
                goal, typing = typing, None
                if event == "cancel" or not goal:
                    continue
                if child or agent_state()[1] == "running":
                    # Two agents would fight over one pointer.
                    notice = "已有任务在运行" + ("，先按 s 停止" if child else "")
                    until = time.monotonic() + 6
                    continue
                (child, errors), halted, until = launch(goal), False, 0
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(keyboard, termios.TCSADRAIN, saved)
        out.write("\x1b[?25h\x1b[?1049l")
        out.flush()
