#!/usr/bin/env python3
"""
claude-fleet - a single-window terminal dashboard for a fleet of Claude Code agents.

  * A central chat you drive, with worker agents tiled around it.
  * Type a plain goal -> a SMART planner (your best model) breaks it into
    specific, step-by-step briefs AND tags each with a tier (smart/cheap/free),
    then DISPATCHES one per agent. You watch them run in parallel, streaming live.
  * Type "@2 <task>" -> steer agent 2 directly (keeps its context).
  * /add_agent, /remove_agent  -> the fleet grows and shrinks on the fly.
  * /savemoney                 -> flip FULL POWER <-> SAVE MONEY. In SAVE MONEY the
    planner keeps the hard tasks on your best model and drops the easy ones to a
    cheap Claude (Haiku) or a free OUTSIDE model, so you still get a great result
    for a fraction of the cost.

Each agent is a real `claude` process in headless streaming mode
(`claude -p --output-format stream-json`). Continuity per agent is kept with
--session-id / --resume. Your real Claude login is used unless an agent is
assigned a cheap/free model, which is routed through the local FCC proxy.

Usage:
  python claude-fleet.py [--repo PATH] [--agents N] [--models m1,m2,...]
                         [--planner MODEL] [--save]
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import queue
import shutil
import socket
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.theme import Theme
from textual.widgets import Footer, Input, RichLog, Static

# ----- Claude visual theme -------------------------------------------------
CRAIL = "#d97757"      # Claude terracotta accent
INK = "#1a1a19"        # near-black background
PANEL = "#262624"      # panel background
LINE = "#44413c"       # muted border
TEXT = "#e5e4e0"       # off-white
MUTE = "#8a8780"       # muted text
GOOD = "#7fa66a"       # done / green
WARN = "#e0b341"       # working / amber
BAD = "#d9574f"        # error / red

# tier accent colours
SMART_C = "#d97757"    # your best model  (terracotta)
CHEAP_C = "#6ea8d9"    # cheap Claude     (steel blue)
FREE_C = "#5bbfa5"     # free outside     (teal)
NAMED_C = "#b088d9"    # a specific named model (violet)

SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"   # braille spinner frames for a working agent


# Snap each colour channel to a coarse grid. This is the single biggest FPS win:
# adjacent cells in a gradient land on the SAME hex, so Rich/Textual coalesce them
# into one styled run instead of one segment per character — cutting the number of
# segments the compositor builds and the colour-change escapes the terminal paints
# by several-fold. 16 levels/channel still reads as a smooth gradient.
_QSTEP = 16


def _qch(v: int) -> int:
    v = 0 if v < 0 else 255 if v > 255 else v
    q = (v + _QSTEP // 2) // _QSTEP * _QSTEP
    return 255 if q > 255 else q


def _lerp_hex(a: str, b: str, t: float) -> str:
    ar, ag, ab = int(a[1:3], 16), int(a[3:5], 16), int(a[5:7], 16)
    br, bg, bb = int(b[1:3], 16), int(b[3:5], 16), int(b[5:7], 16)
    r = _qch(round(ar + (br - ar) * t))
    g = _qch(round(ag + (bg - ag) * t))
    bl = _qch(round(ab + (bb - ab) * t))
    return f"#{r:02x}{g:02x}{bl:02x}"


def _maxhex(a: str, b: str) -> str:
    """Channel-wise max of two hex colors (for overlapping comets)."""
    return (f"#{_qch(max(int(a[1:3],16), int(b[1:3],16))):02x}"
            f"{_qch(max(int(a[3:5],16), int(b[3:5],16))):02x}"
            f"{_qch(max(int(a[5:7],16), int(b[5:7],16))):02x}")


def _pingpong(a: str, b: str, steps: int = 14) -> list[str]:
    up = [_lerp_hex(a, b, i / (steps - 1)) for i in range(steps)]
    return up + up[-2:0:-1]


# a breathing orange glow, dim -> bright -> dim
PULSE = _pingpong("#7a3a28", "#ff9a6e", 14)
PULSE_AMBER = _pingpong("#7a5a14", "#ffd45e", 12)   # for working agents

CLAUDE_THEME = Theme(
    name="claude",
    primary=CRAIL,
    secondary="#c4674a",
    accent=CRAIL,
    foreground=TEXT,
    background=INK,
    surface=PANEL,
    panel=PANEL,
    success=GOOD,
    warning=WARN,
    error=BAD,
    dark=True,
    variables={
        "block-cursor-background": CRAIL,
        "block-cursor-foreground": INK,
        "input-selection-background": f"{CRAIL} 35%",
        "footer-key-foreground": CRAIL,
    },
)

# ----- models & tiers ------------------------------------------------------
FCC_BASE = "http://127.0.0.1:8082"
FCC_MODELS = {
    "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2",
}

# Outside / free models, routed through the FCC proxy. Edit this list to add more
# (anything the local proxy can serve — Groq, NVIDIA NIM, etc.).
OUTSIDE_MODELS = [
    "anthropic/groq/openai/gpt-oss-120b",
    "anthropic/groq/llama-3.3-70b-versatile",
    "anthropic/nvidia/qwen/qwen2.5-coder-32b-instruct",
]

CHEAP_MODEL = "claude-haiku-5-5"   # cheap Claude via FCC

TIER_SMART, TIER_CHEAP, TIER_FREE = "smart", "cheap", "free"
TIERS = (TIER_SMART, TIER_CHEAP, TIER_FREE)


def is_fcc(model: str) -> bool:
    """A model id that should be routed through the FCC proxy (free/cheap models)."""
    if not model:
        return False
    return "/" in model or model in FCC_MODELS


def fcc_up(timeout: float = 0.35) -> bool:
    """Is the local FCC proxy reachable? Cheap/free models need it."""
    try:
        host_port = FCC_BASE.split("//", 1)[1]
        host, port = host_port.split(":")
        with socket.create_connection((host, int(port)), timeout):
            return True
    except OSError:
        return False


def model_for_tier(tier: str, save_money: bool) -> str:
    """Resolve a planner tier + current mode into a concrete model id.

    FULL POWER: everything on your best login model (highest quality).
    SAVE MONEY: hard tasks stay on login; easy ones drop to cheap/free.
    """
    if not save_money:
        return ""                       # login everywhere
    if tier == TIER_FREE and OUTSIDE_MODELS:
        return OUTSIDE_MODELS[0]
    if tier == TIER_CHEAP:
        return CHEAP_MODEL
    return ""                            # TIER_SMART -> keep the best


def tier_of_model(model: str) -> tuple[str, str]:
    """(short label, accent colour) for however an agent is currently wired."""
    if not model:
        return ("SMART", SMART_C)
    if "/" in model:
        return ("FREE", FREE_C)
    if "haiku" in model:
        return ("CHEAP", CHEAP_C)
    return (model.replace("claude-", "").upper()[:8], NAMED_C)


_ANTHROPIC_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                  "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL")


def child_env(model: str) -> dict:
    """Environment for a spawned `claude`. Scrub any stray ANTHROPIC_* (e.g. a
    user-wide ANTHROPIC_API_KEY) so real-login agents use the signed-in OAuth
    session, then set FCC routing only for free/cheap-model agents."""
    env = os.environ.copy()
    for k in _ANTHROPIC_ENV:
        env.pop(k, None)
    if is_fcc(model):
        env["ANTHROPIC_BASE_URL"] = FCC_BASE
        env["ANTHROPIC_AUTH_TOKEN"] = "fcc-local"
        env["ANTHROPIC_MODEL"] = model
        env["ANTHROPIC_SMALL_FAST_MODEL"] = CHEAP_MODEL
    return env


def _result_text(obj) -> str:
    """Pull the assistant's final text out of `claude --output-format json`,
    which may be a dict wrapper, a list of event dicts, or already a JSON array."""
    if isinstance(obj, dict):
        r = obj.get("result")
        return r if isinstance(r, str) else ""
    if isinstance(obj, list):
        if obj and all(isinstance(x, str) for x in obj):
            return json.dumps(obj)                      # already the task array
        for item in reversed(obj):                       # newest result event
            if isinstance(item, dict) and item.get("type") == "result" \
                    and isinstance(item.get("result"), str):
                return item["result"]
        texts = []                                       # else stitch assistant text
        for item in obj:
            if isinstance(item, dict) and item.get("type") == "assistant":
                for b in item.get("message", {}).get("content", []):
                    if b.get("type") == "text" and b.get("text"):
                        texts.append(b["text"])
        return "\n".join(texts)
    return ""


def claude_exe() -> str:
    # Prefer the real .exe: the .cmd/.ps1 shim runs via cmd.exe, which mangles
    # multi-line prompt args (newlines, quotes) and can swallow output.
    direct = (Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules"
              / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe")
    if direct.exists():
        return str(direct)
    exe = shutil.which("claude")
    if exe:
        return exe
    return "claude"


# ----- one worker agent ----------------------------------------------------
@dataclass
class Agent:
    idx: int
    model: str = ""              # "" = real Claude login default
    session_id: str = ""         # set on first run, reused via --resume
    started: bool = False
    busy: bool = False
    proc: subprocess.Popen | None = None
    thread: threading.Thread | None = None
    start_time: float = 0.0      # when the current run began
    last_elapsed: float = 0.0    # seconds of the last finished run
    total_cost: float = 0.0      # $ accumulated across runs (login model only)

    @property
    def name(self) -> str:
        return f"agent {self.idx}"

    @property
    def label(self) -> str:
        m = self.model or "claude (login)"
        return f"{self.name}  ·  {m}"


LOGO = [
    r"    ╲   ╲   ╲  │  ╱   ╱   ╱    ",
    r"      ╲   ╲  ╲ │ ╱  ╱   ╱      ",
    r"  ──  ──  ──   ✦   ──  ──  ──  ",
    r"      ╱   ╱  ╱ │ ╲  ╲   ╲      ",
    r"    ╱   ╱   ╱  │  ╲   ╲   ╲    ",
]


def _wheel(x: float) -> str:
    """A colour from a looping Claude-palette wheel (smart→free→cheap→smart)."""
    stops = [SMART_C, FREE_C, CHEAP_C, SMART_C]
    k = (x % 1.0) * 3.0
    i = int(k)
    return _lerp_hex(stops[i], stops[i + 1], k - i)


class _Row:
    """Builds one line of the UI while merging consecutive cells that share a
    style into a single Text.append. Combined with colour quantization this
    turns a row of ~140 per-character segments into a handful of styled runs —
    the compositor and the terminal then do a fraction of the work per frame."""

    __slots__ = ("t", "_run", "_st")

    def __init__(self) -> None:
        self.t = Text(no_wrap=True, end="")
        self._run: list[str] = []
        self._st = None

    def add(self, ch: str, style=None) -> None:
        if style == self._st:
            self._run.append(ch)
        else:
            self._flush()
            self._run = [ch]
            self._st = style

    def _flush(self) -> None:
        if self._run:
            self.t.append("".join(self._run), style=self._st)
            self._run = []

    def done(self) -> Text:
        self._flush()
        return self.t


class HeaderBar(Static):
    """A live command-deck header: a spectrum equalizer that reacts to fleet
    activity, with a shimmering title, clock, session timer and fleet cost."""

    def __init__(self, app_ref: "FleetApp", **kw) -> None:
        super().__init__(**kw)
        self._app = app_ref
        self._t = 0

    def on_mount(self) -> None:
        self._app.register_anim(self, 2)        # header: ~6 fps (it redraws fully)

    def _tick(self) -> None:
        self._t += 1
        self.refresh()

    def render(self):
        return self._draw(int(self.size.width), int(self.size.height))

    def _draw(self, w: int, h: int):
        if w < 10 or h < 2:
            return Text("")
        t = self._t
        act = self._app.fleet_activity()
        bars_h = h - 1
        heights = []
        for x in range(w):
            a = 0.5 + 0.5 * math.sin(x * 0.30 + t * 0.25)
            b = 0.5 + 0.5 * math.sin(x * 0.11 - t * 0.17)
            v = 0.18 + 0.82 * (0.35 + 0.65 * act) * a * b + 0.12 * act
            heights.append(max(0.08, min(1.0, v)))
        rows = []
        for r in range(bars_h):
            line = _Row()
            level = bars_h - r                      # top row = tallest bars
            for x in range(w):
                if heights[x] * bars_h >= level:
                    bright = 0.45 + 0.55 * (level / bars_h)
                    line.add("█", _lerp_hex(INK, _wheel(x / w + t * 0.004), bright))
                elif ((x * 7 + r * 13 + t) % 41) == 0:    # drifting starfield behind the bars
                    line.add("·", _lerp_hex(INK, _wheel(x / w), 0.5))
                else:
                    line.add(" ")
            rows.append(line.done())
        # title / clock / timer / cost row
        title = " ◇ C L A U D E   F L E E T ◇ "
        clock = datetime.datetime.now().strftime(" %H:%M:%S ")
        el = int(time.time() - self._app.t0)
        right = f" ⏱ {el // 60:02d}:{el % 60:02d}   ${self._app.fleet_cost():.3f} "
        buf = [" "] * w
        mid = max(len(clock), (w - len(title)) // 2)

        def put(s: str, start: int) -> None:
            for i, ch in enumerate(s):
                if 0 <= start + i < w:
                    buf[start + i] = ch
        put(clock, 0)
        put(right, w - len(right))
        put(title, mid)
        s = "".join(buf)
        pos = t % (w + 14)
        trow = _Row()
        for x, ch in enumerate(s):
            if mid <= x < mid + len(title):
                b = max(0.0, 1.0 - abs(x - pos) / 5.0)
                trow.add(ch, f"bold {_lerp_hex(CRAIL, '#ffe4c7', b)}")
            elif x < len(clock):
                trow.add(ch, MUTE)
            elif x >= w - len(right):
                trow.add(ch, f"bold {GOOD}")
            else:
                trow.add(ch, MUTE)
        rows.append(trow.done())
        return Text("\n", end="").join(rows)


class SideRail(Static):
    """An animated vertical rail framing the fleet — flowing energy whose
    density tracks how busy the fleet is, with the odd bright spark."""

    def __init__(self, app_ref: "FleetApp", side: str, **kw) -> None:
        super().__init__(**kw)
        self._app = app_ref
        self._side = side          # "l" or "r"
        self._t = 0

    def on_mount(self) -> None:
        self._app.register_anim(self, 3)        # ambient rail: ~5 fps is plenty

    def _tick(self) -> None:
        self._t += 1
        self.refresh()

    def render(self):
        return self._draw(int(self.size.width), int(self.size.height))

    def _draw(self, w: int, h: int):
        if w < 1 or h < 2:
            return Text("")
        act = self._app.fleet_activity()
        t = self._t
        dirn = 1 if self._side == "l" else -1
        thresh = 0.86 - 0.42 * act       # sparser rail = fewer per-cell runs
        rows = []
        for r in range(h):
            line = _Row()
            for c in range(w):
                phase = r * 0.55 + c * 1.7 + t * 0.4 * dirn
                v = 0.5 + 0.5 * math.sin(phase)
                if v > thresh:
                    col = _lerp_hex("#2d2620", _wheel((r / max(1, h)) + t * 0.01), v)
                    line.add("•" if v > 0.93 else "·", col)
                else:
                    line.add(" ")
            rows.append(line.done())
        # a bright comet sliding along the rail
        cj = int((t * 0.5) % h) if dirn > 0 else int((h - 1) - (t * 0.5) % h)
        if 0 <= cj < h and w >= 1:
            cx = w // 2
            rows[cj] = Text(" " * cx, end="") + Text("✦", style=f"bold {PULSE[t % len(PULSE)]}") \
                + Text(" " * (w - cx - 1), end="")
        # pulsing end-caps (brackets) top & bottom
        cap_col = PULSE_AMBER[t % len(PULSE_AMBER)]
        cx = w // 2
        tcap = "┏" if self._side == "l" else "┓"
        bcap = "┗" if self._side == "l" else "┛"
        rows[0] = Text(" " * cx, end="") + Text(tcap, style=f"bold {cap_col}") + Text(" " * (w - cx - 1), end="")
        rows[-1] = Text(" " * cx, end="") + Text(bcap, style=f"bold {cap_col}") + Text(" " * (w - cx - 1), end="")
        return Text("\n", end="").join(rows)


class Ticker(Static):
    """A scrolling status marquee along the bottom."""

    def __init__(self, app_ref: "FleetApp", **kw) -> None:
        super().__init__(**kw)
        self._app = app_ref
        self._t = 0

    def on_mount(self) -> None:
        self._app.register_anim(self, 2)        # marquee: ~7.5 fps

    def _tick(self) -> None:
        self._t += 1
        self.refresh()

    def _msg(self) -> str:
        a = self._app
        running = sum(1 for ag in a.agents.values() if ag.busy)
        parts = [
            "SAVE MONEY" if a.save_money else "FULL POWER",
            f"{len(a.agents)} agents · {running} running",
            f"fleet ${a.fleet_cost():.3f}",
            "FCC up" if a.fcc else "FCC down",
            f"planner {a.planner_model or 'login'}",
            "tip: /add_agent · /savemoney · @n <task> · /help",
        ]
        return "     ◆     ".join(parts) + "     ◆     "

    def render(self):
        w = int(self.size.width)
        if w < 4:
            return Text("")
        msg = self._msg()
        s = msg * ((w // max(1, len(msg))) + 2)
        off = self._t % len(msg)
        win = s[off:off + w]
        line = _Row()
        for x, ch in enumerate(win):
            if ch == "◆":
                line.add(ch, f"bold {_wheel(x / w + self._t * 0.01)}")
            else:
                line.add(ch, MUTE)
        return line.done()


class StatusBar(Static):
    """A live one-line HUD: mode, planner, agent counts, fleet cost, proxy state."""

    def __init__(self, app_ref: "FleetApp", **kw) -> None:
        super().__init__(**kw)
        self._app = app_ref
        self._i = 0

    def on_mount(self) -> None:
        self._app.register_anim(self, 6)        # HUD: ~2.5 fps
        self._tick()

    def _tick(self) -> None:
        self._i += 1
        a = self._app
        running = sum(1 for ag in a.agents.values() if ag.busy)
        mode_on = a.save_money
        glow = PULSE_AMBER[self._i % len(PULSE_AMBER)]
        t = Text(no_wrap=True, end="")
        if mode_on:
            t.append("  SAVE MONEY ", style=f"bold {INK} on {FREE_C}")
        else:
            t.append("  FULL POWER ", style=f"bold {INK} on {glow}")
        t.append("  planner ", style=MUTE)
        t.append(a.planner_model or "claude (login)", style=f"bold {SMART_C}")
        t.append("   agents ", style=MUTE)
        t.append(str(len(a.agents)), style=f"bold {TEXT}")
        t.append(f" ({running} running)", style=WARN if running else MUTE)
        t.append("   fleet ", style=MUTE)
        t.append(f"${a.fleet_cost():.3f}", style=f"bold {GOOD}")
        t.append("   FCC ", style=MUTE)
        t.append("● up" if a.fcc else "○ down", style=GOOD if a.fcc else BAD)
        self.update(t)


class Connector(Static):
    """Animated streams flowing from the agents and converging into the center chat."""

    def __init__(self, n: int = 1, flip: bool = False, count_getter=None,
                 activity_getter=None, **kw) -> None:
        super().__init__(**kw)
        self.n = max(1, n)
        self.flip = flip   # False: agents above, flow downward; True: agents below, flow up
        self._getter = count_getter
        self._acts = activity_getter   # -> list of per-lane intensities 0..1
        self._t = 0

    def on_mount(self) -> None:
        self.app.register_anim(self, 2)         # converging packets: ~7.5 fps

    def _tick(self) -> None:
        self._t += 1
        self.refresh()

    def _count(self) -> int:
        if self._getter is not None:
            try:
                return max(1, int(self._getter()))
            except Exception:  # noqa: BLE001
                return self.n
        return self.n

    def render(self):
        return self._draw(int(self.size.width), int(self.size.height))

    def _draw(self, w: int, h: int):
        if w < 4 or h < 1:
            return Text("")
        acts = []
        if self._acts is not None:
            try:
                acts = list(self._acts())
            except Exception:  # noqa: BLE001
                acts = []
        n = len(acts) if acts else self._count()
        xc = w // 2
        base, head = "#3a2f22", "#ffd9a0"
        grid = [[" "] * w for _ in range(h)]
        sty = [[base] * w for _ in range(h)]
        tot = 0.0
        for i in range(n):
            lvl = acts[i] if i < len(acts) else 0.0
            tot += lvl
            scale = 0.22 + 0.78 * lvl           # idle lanes dim, active lanes blaze
            xi = int((i + 0.5) * w / n)
            for r in range(h):
                p = (r / (h - 1)) if h > 1 else 1.0     # 0 = agent side, 1 = center side
                if self.flip:
                    p = 1.0 - p
                x = max(0, min(w - 1, int(round(xi + (xc - xi) * p))))
                flow = (self._t * 0.22 - p * (h + 2)) % 4.0      # bands travel toward center
                if flow < 1.0:
                    inten = (1.0 - flow) * scale                 # bright packet head
                elif flow < 2.0:
                    inten = (2.0 - flow) * 0.4 * scale           # dim trailing tail
                else:
                    inten = 0.0
                grid[r][x] = "•" if inten > 0.25 else "·"
                sty[r][x] = _lerp_hex(base, head, max(0.0, inten))
        # converge into a bright trunk + arrow pointing into the chat
        crow = (h - 1) if not self.flip else 0
        if 0 <= crow < h:
            grid[crow][xc] = "▼" if not self.flip else "▲"
            avg = min(1.0, tot / max(1, n)) if acts else 1.0
            trunk = _lerp_hex("#5a4a30", PULSE[self._t % len(PULSE)], 0.3 + 0.7 * avg)
            sty[crow][xc] = trunk
            for dx in (-2, -1, 1, 2):
                xx = xc + dx
                if 0 <= xx < w and grid[crow][xx] == " ":
                    grid[crow][xx] = "─"
                    sty[crow][xx] = base
        rows = []
        for r in range(h):
            row = _Row()
            for c in range(w):
                row.add(grid[r][c], sty[r][c])
            rows.append(row.done())
        return Text("\n", end="").join(rows)


class AgentPanel(Static):
    """A hand-drawn agent frame with a comet of light orbiting its border."""

    BASE = {"idle": "#34322e", "working": "#5a4216", "done": "#2e4a28", "error": "#4a241f"}
    HEAD = {"idle": "#9a9790", "working": "#ffe2ad", "done": "#c2ecab", "error": "#ffa79b"}
    GLYPH = {"idle": "○", "working": "◐", "done": "●", "error": "✕"}

    SPARK = " ▁▂▃▄▅▆▇█"

    def __init__(self, agent: Agent) -> None:
        super().__init__(id=f"panel-{agent.idx}")
        self.agent = agent
        self._status = "idle"
        self.lines: deque = deque(maxlen=400)   # entries: [style, text]
        self._cur: list | None = None
        self._phase = 0.0
        self._spin = 0
        self._act = 0                      # chars streamed since last tick
        self._hist: deque = deque(maxlen=120)   # activity heartbeat samples
        self._flash_until = 0.0            # bright border ring after a tool fires

    def on_mount(self) -> None:
        self.lines.append([f"italic {MUTE}", "waiting for work…"])
        self.app.register_anim(self, 2)         # spinner/comet: ~7.5 fps (was 16)

    # ---- output feed ----
    def feed_reset(self) -> None:
        self.lines.clear()
        self._cur = None

    def add(self, style: str, text: str) -> None:
        for ln in str(text).split("\n"):
            self.lines.append([style, ln])
            if ln.strip().startswith("⚙"):   # tool fired -> flash the border ring
                self._flash_until = time.time() + 0.45
                self._act += 40
        self._cur = None

    def add_stream(self, chunk: str) -> None:
        self._act += len(str(chunk))
        parts = str(chunk).split("\n")
        if self._cur is None:
            self._cur = [TEXT, ""]
            self.lines.append(self._cur)
        self._cur[1] += parts[0]
        for p in parts[1:]:
            self._cur = [TEXT, p]
            self.lines.append(self._cur)

    def set_status(self, status: str) -> None:
        if status == "working" and self._status != "working":
            self._phase = 0.0
        self._status = status

    def _tick(self) -> None:
        self._spin = (self._spin + 1) % len(SPIN)
        self._phase += 1.0
        self._hist.append(self._act)
        self._act = 0
        self.refresh()

    def pulse_level(self) -> float:
        """0..1 recent output activity, for the connector lanes."""
        recent = max(list(self._hist)[-8:] or [0])
        norm = min(1.0, recent / 80.0)
        if self._status == "working":
            return max(0.4, norm)
        if self._status in ("done", "error"):
            return min(0.25, norm)
        return 0.0

    def _spark_cells(self, width: int) -> list[tuple[str, float]]:
        vals = list(self._hist)[-width:]
        vals = [0] * (width - len(vals)) + vals
        mx = max(vals) or 1
        out = []
        for v in vals:
            lvl = v / mx
            out.append((self.SPARK[min(8, int(round(lvl * 8)))], lvl))
        return out

    # ---- drawing ----
    @staticmethod
    def _bchar(r: int, c: int, w: int, h: int) -> str:
        if r == 0:
            return "╭" if c == 0 else "╮" if c == w - 1 else "─"
        if r == h - 1:
            return "╰" if c == 0 else "╯" if c == w - 1 else "─"
        return "│"

    def _subtitle(self) -> str:
        """status · elapsed · $cost, right-aligned in the bottom border."""
        st = self._status
        if st == "working" and self.agent.start_time:
            el = time.time() - self.agent.start_time
        else:
            el = self.agent.last_elapsed
        bits = [st]
        if el:
            bits.append(f"{int(el) // 60:d}:{int(el) % 60:02d}")
        if self.agent.total_cost:
            bits.append(f"${self.agent.total_cost:.3f}")
        return " " + " · ".join(bits) + " "

    def render(self):
        return self._draw(int(self.size.width), int(self.size.height))

    def _draw(self, w: int, h: int):
        if w < 6 or h < 3:
            return Text("")
        now = time.time()
        st = self._status
        base, head = self.BASE[st], self.HEAD[st]
        tier_lbl, tier_col = tier_of_model(self.agent.model)
        flashing = now < self._flash_until
        if flashing:
            head = _maxhex(head, "#fff2d0")

        # perimeter cells, clockwise from top-left
        coords = []
        coords += [(0, c) for c in range(w)]
        coords += [(r, w - 1) for r in range(1, h)]
        coords += [(h - 1, c) for c in range(w - 2, -1, -1)]
        coords += [(r, 0) for r in range(h - 2, 0, -1)]
        P = len(coords)
        pindex = {pos: i for i, pos in enumerate(coords)}

        if flashing:
            speed, trail, heads, moving = 0.0, P, [], False
        elif st == "working":
            speed, trail, heads, moving = 1.7, max(9, P // 3), [(0.0, 1.0), (P / 2, 0.55)], True
        elif st == "idle":
            speed, trail, heads, moving = 0.4, max(5, P // 6), [(0.0, 0.6)], True
        else:
            moving = False

        if flashing:
            def bcolor(i: int) -> str:
                return head
        elif moving:
            hp = (self._phase * speed) % P

            def bcolor(i: int) -> str:
                col = base
                for off, amp in heads:
                    d = (hp + off - i) % P
                    if d <= trail:
                        col = _maxhex(col, _lerp_hex(base, head, (1 - d / trail) * amp))
                return col
        else:
            b = 0.30 + 0.45 * (0.5 + 0.5 * math.sin(self._phase * 0.14))
            glow = _lerp_hex(base, head, b)

            def bcolor(i: int) -> str:
                return glow

        glyph = SPIN[self._spin] if st == "working" else self.GLYPH[st]
        title = f" {glyph} {self.agent.label} "[: max(0, w - 4)]
        badge = f"[{tier_lbl}]"
        sub = self._subtitle()

        spark_row = (h - 2) if h >= 4 else -1      # last interior row = heartbeat
        spark = self._spark_cells(w - 2) if spark_row > 0 else []
        feed_rows = (h - 2) - (1 if spark_row > 0 else 0)
        shown = list(self.lines)[-feed_rows:]

        rows = []
        for r in range(h):
            row = _Row()
            for c in range(w):
                pos = (r, c)
                if pos in pindex:
                    # tier badge on the top border, right side
                    if r == 0 and (w - 3 - len(badge)) <= c < (w - 3):
                        row.add(badge[c - (w - 3 - len(badge))], f"bold {tier_col}")
                        continue
                    if r == 0 and 2 <= c < 2 + len(title):
                        row.add(title[c - 2], f"bold {head}")
                        continue
                    if r == h - 1 and (w - 2 - len(sub)) <= c < (w - 2):
                        row.add(sub[c - (w - 2 - len(sub))], f"bold {head}")
                        continue
                    row.add(self._bchar(r, c, w, h), bcolor(pindex[pos]))
                elif r == spark_row:
                    ci = c - 1
                    if 0 <= ci < len(spark):
                        ch, lvl = spark[ci]
                        row.add(ch, _lerp_hex(base, tier_col, 0.25 + 0.75 * lvl))
                    else:
                        row.add(" ")
                else:
                    seg = shown[r - 1] if 0 <= r - 1 < len(shown) else None
                    ci = c - 1
                    if seg and ci < len(seg[1]):
                        row.add(seg[1][ci], seg[0])
                    else:
                        row.add(" ")
            rows.append(row.done())
        return Text("\n", end="").join(rows)


class GaugeRow(Static):
    """A cluster of live gauges: run meter, fleet-activity sparkbar, cost, and a
    per-agent mini-map (one cell each: tier colour + status glyph + activity)."""

    GLY = {"idle": "○", "working": "◐", "done": "●", "error": "✕"}

    def __init__(self, app_ref: "FleetApp", **kw) -> None:
        super().__init__(**kw)
        self._app = app_ref
        self._t = 0
        self._hist: deque = deque([0.0] * 24, maxlen=24)

    def on_mount(self) -> None:
        self._app.register_anim(self, 3)        # gauges: ~5 fps

    def _tick(self) -> None:
        self._t += 1
        self._hist.append(self._app.fleet_activity())
        self.refresh()

    @staticmethod
    def _bar(frac: float, n: int) -> str:
        k = max(0, min(n, int(round(frac * n))))
        return "▓" * k + "░" * (n - k)

    def render(self):
        a = self._app
        agents = a.agents
        total = len(agents)
        running = sum(1 for ag in agents.values() if ag.busy)
        t = Text(no_wrap=True, end="")
        # run meter
        t.append("  RUN ", style=MUTE)
        t.append(self._bar(running / total if total else 0, 6), style=WARN)
        t.append(f" {running}/{total}", style=TEXT)
        # activity sparkbar
        t.append("    ACT ", style=MUTE)
        spk = " ▁▂▃▄▅▆▇█"
        for i, v in enumerate(list(self._hist)[-16:]):
            t.append(spk[min(8, int(round(v * 8)))], style=_wheel(i / 16 + self._t * 0.01))
        # cost
        t.append(f"    COST ${a.fleet_cost():.3f}", style=f"bold {GOOD}")
        # fleet mini-map
        t.append("    FLEET ", style=MUTE)
        try:
            for p in self._app.query("AgentPanel"):
                lbl, col = tier_of_model(p.agent.model)
                lvl = p.pulse_level()
                g = self.GLY.get(p._status, "○")
                t.append(g, style=f"bold {_lerp_hex('#55514a', col, 0.35 + 0.65 * lvl)}")
        except Exception:  # noqa: BLE001
            pass
        return t


class ChatDivider(Static):
    """An animated accent line across the top of the central chat."""

    def __init__(self, app_ref: "FleetApp", **kw) -> None:
        super().__init__(**kw)
        self._app = app_ref
        self._t = 0

    def on_mount(self) -> None:
        self._app.register_anim(self, 3)        # accent sweep: ~5 fps

    def _tick(self) -> None:
        self._t += 1
        self.refresh()

    def render(self):
        w = int(self.size.width)
        if w < 8:
            return Text("")
        t = self._t
        act = self._app.fleet_activity()
        xc = w // 2
        pos = t % (w + 8)
        line = _Row()
        for x in range(w):
            # a bright run sweeps across a faint rule; arrows point inward
            b = max(0.0, 1.0 - abs(x - pos) / 6.0) * (0.4 + 0.6 * act)
            if x == xc:
                ch = "✦"
            elif x < xc:
                ch = "»" if (x - t) % 6 == 0 else "─"
            else:
                ch = "«" if (x + t) % 6 == 0 else "─"
            line.add(ch, _lerp_hex("#3a332c", _wheel(x / w + t * 0.01), max(0.18, b)))
        return line.done()


class InfoSidebar(Static):
    """Right-hand column of the central panel: a live feed of the important
    events, and a quick reference of the tools/commands you can use."""

    TOOLS = [
        ("<goal>", "plan & swarm"),
        ("@n <task>", "steer agent n"),
        ("/add_agent", "add an agent"),
        ("/remove_agent n", "remove agent n"),
        ("/savemoney", "cheap/free"),
        ("/fullpower", "all on login"),
        ("/planner m", "set planner"),
        ("/repo [path]", "switch project"),
        ("/all <task>", "task to all"),
        ("/models", "model tiers"),
        ("/agents", "list agents"),
        ("/stop  ^S", "stop all"),
        ("/help", "everything"),
    ]

    def __init__(self, app_ref: "FleetApp", **kw) -> None:
        super().__init__(**kw)
        self._app = app_ref

    def on_mount(self) -> None:
        self._app.register_anim(self, 4)        # event feed: ~3.75 fps

    def _tick(self) -> None:
        self.refresh()

    def render(self):
        w = int(self.size.width) or 32
        h = int(self.size.height) or 20
        tools_block = len(self.TOOLS) + 2       # header + spacer
        ev_rows = max(1, h - tools_block - 1)
        t = Text(no_wrap=True, end="")
        t.append("⚡ IMPORTANT\n", style=f"bold {CRAIL}")
        evs = list(self._app.events)[:ev_rows]
        for sty, txt in evs:
            s = txt if len(txt) <= w else txt[: max(0, w - 1)] + "…"
            t.append(s + "\n", style=sty)
        for _ in range(ev_rows - len(evs)):
            t.append("\n")
        t.append("─" * w + "\n", style=LINE)
        t.append("🛠 TOOLS\n", style=f"bold {CRAIL}")
        for cmd, desc in self.TOOLS:
            t.append(cmd, style=f"bold {CHEAP_C}")
            pad = max(1, 17 - len(cmd))
            line = " " * pad + desc
            t.append((line[: max(0, w - len(cmd))]) + "\n", style=MUTE)
        return t


# ----- the app -------------------------------------------------------------
class FleetApp(App):
    CSS = f"""
    Screen {{ background: {INK}; color: {TEXT}; layout: vertical; }}

    * {{ scrollbar-background: {PANEL}; scrollbar-color: {CRAIL} 55%;
         scrollbar-color-hover: {CRAIL}; scrollbar-size: 1 1; }}

    #header {{ height: 5; background: {INK}; margin: 0 1; }}
    #status {{ height: 1; background: {INK}; color: {TEXT}; margin: 0 1; }}
    #gauges {{ height: 1; background: {INK}; margin: 0 1; }}
    #ticker {{ height: 1; background: {PANEL}; margin: 0 1; }}
    #chatdiv {{ height: 1; background: {PANEL}; }}

    #body {{ height: 1fr; }}
    #rail-l, #rail-r {{ width: 3; height: 100%; background: {INK}; }}
    #stack {{ width: 1fr; height: 100%; }}

    #top-row, #bottom-row {{ height: 1fr; }}
    #flow-top, #flow-bottom {{ height: 2; background: {INK}; }}
    #center {{ height: 2fr; }}
    .agent-row {{ height: 100%; align: center middle; }}

    AgentPanel {{
        width: 1fr; height: 100%; margin: 1 2;
        border: none; padding: 0; background: {INK};
    }}

    #center {{
        border: round {CRAIL}; background: {PANEL};
        border-title-color: {CRAIL}; border-title-style: bold;
        margin: 0 1; padding: 0 1;
    }}
    #chatcol {{ width: 1fr; height: 100%; }}
    #sidebar {{ width: 34; height: 100%; padding: 0 0 0 1;
                border-left: solid {LINE}; background: {PANEL}; color: {TEXT}; }}
    #chat {{ height: 1fr; background: {PANEL}; }}
    #prompt {{
        dock: bottom; border: tall {CRAIL}; background: {INK};
        color: {TEXT}; margin-top: 1;
    }}
    #prompt:focus {{ border: tall {WARN}; }}

    Footer {{ background: {PANEL}; }}
    """

    TITLE = "CLAUDE FLEET"

    BINDINGS = [
        Binding("ctrl+s", "stop_all", "Stop all"),
        Binding("ctrl+l", "clear_chat", "Clear feed"),
        Binding("ctrl+n", "add_agent", "Add agent"),
        Binding("ctrl+o", "save_money", "Save money"),
        Binding("ctrl+q", "quit", "Quit"),
    ]

    MAX_AGENTS = 10
    ANIM = 1 / 12          # base animation clock (one timer for the whole UI)

    def __init__(self, repo: str, n_agents: int, models: list[str],
                 planner: str = "", save_money: bool = False) -> None:
        super().__init__()
        self.repo = repo
        self.agents: dict[int, Agent] = {}
        self._next_idx = 1
        self._init_models = models
        self._init_n = max(1, min(n_agents, self.MAX_AGENTS))
        for i in range(self._init_n):
            model = models[i] if i < len(models) else ""
            idx = self._next_idx
            self._next_idx += 1
            self.agents[idx] = Agent(idx=idx, model=model)
        self.planner_model = planner
        self.save_money = save_money
        self.fcc = fcc_up()
        self.t0 = time.time()
        self.events: deque = deque(maxlen=200)   # (style, text) newest-first feed
        self._q: "queue.Queue" = queue.Queue()
        # one shared animation clock drives every widget (see _animate); each
        # widget registers with a frame divisor so ambient chrome ticks slower
        # than the active elements, and fleet activity is computed once a frame.
        self._frame = 0
        self._anim: list[tuple] = []             # (widget, every_n_frames)
        self._activity = 0.0                     # cached 0..1 fleet busyness
        self._acts_cache: dict[str, list[float]] = {}

    def log_event(self, text: str, style: str = TEXT) -> None:
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        self.events.appendleft((style, f"{stamp} {text}"))

    # ---- agent bookkeeping ----
    def ordered(self) -> list[Agent]:
        return [self.agents[i] for i in sorted(self.agents)]

    def fleet_cost(self) -> float:
        return sum(a.total_cost for a in self.agents.values())

    def fleet_activity(self) -> float:
        """0..1 overall busyness, driving the header/rails/trunk glow.
        Returns the value cached once per animation frame by _compute_caches,
        so the many widgets that read it don't each re-query the DOM."""
        return self._activity

    def _row_count(self, row_id: str) -> int:
        try:
            return len(self.query(f"#{row_id} AgentPanel"))
        except Exception:  # noqa: BLE001
            return 0

    def _row_acts(self, row_id: str) -> list[float]:
        """Per-lane output activity (0..1) for a row's agents, in panel order.
        Served from the per-frame cache (see _compute_caches)."""
        return self._acts_cache.get(row_id, [])

    # ---- one shared animation clock ----
    def register_anim(self, widget, every: int = 1) -> None:
        """A widget asks to be ticked every `every` frames of the shared clock,
        instead of owning its own timer. Fewer, coherent repaints = higher FPS."""
        self._anim.append((widget, max(1, int(every))))

    def _compute_caches(self) -> None:
        """Query the agent panels ONCE per frame and cache everything the
        animated chrome reads (overall activity + per-row lane activity)."""
        acts: dict[str, list[float]] = {}
        all_levels: list[float] = []
        try:
            for row_id in ("top-row", "bottom-row"):
                lane = [p.pulse_level() for p in self.query(f"#{row_id} AgentPanel")]
                acts[row_id] = lane
                all_levels += lane
        except Exception:  # noqa: BLE001
            pass
        self._acts_cache = acts
        self._activity = (min(1.0, sum(all_levels) / len(all_levels) * 1.4)
                          if all_levels else 0.0)

    def _clock_tick(self) -> None:
        """The single heartbeat: refresh caches, pump worker events, then tick
        each registered widget on its own cadence (pruning any removed ones).
        (Not named _animate: Textual reserves that attribute on every widget.)"""
        self._frame += 1
        self._compute_caches()
        self._drain()
        alive = []
        for widget, every in self._anim:
            if not getattr(widget, "is_mounted", False):
                continue          # agent panel was removed -> drop it
            alive.append((widget, every))
            if self._frame % every == 0:
                try:
                    widget._tick()
                except Exception:  # noqa: BLE001
                    pass
        self._anim = alive

    # ---- layout: agents on top & bottom, central chat in the middle ----
    def compose(self) -> ComposeResult:
        yield HeaderBar(self, id="header")
        yield StatusBar(self, id="status")
        yield GaugeRow(self, id="gauges")
        agents = self.ordered()
        half = (len(agents) + 1) // 2
        top, bottom = agents[:half], agents[half:]
        with Horizontal(id="body"):
            yield SideRail(self, "l", id="rail-l")
            with Vertical(id="stack"):
                with Horizontal(id="top-row", classes="agent-row"):
                    for a in top:
                        yield AgentPanel(a)
                yield Connector(len(top) or 1, flip=False, id="flow-top",
                                count_getter=lambda: self._row_count("top-row"),
                                activity_getter=lambda: self._row_acts("top-row"))
                with Horizontal(id="center"):
                    with Vertical(id="chatcol"):
                        yield ChatDivider(self, id="chatdiv")
                        yield RichLog(highlight=False, markup=True, wrap=True, id="chat")
                        yield Input(placeholder="goal to plan & swarm…  (@2 <task> · /add_agent · /savemoney · /help)",
                                    id="prompt")
                    yield InfoSidebar(self, id="sidebar")
                yield Connector(len(bottom) or 1, flip=True, id="flow-bottom",
                                count_getter=lambda: self._row_count("bottom-row"),
                                activity_getter=lambda: self._row_acts("bottom-row"))
                with Horizontal(id="bottom-row", classes="agent-row"):
                    for a in bottom:
                        yield AgentPanel(a)
            yield SideRail(self, "r", id="rail-r")
        yield Ticker(self, id="ticker")
        yield Footer()

    # ---- bindings ----
    def action_stop_all(self) -> None:
        self.stop_all()

    def action_clear_chat(self) -> None:
        self.chat.clear()

    def action_add_agent(self) -> None:
        self.add_agent("")

    def action_save_money(self) -> None:
        self.toggle_save_money()

    def on_mount(self) -> None:
        self.register_theme(CLAUDE_THEME)
        self.theme = "claude"
        c = self.query_one("#center", Horizontal)
        c.border_title = "✦ CENTRAL CHAT  (you — the planner)"
        self.chat = self.query_one("#chat", RichLog)
        # durable output: every agent streams to a file so a reboot/close loses nothing
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        self.run_dir = Path(__file__).resolve().parent / "fleet-runs" / stamp
        try:
            self.run_dir.mkdir(parents=True, exist_ok=True)
        except Exception:  # noqa: BLE001
            self.run_dir = Path(__file__).resolve().parent
        self._last_goal = ""
        self.say(Text("CLAUDE FLEET", style=f"bold {CRAIL}"))
        self.say(Text(f"repo: {self.repo}", style=MUTE))
        self.say(Text(f"saving all output to {self.run_dir}", style=MUTE))
        if not self.fcc:
            self.say(Text("note: FCC proxy (127.0.0.1:8082) is down — cheap/free models "
                          "won't run until it's up; FULL POWER (login) still works.", style=WARN))
        self.say(Text(f"{len(self.agents)} agents ready. Type a goal — the planner will "
                      "split it into tiered briefs and swarm them. /help for more.", style=MUTE))
        self.query_one("#prompt", Input).focus()
        # ONE timer runs the whole dashboard: it pumps worker events and ticks
        # every animated widget on its own cadence (see _clock_tick). This replaces
        # the ~10 independent per-widget timers that were flooding the compositor.
        self.set_interval(self.ANIM, self._clock_tick)

    # ---- central feed helpers ----
    def say(self, renderable) -> None:
        self.chat.write(renderable)

    def panel(self, idx: int) -> AgentPanel:
        return self.query_one(f"#panel-{idx}", AgentPanel)

    # ---- dynamic add / remove ----
    def add_agent(self, model: str = "") -> None:
        if len(self.agents) >= self.MAX_AGENTS:
            self.say(Text(f"at the {self.MAX_AGENTS}-agent limit (panels get unreadable past that).",
                          style=BAD))
            return
        idx = self._next_idx
        self._next_idx += 1
        agent = Agent(idx=idx, model=model)
        self.agents[idx] = agent
        # mount into whichever row is smaller (ties -> top)
        row_id = "top-row" if self._row_count("top-row") <= self._row_count("bottom-row") else "bottom-row"
        try:
            self.query_one(f"#{row_id}", Horizontal).mount(AgentPanel(agent))
        except Exception as ex:  # noqa: BLE001
            del self.agents[idx]
            self.say(Text(f"could not add agent: {ex}", style=BAD))
            return
        lbl, _ = tier_of_model(model)
        self.say(Text(f"+ agent {idx} added ", style=f"bold {GOOD}")
                 + Text(f"[{lbl}] {model or 'claude (login)'}", style=MUTE))
        self.log_event(f"+ agent {idx} [{lbl}]", GOOD)

    def remove_agent(self, idx: int) -> None:
        a = self.agents.get(idx)
        if not a:
            self.say(Text(f"no agent {idx}.", style=BAD))
            return
        if len(self.agents) <= 1:
            self.say(Text("keeping at least one agent.", style=BAD))
            return
        if a.proc:
            try:
                a.proc.kill()
            except Exception:  # noqa: BLE001
                pass
        try:
            p = self.panel(idx)
            self._anim = [(w, e) for (w, e) in self._anim if w is not p]  # off the clock
            p.remove()
        except Exception:  # noqa: BLE001
            pass
        del self.agents[idx]
        self.say(Text(f"- agent {idx} removed.", style=BAD))
        self.log_event(f"- agent {idx} removed", BAD)

    def toggle_save_money(self) -> None:
        self.save_money = not self.save_money
        self.fcc = fcc_up()
        self.log_event("SAVE MONEY on" if self.save_money else "FULL POWER on",
                       FREE_C if self.save_money else CRAIL)
        if self.save_money:
            self.say(Text("SAVE MONEY on: ", style=f"bold {FREE_C}")
                     + Text("the planner keeps hard tasks on your best model and drops "
                            "easy ones to cheap Haiku / free outside models.", style=MUTE))
            if not self.fcc:
                self.say(Text("…but the FCC proxy is down, so cheap/free agents will fail "
                              "until it's running. Start it, or use /fullpower.", style=WARN))
        else:
            self.say(Text("FULL POWER on: ", style=f"bold {CRAIL}")
                     + Text("every agent runs on your best login model.", style=MUTE))

    # ---- input handling ----
    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        event.input.value = ""
        if not text:
            return
        if text.startswith("/"):
            self._command(text)
            return
        if text.startswith("@"):
            head, _, rest = text[1:].partition(" ")
            if head.isdigit() and rest.strip():
                n = int(head)
                if n in self.agents:
                    self.say(Text(f"→ steering agent {n}: ", style=CRAIL) + Text(rest.strip(), style=TEXT))
                    self.log_event(f"→ steer agent {n}", CRAIL)
                    self.dispatch(n, rest.strip())
                else:
                    self.say(Text(f"no agent {n} (have {sorted(self.agents)})", style=BAD))
            else:
                self.say(Text("usage:  @<n> <task>", style=BAD))
            return
        # plain goal -> plan + swarm
        self.say(Text("you: ", style=f"bold {CRAIL}") + Text(text, style=TEXT))
        self.swarm(text)

    def _command(self, text: str) -> None:
        cmd, _, arg = text[1:].partition(" ")
        cmd = cmd.lower()
        arg = arg.strip()
        if cmd in ("quit", "exit", "q"):
            self.exit()
        elif cmd == "help":
            self.say(Text("commands:", style=f"bold {CRAIL}"))
            for line in (
                "  <goal>            planner splits it into tiered briefs & swarms them",
                "  @<n> <task>       send a task to agent n only (keeps its context)",
                "  /all <task>       send the SAME task to every agent",
                "  /add_agent [m]    add an agent (optional model id, e.g. a free one)",
                "  /remove_agent <n> remove agent n",
                "  /savemoney        toggle SAVE MONEY  (cheap/free workers)",
                "  /fullpower        force every agent onto your best login model",
                "  /planner [model]  set the planner model (blank = your login)",
                "  /repo [path]      show or switch the project folder",
                "  /models           list the model tiers & outside models",
                "  /agents           list agents and their models",
                "  /stop             stop all running agents",
                "  /quit             exit",
            ):
                self.say(Text(line, style=TEXT))
        elif cmd == "agents":
            for a in self.ordered():
                lbl, col = tier_of_model(a.model)
                self.say(Text(f"  agent {a.idx}  ", style=f"bold {col}")
                         + Text(f"[{lbl}] {a.model or 'claude (login)'}  "
                                f"[{'busy' if a.busy else 'idle'}]  ${a.total_cost:.3f}", style=TEXT))
        elif cmd == "models":
            self.say(Text("tiers:", style=f"bold {CRAIL}"))
            self.say(Text(f"  SMART  = your login (best)   CHEAP = {CHEAP_MODEL}", style=TEXT))
            self.say(Text("  FREE / outside models (via FCC proxy):", style=TEXT))
            for m in OUTSIDE_MODELS:
                self.say(Text(f"     {m}", style=FREE_C))
            self.say(Text(f"  FCC proxy {FCC_BASE}: " + ("up" if fcc_up() else "down"),
                          style=GOOD if fcc_up() else BAD))
        elif cmd in ("add_agent", "addagent", "add"):
            self.add_agent(arg)
        elif cmd in ("remove_agent", "removeagent", "rm", "remove"):
            if arg.isdigit():
                self.remove_agent(int(arg))
            else:
                self.say(Text("usage: /remove_agent <n>", style=BAD))
        elif cmd in ("savemoney", "save"):
            if not self.save_money:
                self.toggle_save_money()
            else:
                self.say(Text("already in SAVE MONEY (use /fullpower to switch back).", style=MUTE))
        elif cmd in ("fullpower", "full"):
            if self.save_money:
                self.toggle_save_money()
            else:
                self.say(Text("already at FULL POWER.", style=MUTE))
        elif cmd == "planner":
            self.planner_model = arg
            self.say(Text(f"planner model → {self.planner_model or 'claude (login)'}", style=f"bold {SMART_C}"))
        elif cmd in ("repo", "cd", "project"):
            if not arg:
                self.say(Text(f"repo: {self.repo}", style=TEXT))
            else:
                p = os.path.abspath(os.path.expanduser(arg.strip().strip('"').strip("'")))
                if os.path.isdir(p):
                    self.repo = p
                    self.say(Text(f"repo → {p}", style=f"bold {GOOD}"))
                    self.log_event(f"repo → {os.path.basename(p) or p}", CRAIL)
                else:
                    self.say(Text(f"not a folder: {p}", style=BAD))
        elif cmd == "all" and arg:
            self.say(Text(f"/all → every agent: {arg}", style=CRAIL))
            for a in self.ordered():
                self.dispatch(a.idx, arg)
        elif cmd == "stop":
            self.stop_all()
        else:
            self.say(Text(f"unknown command: /{cmd}  (try /help)", style=BAD))

    # ---- swarm: plan a goal, then dispatch one tiered subtask per agent ----
    def swarm(self, goal: str) -> None:
        n = len(self.agents)
        self._last_goal = goal
        pm = self.planner_model or "claude (login)"
        self.say(Text(f"planner ({pm}): breaking the goal into {n} tiered briefs…", style=WARN))
        self.log_event(f"▸ planning: {goal[:30]}", WARN)
        threading.Thread(target=self._split_worker, args=(goal, n), daemon=True).start()

    def _split_worker(self, goal: str, n: int) -> None:
        prompt = (
            f"You are the PLANNER and lead of a {n}-agent Claude Code fleet. Each agent runs "
            f"ALONE, in parallel, with NO shared memory, and sees ONLY its own brief.\n\n"
            f"USER GOAL:\n<<<\n{goal}\n>>>\n\n"
            f"Break the goal into at most {n} distinct, non-overlapping subtasks that together "
            f"fully accomplish it (use fewer if it genuinely can't be divided that far).\n\n"
            f"For EACH subtask write a precise, standalone brief that:\n"
            f"  - names its specific scope and the concrete steps to take,\n"
            f"  - carries enough context to act on WITHOUT seeing the other briefs,\n"
            f"  - states explicitly what NOT to do (the other agents' areas),\n"
            f"  - ends with 'Report your findings concisely.'\n\n"
            f"Also assign each subtask a TIER by how much raw intelligence it needs:\n"
            f"  'smart' = hard reasoning, architecture, synthesis, judgement calls;\n"
            f"  'cheap' = well-specified mechanical work (lookups, edits, running steps);\n"
            f"  'free'  = simple, low-stakes gathering or formatting.\n"
            f"Push work DOWN a tier whenever the result would still be good — most subtasks "
            f"should be 'cheap' or 'free', with only the genuinely hard ones 'smart'.\n\n"
            f"Output ONLY a JSON array. Each element is an object "
            f'{{"task": "<the full brief>", "tier": "smart|cheap|free"}}. '
            f"No markdown, no commentary."
        )
        args = [claude_exe(), "-p", prompt, "--output-format", "json",
                "--dangerously-skip-permissions"]
        if self.planner_model:
            args += ["--model", self.planner_model]
        items: list[dict] = []
        try:
            res = subprocess.run(args, cwd=self.repo, env=child_env(self.planner_model),
                                 capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=240)
            obj = json.loads(res.stdout or "null")
            raw = _result_text(obj)
            s, e = raw.find("["), raw.rfind("]")
            if s != -1 and e != -1:
                parsed = json.loads(raw[s:e + 1])
                for el in parsed:
                    if isinstance(el, dict) and str(el.get("task", "")).strip():
                        tier = str(el.get("tier", TIER_CHEAP)).lower()
                        items.append({"task": str(el["task"]).strip(),
                                      "tier": tier if tier in TIERS else TIER_CHEAP})
                    elif isinstance(el, str) and el.strip():
                        items.append({"task": el.strip(), "tier": TIER_CHEAP})
        except Exception as ex:  # noqa: BLE001
            self._q.put(("say", Text(f"planner failed ({ex}); sending the whole goal to agent 1",
                                     style=BAD)))
        if not items:
            items = [{"task": goal, "tier": TIER_SMART}]
        self._q.put(("plan", items))

    # ---- dispatch a task to one agent (spawns a streaming claude process) ----
    def dispatch(self, idx: int, task: str) -> None:
        a = self.agents.get(idx)
        if not a:
            return
        if a.busy and a.proc:
            try:
                a.proc.kill()
            except Exception:  # noqa: BLE001
                pass
        a.busy = True
        a.start_time = time.time()
        p = self.panel(idx)
        p.feed_reset()
        p.set_status("working")
        p.add(f"bold {CRAIL}", f"▸ {task}")
        a.thread = threading.Thread(target=self._agent_worker, args=(a, task), daemon=True)
        a.thread.start()

    def _agent_worker(self, a: Agent, task: str) -> None:
        exe = claude_exe()
        args = [exe, "-p", task, "--output-format", "stream-json", "--verbose",
                "--include-partial-messages", "--dangerously-skip-permissions"]
        if a.started and a.session_id:
            args += ["--resume", a.session_id]
        elif a.session_id:
            args += ["--session-id", a.session_id]
        else:
            a.session_id = str(uuid.uuid4())
            args += ["--session-id", a.session_id]
        if a.model:
            args += ["--model", a.model]

        env = child_env(a.model)

        try:
            proc = subprocess.Popen(
                args, cwd=self.repo, env=env, text=True, bufsize=1,
                encoding="utf-8", errors="replace",
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as ex:  # noqa: BLE001
            self._q.put(("status", (a.idx, "error")))
            self._q.put(("line", (a.idx, BAD, f"failed to start: {ex}")))
            self._q.put(("done", (a.idx, False, "spawn error", 0.0)))
            return
        a.proc = proc
        a.started = True
        got_partial = False
        seen_tools: set[str] = set()
        summary = ""

        # durable write-through: everything this agent produces goes to disk live
        out = None
        try:
            out = open(self.run_dir / f"agent{a.idx}.md", "a", encoding="utf-8")
            out.write(f"\n\n{'='*70}\n# agent {a.idx} · {a.model or 'claude (login)'} · "
                      f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n\n**Task:** {task}\n\n")
            out.flush()
        except Exception:  # noqa: BLE001
            out = None

        def wf(s: str) -> None:
            if out:
                try:
                    out.write(s)
                    out.flush()
                except Exception:  # noqa: BLE001
                    pass

        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                o = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            t = o.get("type")
            if o.get("session_id"):
                a.session_id = o["session_id"]
            if t == "stream_event":
                ev = o.get("event", {})
                if ev.get("type") == "content_block_delta":
                    d = ev.get("delta", {})
                    if d.get("type") == "text_delta" and d.get("text"):
                        got_partial = True
                        self._q.put(("stream", (a.idx, d["text"])))
                        wf(d["text"])
                elif ev.get("type") == "content_block_start":
                    cb = ev.get("content_block", {})
                    if cb.get("type") == "tool_use" and cb.get("name"):
                        seen_tools.add(cb.get("id", cb["name"]))
                        self._q.put(("line", (a.idx, WARN, f"  ⚙ {cb['name']}")))
                        wf(f"\n\n`⚙ {cb['name']}`\n\n")
            elif t == "assistant":
                for blk in o.get("message", {}).get("content", []):
                    if blk.get("type") == "text" and not got_partial and blk.get("text"):
                        self._q.put(("line", (a.idx, TEXT, blk["text"].strip())))
                        wf(blk["text"])
                    elif blk.get("type") == "tool_use":
                        key = blk.get("id", blk.get("name", ""))
                        if key not in seen_tools and blk.get("name"):
                            seen_tools.add(key)
                            self._q.put(("line", (a.idx, WARN, f"  ⚙ {blk['name']}")))
                            wf(f"\n\n`⚙ {blk['name']}`\n\n")
            elif t == "result":
                summary = (o.get("result") or "").strip()
                is_err = bool(o.get("is_error")) and not summary
                cost = float(o.get("total_cost_usd") or 0.0)
                wf(f"\n\n---\n\n## Result\n\n{summary}\n")
                if out:
                    out.close()
                self._q.put(("done", (a.idx, not is_err, summary, cost)))
                a.busy = False
                a.proc = None
                return
        # stream ended with no explicit result
        wf("\n\n---\n_(stream ended without a result — may have been interrupted)_\n")
        if out:
            out.close()
        a.busy = False
        a.proc = None
        self._q.put(("done", (a.idx, True, summary, 0.0)))

    def stop_all(self) -> None:
        for a in self.agents.values():
            if a.proc:
                try:
                    a.proc.kill()
                except Exception:  # noqa: BLE001
                    pass
            a.busy = False
            a.proc = None
            if a.start_time:
                a.last_elapsed = time.time() - a.start_time
            try:
                self.panel(a.idx).set_status("idle")
            except Exception:  # noqa: BLE001
                pass
        self.say(Text("stopped all agents.", style=BAD))
        self.log_event("■ stopped all agents", BAD)

    # ---- pump events from worker threads onto the UI thread ----
    def _drain(self) -> None:
        try:
            while True:
                kind, payload = self._q.get_nowait()
                if kind == "say":
                    self.say(payload)
                elif kind == "plan":
                    items = payload
                    agents = self.ordered()
                    self.say(Text(f"planner: {len(items)} brief(s) "
                                  f"→ {len(agents)} agent(s)" , style=f"bold {CRAIL}"))
                    for i, it in enumerate(items, 1):
                        lbl, col = tier_of_model(model_for_tier(it["tier"], self.save_money))
                        self.say(Text(f"   {i}. ", style=MUTE)
                                 + Text(f"[{it['tier'].upper()}→{lbl}] ", style=f"bold {col}")
                                 + Text(it["task"][:200], style=TEXT))
                    try:
                        body = (f"# Fleet run — {datetime.datetime.now():%Y-%m-%d %H:%M}\n\n"
                                f"## Goal\n{self._last_goal}\n\n"
                                f"## Mode\n{'SAVE MONEY' if self.save_money else 'FULL POWER'}; "
                                f"planner={self.planner_model or 'login'}\n\n## Plan\n"
                                + "\n".join(f"{i}. [{it['tier']}] {it['task']}"
                                            for i, it in enumerate(items, 1)) + "\n")
                        (self.run_dir / "run.md").write_text(body, encoding="utf-8")
                    except Exception:  # noqa: BLE001
                        pass
                    if len(items) > len(agents):
                        self.say(Text(f"(plan has {len(items)} tasks but only {len(agents)} agents — "
                                      f"first {len(agents)} dispatched; /add_agent for more)", style=WARN))
                    self.log_event(f"⇶ dispatched {min(len(items), len(agents))} tasks", CRAIL)
                    for a, it in zip(agents, items):
                        a.model = model_for_tier(it["tier"], self.save_money)
                        self.dispatch(a.idx, it["task"])
                elif kind == "status":
                    idx, st = payload
                    self.panel(idx).set_status(st)
                elif kind == "line":
                    idx, style, text = payload
                    self.panel(idx).add(style, text)
                elif kind == "stream":
                    idx, chunk = payload
                    self.panel(idx).add_stream(chunk)
                elif kind == "done":
                    idx, ok, summary, cost = payload
                    a = self.agents.get(idx)
                    if a:
                        if a.start_time:
                            a.last_elapsed = time.time() - a.start_time
                        a.total_cost += cost
                    try:
                        self.panel(idx).set_status("done" if ok else "error")
                    except Exception:  # noqa: BLE001
                        pass
                    tag = "done" if ok else "error"
                    style = GOOD if ok else BAD
                    extra = f": {summary[:160]}" if summary else ""
                    costtag = f"  (${cost:.3f})" if cost else ""
                    self.say(Text(f"agent {idx} {tag}", style=f"bold {style}")
                             + Text(extra, style=MUTE) + Text(costtag, style=GOOD))
                    self.log_event(f"{'✓' if ok else '✕'} agent {idx} {tag}{costtag}", style)
        except queue.Empty:
            pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="",
                    help="project folder the agents work in (default: current directory)")
    ap.add_argument("--agents", type=int, default=4)
    ap.add_argument("--models", default="",
                    help="comma-separated model per agent; blank entry = real login")
    ap.add_argument("--planner", default="",
                    help="model for the planner (blank = your login / best)")
    ap.add_argument("--save", action="store_true", help="start in SAVE MONEY mode")
    a = ap.parse_args()
    # make sure truecolor is used so the Claude orange renders, not a flat fallback
    os.environ.pop("NO_COLOR", None)
    os.environ["COLORTERM"] = "truecolor"
    models = [m.strip() for m in a.models.split(",")] if a.models else []
    n = max(1, min(a.agents, FleetApp.MAX_AGENTS))
    repo = os.path.abspath(os.path.expanduser(a.repo.strip() or os.getcwd()))
    if not os.path.isdir(repo):
        print(f"repo not found: {repo!r}; using the current directory instead")
        repo = os.getcwd()
    FleetApp(repo=repo, n_agents=n, models=models,
             planner=a.planner.strip(), save_money=a.save).run()


if __name__ == "__main__":
    main()
