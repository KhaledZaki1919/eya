"""What the agent does: pointer, keyboard, clipboard, opening things."""

from __future__ import annotations

import asyncio
import base64
import math
import time
from io import BytesIO

from ..act.backend import make_input_backend
from ..act.executor import Executor
from ..act.mapping import Mapping
from ..capture.displays import cursor_position
from ..commands import COORD_VERBS, Command
from ..types import Frame
from .apps import Apps, belongs
from .win import ClickThrough, Front, describe

# Seconds per 1,000 px of travel for pointer speed 1..5 (5: jumps).
PACE = {1: 1.4, 2: 0.8, 3: 0.45, 4: 0.2, 5: 0.0}
MAX_TRAVEL_S = 1.6


class StopFlag:
    """The executor's stop check for one session. Set from any thread."""

    stopped = False


def first_point(cmd: Command) -> tuple[int, int] | None:
    a = cmd.args
    x, y = a.get("x", a.get("x1")), a.get("y", a.get("y1"))
    return (x, y) if cmd.verb in COORD_VERBS and x is not None and y is not None else None


def travel(start, end, speed: int, tick_s: float = 0.012) -> list[tuple[float, float]]:
    """Points on the way from start to end, easing out; the end not included."""
    distance = math.dist(start, end)
    seconds = min(MAX_TRAVEL_S, PACE[speed] * distance / 1000)
    steps = int(seconds / tick_s)
    out = []
    for i in range(1, steps):
        t = 1 - (1 - i / steps) ** 3
        out.append((start[0] + (end[0] - start[0]) * t, start[1] + (end[1] - start[1]) * t))
    return out


# Between letters. With this app's keyboard hook running, Windows 11 Notepad lost
# letters in 7 of 28 texts at the usual 15 ms and in none of 34 at 30 ms.
TYPE_GAP_S = 0.03


class Hands:
    """Runs one command at a time on a worker thread."""

    def __init__(self, clock, live: bool, speed: int, apps: Apps, front: Front, shield: ClickThrough, backend=None):
        self.live, self.speed, self.apps, self.front, self.shield = live, speed, apps, front, shield
        self.stop = StopFlag()
        self.opened: dict[int, str] = {}  # window -> the name it was opened by
        self.arrived = True  # the last open() is known to have reached the front
        self.user_events = 0  # bumped by the engine when the user takes over
        self.backend = backend or make_input_backend(live)
        self.executor = Executor(self.backend, clock, self.stop, live=live)
        self.executor.user_event_count = lambda: self.user_events

    def _glide(self, cmd: Command, frame: Frame) -> None:
        point = first_point(cmd)
        if not self.live or point is None or not hasattr(self.backend, "_move_inputs"):
            return
        end = Mapping.for_frame(frame).to_global(*point)
        for x, y in travel(cursor_position(), end, self.speed):
            if self.stop.stopped:
                return
            self.backend._dispatch(self.backend._move_inputs(x, y))
            time.sleep(0.012)

    def run(self, cmd: Command, frame: Frame, image: dict | None = None) -> tuple[str | None, dict]:
        """(error, observed)."""
        if self.stop.stopped:
            return "stopped", {}
        if cmd.verb == "open":
            if not self.live:
                return None, {"via": "dry-run"}
            before = self.front.hwnd()
            error, kind, name = self.apps.open(cmd.args["text"])
            # What is typed next belongs in the new window: wait for it.
            # A Store app first shows a frame that drops keys, so it has to
            # stay in front for a moment.
            seen, since = before, time.monotonic()
            end = since + (6 if self.apps.launched and not error else 0)
            while (now := time.monotonic()) < end and not self.stop.stopped:
                hwnd = self.front.hwnd()
                if hwnd != seen:
                    seen, since = hwnd, now
                elif hwnd != before and now - since > 0.7:
                    break
                time.sleep(0.05)
            # Only a window that says it is that app may carry its name: the
            # brain trusts the name to decide what the keys would go to.
            hwnd = self.front.hwnd()
            self.arrived = not error and bool(hwnd) and hwnd != before
            if not error and kind == "app":
                self.arrived = bool(hwnd) and belongs(describe(hwnd), name)
                if self.arrived:
                    self.opened[hwnd] = name
            return error, {} if error else {"via": "noop", "open": kind, "opened_app": name[:200]}
        if cmd.verb == "copy":
            if not self.live:
                return None, {"via": "dry-run"}
            return copy_picture(image), {"via": "noop"}
        if self.live and cmd.verb in ("type", "press", "hold") and not self.front.restore():
            return "no_target_app", {}
        if self.live and cmd.verb == "type":
            # The longest line still ends before the brain stops waiting (30 s).
            self.backend.type_gap_s = min(TYPE_GAP_S, 26 / max(1, len(cmd.args["text"])))
        with self.shield:
            self._glide(cmd, frame)
            res = asyncio.run(self.executor.execute(cmd, frame))
        return res.error, {"via": "hid-events" if self.live else "dry-run"}

    def release(self) -> list[str]:
        """Let go of every key and button still down; their names."""
        held = [e.key or "mouse" for e in self.executor.release_all() if e.kind in ("key_up", "mouse_up")]
        return held

    def held(self) -> list[str]:
        h = self.executor.held
        return [*h.keys, *(["mouse"] if h.button else [])]


def copy_picture(image: dict | None) -> str | None:
    if not image:
        return "bad_command: no picture"
    import win32clipboard as clip
    from PIL import Image

    try:
        with Image.open(BytesIO(base64.b64decode(image["png"]))) as im:
            buf = BytesIO()
            im.convert("RGB").save(buf, "BMP")
        clip.OpenClipboard()
        try:
            clip.EmptyClipboard()
            clip.SetClipboardData(clip.CF_DIB, buf.getvalue()[14:])
        finally:
            clip.CloseClipboard()
    except Exception as exc:
        return f"copy failed: {type(exc).__name__}"
    return None
