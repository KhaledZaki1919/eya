"""One voice session: the brain, and the Windows client it talks to.

The brain is the one `freefall serve` runs (server/session.py) with its safety
gate unchanged. It runs in this process and the two sides talk through an
in-memory pipe in the documented protocol (protocol/README.md), so no port is
opened and no other program can reach a session.

Threads: the engine's asyncio loop, one for UI Automation, one for input, plus
the capture, microphone and input-hook threads, which only post to the loop.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from types import SimpleNamespace
from typing import Any, Callable

from ..act.interrupt import ESC_KEYCODE, UserInputMonitor
from ..act.mapping import Mapping
from ..audio.utterance import clean_transcript, is_stop
from ..brain.loop import CHAT_APPS
from ..capture.capturer import Capturer
from ..capture.displays import cursor_position, display_at, list_displays, pick_display
from ..capture.gate import ChangeGate
from ..clock import SessionClock
from ..commands import COORD_VERBS, GUIDE_VERBS, MUTATING, Command, parse_line
from ..config import Config
from ..draw import ALL_DRAW_VERBS
from ..providers import chatgpt
from ..redact import redact
from ..safety.gate import SafetyGate, always_ask_target, presses_focus
from ..safety.killswitch import KillSwitch
from ..server import OWNER_APP_ROLE, Hub, owner_proof
from ..server.dispatch import FOCUS_REPORT_LAG_S
from ..server.session import HEADER
from ..types import Frame
from . import words
from .apps import Apps
from .board import Board
from .board import path as board_path
from .ears import Mic, Speaker, level
from .eyes import PRESSABLE, TEXT_FIELDS, Reader, VaultMaskedScreen
from .hands import Hands
from .online import Online, OnlineVoice
from .plan import PlanProvider
from .quick import QuickFirst, click_line, follows_on, steps
from .store import Settings
from .talk import Phrases, Voice
from .wake import Ear, Standby, after_name, chime
from .win import ClickThrough, Front, describe

MARKS = re.compile(r"^\s*#{1,6}\s+|\*\*|`", re.M)


def plain(text: str) -> str:
    """A written answer without its Markdown marks, which a note would show."""
    return MARKS.sub("", text).strip()


DRAWS = ALL_DRAW_VERBS | {"point_at"}
SCREEN = re.compile(r"screen (\d)$", re.I)  # open "screen 2": look at that display
SCREEN_LINE = re.compile(r'open "screen \d"$')
LONG_REPLY = 70  # a longer one does not fit the bar
CONFIRM_S = 25  # a question this client asks itself; the brain waits 30 s for the line
UNREAD_CONFIRM_S = 20  # the same after two slow reads of the control
MOVES_FOR_TAKEOVER = 6  # untagged mouse moves within MOVE_WINDOW_S
MOVE_WINDOW_S = 0.4
ANSWER_GRACE_S = 1.5  # the hand still moving after a click on Allow is not a takeover
MODIFIER_VKS = {0x10, 0x11, 0x12, 0x5B, 0x5C, *range(0xA0, 0xA6)}


class PilotConfig(Config):
    """The brain's settings with the key held in memory: it is never put in
    the environment, where every app the agent opens would inherit it."""

    pilot_key = ""

    def api_key(self, vendor: str) -> str | None:
        return (self.pilot_key or None) if vendor == "openai" else None

    def api_key_source(self, vendor: str) -> str | None:
        return "Windows Credential Manager" if self.api_key(vendor) else None


def make_config(s: Settings, key: str) -> PilotConfig:
    if s.brain == "plus":
        # No key at all: the plan plans, and the gate's offline rules judge.
        cfg = PilotConfig(provider="chatgpt:", decider="local", grounder="", live_provider="", stt="off", fps=6.0)
        persona = words.plan_persona(s.name, s.dialect, s.speak)
        cfg.chatgpt_provider = lambda model: PlanProvider(model or s.plan_model, persona)
        return cfg
    helper = f"openai:{s.helper_model}"
    cfg = PilotConfig(
        provider=helper,
        decider=helper,
        grounder=helper,
        live_provider=f"openai-realtime:{s.model}",
        live_voice=s.voice,
        live_instructions=words.instructions(s.name, s.dialect, s.speak),
        stt="off",
        fps=6.0,
    )
    cfg.pilot_key = key
    return cfg


class Pipe:
    """The brain's end looks like a websockets connection; the client's end is
    `put` and `inbox`."""

    CLOSED = object()
    STOPPED = object()  # in the inbox after everything the brain sent before it had stopped

    def __init__(self) -> None:
        self.stopping = False  # the brain is dealing with a stop
        self.request = SimpleNamespace(path="/v1/session")
        self.to_brain: asyncio.Queue = asyncio.Queue()
        self.inbox: asyncio.Queue = asyncio.Queue()

    # brain side
    async def send(self, msg) -> None:
        self.inbox.put_nowait(msg)

    async def recv(self):
        return await self.to_brain.get()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.inbox.put_nowait(self.CLOSED)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.stopping:  # it asks for the next message when it is done with the last
            self.stopping = False
            self.inbox.put_nowait(self.STOPPED)
        msg = await self.to_brain.get()
        if msg is self.CLOSED:
            raise StopAsyncIteration
        self.stopping = isinstance(msg, str) and msg.startswith('{"type": "computer.input.nack"')
        return msg

    # client side
    def put(self, msg) -> None:
        self.to_brain.put_nowait(msg)

    def hang_up(self) -> None:
        self.to_brain.put_nowait(self.CLOSED)


class Takeover:
    """Decides when the user's own input means "let me". One stray mouse
    event is not enough; a click, a key or a deliberate move is."""

    def __init__(self) -> None:
        self.moves: list[float] = []

    def event(self, kind: str, keycode: int | None, now: float) -> bool:
        if kind in ("mouse_move", "mouse_drag"):
            self.moves = [t for t in self.moves if now - t <= MOVE_WINDOW_S] + [now]
            return len(self.moves) >= MOVES_FOR_TAKEOVER
        if kind.endswith("_up"):
            return False
        if kind == "key_down":
            return keycode not in MODIFIER_VKS and keycode != ESC_KEYCODE
        return True


class Session:
    """From Start to End. `notify(kind, **data)` reaches the interface; it is
    called on the loop's thread."""

    def __init__(self, settings: Settings, key: str, notify: Callable, apps: Apps, shield: ClickThrough, **parts):
        self.settings, self.notify, self.apps, self.shield = settings, notify, apps, shield
        self.cfg = parts.get("cfg") or make_config(settings, key)
        self.live_provider = parts.get("live_provider") or self.cfg.live_provider
        self.parts = parts  # tests replace the screen, reader, hands, audio and hooks
        self.clock = SessionClock()
        self.front: Front = parts.get("front") or Front()
        self.pipe = Pipe()
        self.token = secrets.token_hex(32)
        self.hub = Hub(self.cfg, owner_token=self.token)
        self.display = parts.get("display") or pick_display(0)
        self.displays = parts.get("displays") or (
            [self.display] if parts.get("display") else list_displays() or [self.display]
        )
        self.pinned: int | None = None  # a screen asked for; else the one with the app in front
        self.full: OrderedDict = OrderedDict()  # the last pictures at full size, by frame
        self.cfg.zoom = self._zoom
        self.board = parts.get("board") or Board()
        self.held: list[str] = []  # lines waiting for the focused field to be known (quick.py)
        self.checking: list[str] | None = None  # the instant lines that just ran
        self.fallback = False  # an instant request failed before anything was done: ask the model
        self.acts = self.acts_before = 0  # actions that ran and did not fail
        self.stops = 0  # stops the brain has not finished yet: what it sends meanwhile is dropped
        self.lost = False  # the text of the last line did not reach the field
        self.blocked = False  # another program swallowed the keys of the last line
        self.typed = False  # text went into a field, not a search field, since the last click
        self.typing_in = ""  # the role of the field the running line types into
        self.pointer_at: tuple[float, float] | None = None  # where the last line left the pointer
        self.live_input = settings.mode == "drive"
        self.hands: Hands = parts.get("hands") or Hands(
            self.clock, self.live_input, settings.pointer_speed, apps, self.front, shield
        )
        self.reader = parts.get("reader") or Reader()
        self.uia = ThreadPoolExecutor(1, "pilot-uia")
        self.input = ThreadPoolExecutor(1, "pilot-input")
        self.frames: OrderedDict[int, Frame] = OrderedDict()
        self.first_frame = asyncio.Event()
        self.commands: asyncio.Queue = asyncio.Queue()
        self.running: Command | None = None
        self.last_cmd = "c_000000000000"
        self.takeover = Takeover()
        self.taken_at = 0.0
        self.answered_at = 0.0
        self.confirms: dict[str, asyncio.Future] = {}
        self.confirm_info: dict[str, tuple[float, bool]] = {}  # shown at, voice may answer
        self.speech_at = 0.0
        self.muted = False
        self.called = bool(parts.get("called"))  # by name: what was said meanwhile is kept
        self.opening: list[bytes] = []
        self.plus = settings.brain == "plus"
        self.ear: Ear = parts.get("ear") or Ear()
        self.words = ThreadPoolExecutor(1, "pilot-words")
        self.phrases = Phrases(self._speech_began, self._phrase)
        self.voice: Voice | None = None
        # Edge's speech, when chosen; the session listens through it once what
        # was said with the name has been read here.
        self.online: Online | None = parts.get("online") if self.plus else None
        self.via_online = self.online is not None and settings.hearing == "online"
        self.handed = not self.called  # nothing left over from the standby microphone
        self.mid_speech = False
        self.asleep = False  # the request was heard: nothing but the name counts now
        self.sleeper: Standby | None = None  # listens for the name, on this computer
        self.awake_at = time.monotonic()
        self.noted: list[str] = []  # the answer to the current request, as on its note
        self.quick: tuple[str, list[str]] | None = None
        self.first_words = self.called
        self.last_reply = self.current_text = ""
        self.task_said = self.task_ran = False
        self.mic = self.speaker = self.monitor = self.capturer = None
        self.kill = KillSwitch()
        self.active_at = time.monotonic()
        self.live_since: float | None = None
        self.live_on = asyncio.Event()
        self.spent = 0.0
        self.seen_errors = 0
        self.uia_busy = False
        self.done = asyncio.Event()
        self.reason = "ended_user"
        self.tasks: list[asyncio.Task] = []
        self.loop = asyncio.get_running_loop()

    # ------------------------------------------------------------ life cycle
    @property
    def brain(self):
        """The brain's side of this session (server/session.py), once created."""
        return next(iter(self.hub.sessions), None)

    def tell(self, kind: str, **data: Any) -> None:
        self.pipe.put(json.dumps({"type": kind, "data": data}, allow_nan=False))

    def end(self, reason: str = "ended_user", why: str = "") -> None:
        if not self.done.is_set():
            self.reason, self.why = reason, why
            self.hands.stop.stopped = True
            self.done.set()

    async def run(self) -> None:
        self.why = ""
        try:
            await self._start()
            await self.done.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.why = redact(f"{type(exc).__name__}: {exc}")[:200]
            self.reason = words.error_key(self.why)
        finally:
            await self._close()
            self.notify("ended", reason=self.reason, why=self.why)

    def _spawn(self, coro) -> None:
        async def guarded():
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.end("err_other", redact(f"{type(exc).__name__}: {exc}")[:200])

        self.tasks.append(asyncio.create_task(guarded()))

    async def _start(self) -> None:
        self.notify("state", state="starting")
        self._start_hooks()
        if self.done.is_set():
            return
        self._spawn(self.hub.websocket(self.pipe))
        nonce = secrets.token_hex(24)
        screens = sorted(self.displays, key=lambda d: d.display_id != self.display.display_id)
        infos = [
            dict(id=d.display_id, width_pt=d.width_pt, height_pt=d.height_pt, scale=1, origin=[d.x, d.y])
            for d in screens
        ]
        self.tell(
            "session.create",
            client="Freefall Voice/0.1",
            displays=infos,
            modes=["dry-run", "drive", "guide"],
            mode=self.settings.mode,
            input_backend="sendinput" if self.live_input else "dry-run",
            capabilities=["ax.query", "live", "draw"] + ["voice.out"] * self.settings.speak,
            drive_consent=self.settings.consent,
            capture="screen",
            confirmations=True,
            platform="windows",
            owner_nonce=nonce,
            owner_proof=owner_proof(self.token, OWNER_APP_ROLE, nonce),
        )
        self._spawn(self._receive())
        self._spawn(self._work())
        self._spawn(self._report())
        self._start_capture()
        try:
            async with asyncio.timeout(6):
                await self.first_frame.wait()
        except TimeoutError:
            self.end("err_screen", self.capturer.last_error or "")
            return
        if self.plus:
            plan_provider = self.cfg.chatgpt_provider
            self.cfg.chatgpt_provider = lambda model: QuickFirst(
                plan_provider(model),
                self._take_quick,
                self._check_quick,
                self._settle,
                self.held,
                lambda: self.acts,
                self.live_input,
            )
            # Any text here also lets the brain keep earlier requests in mind.
            about = "The user talks or types to Freefall."
            if len(self.displays) > 1:
                about += (
                    f" This computer has {len(self.displays)} screens; you see the one with the app in front. "
                    'To look at another one write open "screen 1" or open "screen 2".'
                )
            self.tell("memory.set", text=about)
            self._live_state({"on": True})
            self._spawn(self._warm_plan())
        else:
            self.tell("live.start", provider=self.live_provider, speak=self.settings.speak)
        self._start_audio()
        self._spawn(self._watch())

    async def _close(self) -> None:
        self.hands.stop.stopped = True
        for f in self.confirms.values():
            if not f.done():
                f.set_result(False)
        self.words.shutdown(wait=False, cancel_futures=True)
        if self.online is not None:
            self.online.on_event = lambda e: None
            self.online.stop()
        for part in (self.sleeper, self.mic, self.voice, self.speaker):
            if part is not None:
                with suppress(Exception):
                    await asyncio.to_thread(part.close)
        if self.capturer is not None:
            await asyncio.to_thread(self.capturer.stop)
        self.pipe.hang_up()
        with suppress(TimeoutError):  # the brain closes its model connection
            async with asyncio.timeout(4):
                while self.brain is not None:
                    await asyncio.sleep(0.05)
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        # After the input thread has finished its line: nothing stays pressed.
        await asyncio.to_thread(self.input.shutdown, True)
        self.hands.release()
        self.uia.shutdown(wait=False, cancel_futures=True)
        if self.monitor is not None:
            await asyncio.to_thread(self.monitor.stop)

    # ----------------------------------------------------------------- inputs
    def _start_hooks(self) -> None:
        make = self.parts.get("monitor", UserInputMonitor)
        if make is None:
            return
        post = self.loop.call_soon_threadsafe

        def on_input(kind, keycode, at):
            with suppress(RuntimeError):  # the loop is gone
                post(self.user_input, kind, keycode)

        def on_kill():
            self.hands.stop.stopped = True  # at once, on the hook's own thread
            with suppress(RuntimeError):
                post(self.escape)

        self.monitor = make(self.kill, on_user_input=on_input, on_kill=on_kill).start()
        if self.monitor.error and self.live_input:
            self.end("err_hooks", self.monitor.error)

    def _start_capture(self) -> None:
        post = self.loop.call_soon_threadsafe
        screen = self.parts.get("screen") or VaultMaskedScreen()

        def on_frame(frame):
            full = getattr(screen, "full", None)
            with suppress(RuntimeError):
                post(self.send_frame, frame, full)

        def lost():
            with suppress(RuntimeError):
                post(self.end, "err_screen")

        self.capturer = Capturer(
            screen,
            self.display,
            self.clock,
            fps=self.cfg.fps,
            max_edge=self.cfg.max_edge,
            jpeg_quality=self.cfg.jpeg_quality,
            gate=ChangeGate(self.cfg.change_threshold, self.cfg.heartbeat_s),
            on_frame=on_frame,
            on_capture_lost=lost,
        ).start()

    def _screen_in_use(self):
        """The display asked for, else the one holding the window in front."""
        if self.pinned is not None:
            return next((d for d in self.displays if d.display_id == self.pinned), None)
        return self._front_screen()

    def _front_screen(self):
        hwnd = self.front.hwnd()
        if not hwnd:
            return None
        left, top, right, bottom = describe(hwnd).rect
        return display_at((left + right) / 2, (top + bottom) / 2, self.displays)

    def follow(self) -> None:
        """Show the brain the screen the work is on. Never in mid-action."""
        if self.running is not None or self.hands.held() or len(self.displays) < 2:
            return
        d = self._screen_in_use()
        if d is not None and d.display_id != self.display.display_id:
            self.display = d
            if self.capturer is not None:
                self.capturer.gate.last_kept_t = None  # its first picture always goes out
                self.capturer.display = d

    def look_at(self, number: int) -> bool:
        """Screen 1, 2, ... as Windows numbers them."""
        if not any(d.display_id == number for d in self.displays):
            return False
        self.pinned = number
        self.follow()
        return True

    def _place(self, frame: Frame | None = None) -> dict:
        """Where a frame's pixels are, for the marks drawn over the screen."""
        d = (frame.display if frame is not None else None) or self.display
        return {"screen": d.display_id, "rect": (int(d.x), int(d.y), int(d.width_pt), int(d.height_pt))}

    def _zoom(self, frame: Frame, box: tuple[int, int, int, int]):
        """The part of a frame an `inspect` line asks for, at full size."""
        full = self.full.get(frame.seq)
        if full is None:
            return None
        sx, sy = full.width / frame.width, full.height / frame.height
        return full.crop((int(box[0] * sx), int(box[1] * sy), int(box[2] * sx), int(box[3] * sy)))

    def send_frame(self, f: Frame, full=None) -> None:
        self.frames[f.seq] = f
        if full is not None:
            self.full[f.seq] = full
            while len(self.full) > 4:  # several megabytes each
                self.full.popitem(last=False)
        while len(self.frames) > 40:
            self.frames.popitem(last=False)
        self.pipe.put(HEADER.pack(1, self.clock.now(), f.seq) + f.jpeg)
        self.tell(
            "media.frame.meta",
            seq=f.seq,
            width=f.width,
            height=f.height,
            display=(f.display or self.display).display_id,
            scale=1,
            changed_rect=[],
            captured=f.t,
        )
        self.first_frame.set()

    def _start_audio(self) -> None:
        make_mic, make_speaker = self.parts.get("mic", Mic), self.parts.get("speaker", Speaker)
        post = self.loop.call_soon_threadsafe

        def on_chunk(pcm):
            with suppress(RuntimeError):
                post(self.hear, pcm)

        if self.online is not None:

            def from_page(e):
                with suppress(RuntimeError):
                    post(self._online_event, e)

            self.online.on_event = from_page
        if self.settings.chat == "type":
            self.notify("state", state="typing")
            return
        if self.settings.speak and self.online is not None and self.settings.plan_voice != "windows":
            self.voice = OnlineVoice(self.online, self.settings.plan_voice)
        elif self.settings.speak and make_speaker is not None:
            try:
                self.speaker = make_speaker()
                if self.plus:
                    make_voice = self.parts.get("voice", Voice)
                    self.voice = make_voice(self.speaker.play, lambda: self.notify("notice", key="voice_missing"))
            except Exception:
                self.notify("notice", key="err_speaker")
        if make_mic is not None:
            try:
                self.mic = make_mic(on_chunk)
                standby = self.parts.get("standby")
                if standby is not None and standby.only_name:
                    self.first_words = False
                    self._greet(0)
                    self._hand_to_online()
                elif not self.called:
                    self._hand_to_online()
            except Exception:
                self.muted = True
                self.notify("muted", on=True)
                self.notify("notice", key="err_mic")

    def hear(self, pcm: bytes) -> None:
        """One 40 ms microphone chunk. Only while Live is connected does it go
        anywhere; muted, or while the speaker would echo, silence goes instead
        so the model still notices that the user stopped talking."""
        if not self.live_on.is_set():
            if self.called and not self.muted:
                self.opening.append(pcm)
                del self.opening[:-450]  # 18 s; the brain queues 500 chunks
            return
        if self.asleep:
            if self.sleeper is not None and not self.muted:
                self.sleeper.feed(pcm)
            return
        talking = (self.speaker is not None and self.speaker.playing) or (self.voice is not None and self.voice.busy)
        echo = talking and not self.settings.headphones
        if self.muted or echo:
            pcm = bytes(len(pcm))
        self.notify("level", value=level(pcm))
        if self.plus:
            if not (self.via_online and self.handed):  # Edge has its own microphone
                self.phrases.feed(pcm)
            return
        self.pipe.put(HEADER.pack(2, self.clock.now(), 0) + pcm)

    # ------------------------------------------------- one request, then only the name
    def _doze(self) -> None:
        """A request was heard. Until the name is called, or the microphone
        button pressed, nothing that is said reaches it: Edge stops, and the
        sound is only searched for the name, on this computer."""
        if not self.plus or not self.settings.mic_once or self.mic is None or self.asleep or self.muted:
            return
        self.asleep, self.handed, self.mid_speech = True, True, False
        self.phrases = Phrases(self._speech_began, self._phrase)
        if self.via_online:
            self.online.stop()
        if self.settings.wake:
            post = self.loop.call_soon_threadsafe

            def tell(fn, *args):
                with suppress(RuntimeError):  # the session is gone
                    post(fn, *args)

            make = self.parts.get("sleeper", Standby)
            no_mic = type("NoMic", (), {"close": lambda self: None})
            sleeper = make(
                self.settings.name,
                lambda: tell(self._called),
                lambda why: tell(self._deaf),
                self.ear,
                mic=lambda feed: no_mic(),  # hear() feeds it
            )
            self.sleeper = sleeper
        self.notify("ear", asleep=True, by_name=self.sleeper is not None)

    def _deaf(self) -> None:
        """Listening for the name failed: the button still works."""
        self.sleeper = None
        self.notify("ear", asleep=self.asleep, by_name=False)
        self.notify("notice", key="err_wake")

    def _called(self) -> None:
        """The name was heard, perhaps with the request in the same breath."""
        sleeper = self.sleeper
        if sleeper is None or not getattr(sleeper, "woke", True) or self.done.is_set() or not self.asleep:
            return
        only_name = sleeper.only_name
        self._wake(online=only_name)
        if not only_name:
            self.handed = False  # what is being said is read here to its end
            sleeper.hand_over(self.phrases.feed)

    def _wake(self, online: bool = True) -> None:
        if not self.asleep:
            return
        self.asleep, self.awake_at = False, time.monotonic()
        self.active_at = self.awake_at
        if self.sleeper is not None:
            self.sleeper.close()
            self.sleeper = None
        self.notify("ear", asleep=False, by_name=False)
        self.notify("state", state="listening")
        if online:
            self._hand_to_online()

    # ------------------------------------------------- Plus mode: speech is read here
    def _hand_to_online(self) -> None:
        """From here on Edge listens instead of the model on this computer."""
        self.handed = True
        if self.via_online and not self.muted and not self.asleep and not self.done.is_set():
            self.online.listen(words.speech_language(self.settings), self.settings.headphones)

    def _online_event(self, e: dict) -> None:
        if self.done.is_set():
            return
        kind, text = e.get("k"), str(e.get("text", ""))[:2000]
        if kind == "ready":  # also after Edge reloaded the page
            if self.handed and self.mic is not None:
                self._hand_to_online()
        elif kind == "error":
            # No internet or no permission: the model here takes over.
            self.via_online = False
            self.notify("notice", key="err_online")
        elif kind == "novoice":
            self.notify("notice", key="err_online_voice")
        elif kind in ("interim", "final") and self.via_online and not self.muted and not self.asleep:
            if not self.mid_speech:
                self._speech_began()
                self.speech_at -= 1.0  # words arrive about a second after they are said
            self.mid_speech = kind == "interim"
            if kind == "final":
                self._spawn(self._said(clean_transcript(text)))
            else:
                self.notify("transcript", role="user", text=text, final=False)

    def _take_quick(self, prompt: str) -> list[str] | None:
        """The ready lines, once, and only for the request they were made for."""
        if self.quick is None or self.quick[0] not in prompt:
            return None
        lines, self.quick = self.quick[1], None
        self.acts_before = self.acts
        self.checking = lines
        return lines

    async def _settle(self) -> None:
        """Wait for a report of the focused field that the gate accepts. The
        gate still asks when none comes."""
        s, end = self.brain, time.monotonic() + FOCUS_REPORT_LAG_S + 1.0
        while s is not None and time.monotonic() < end:
            fresh = getattr(s, "state_t", 0.0) >= getattr(s, "focus_moved_t", 0.0) + FOCUS_REPORT_LAG_S
            if fresh and "ax_focus" in s.state:
                return
            await asyncio.sleep(0.05)

    async def _check_quick(self, prompt: str) -> list[str] | None:
        """After instant lines ran: what can be said without the model. That
        something changed on screen does not show that the request worked (a
        video, a clock), so the model looks. Only two cases need no look: a
        switch of screens, which this client does itself, and a dry run."""
        lines, self.checking = self.checking, None
        if not lines:
            return None
        if not self.live_input:
            return [f'done "{words.text("dry_done", self.settings.language)}"']
        if all(SCREEN_LINE.match(x) for x in lines):
            end = time.monotonic() + 1.5
            while time.monotonic() < end:
                f = next(reversed(self.frames.values()), None)
                if f is not None and f.display is not None and f.display.display_id == self.pinned:
                    return [f'done "{words.DONE[self.settings.dialect]}"']
                await asyncio.sleep(0.05)
        return None

    async def _quick(self, text: str) -> bool:
        """Prepare a request that needs no model. True: it is already answered."""
        self.quick = None
        found = steps(text, self.apps.known, screens=len(self.displays))
        if found is None or self.settings.mode == "guide":
            return False
        w, h = self._size()
        lines = []
        for i, (kind, value) in enumerate(found):
            if kind == "say":
                self.reply(value, note=True)
                return True
            if kind == "screen":
                now = self.display.display_id
                ids = [d.display_id for d in self.displays]
                number = int(value) if value != "other" else next((i for i in ids if i != now), now)
                value = f'open "screen {number}"'
            if kind == "click":
                if i:
                    return False  # that screen is not there yet
                mapping = Mapping.for_frame(next(reversed(self.frames.values())))
                seen = await self._uia(self.reader.elements, self.front.hwnd(), mapping)
                value = click_line(value, seen or [])
                if value is None:
                    return False
            lines.append(value.replace("{x}", str(w // 2)).replace("{y}", str(h // 2)))
        self.quick = (text, lines)
        return False

    def _speech_began(self) -> None:
        self.on_event("live.activity", {"who": "user", "active": True})

    def _phrase(self, pcm: bytes) -> None:
        self.notify("state", state="thinking")
        self._spawn(self._read_phrase(pcm))

    async def _read_phrase(self, pcm: bytes) -> None:
        arabic = self.settings.dialect != "same" or self.settings.language == "ar"
        try:
            text = await self.loop.run_in_executor(self.words, self.ear.read, pcm, arabic)
        except Exception:
            self.notify("notice", key="err_model_local")
            self._hand_to_online()
            return
        text = clean_transcript(text)
        if not self.handed:
            # With "one request" on, Edge need not start for a request that is
            # already here.
            rest = after_name(text, self.settings.name)
            if not self.settings.mic_once or not (text if rest is None else rest):
                self._hand_to_online()
        await self._said(text)

    async def _said(self, text: str) -> None:
        """What the user said, as text."""
        # Recognition adds quotation marks nobody spoke; they would make one
        # word look like the exact text to type.
        text = " ".join(text.translate(dict.fromkeys(map(ord, '"“”«»'))).split())
        busy = self.brain is not None and self.brain.turn_busy()
        self.notify("state", state="working" if busy else "listening")
        if not text or self.done.is_set():
            return
        named = after_name(text, self.settings.name)
        first, self.first_words = self.first_words, False
        if named is not None:
            text = named
        if not text:  # only the name
            self.awake_at = time.monotonic()
            self._greet(0)
            return
        self._doze()
        if self.confirms and words.spoken_answer(text) is None and not is_stop(text) and steps(text, self.apps.known):
            # Not an answer but a clear new request: the question is refused
            # and the request done, not just shown as words.
            await self.write(text)
            return
        if self.confirms:
            self._heard("user", text, True)  # an answer, never a new request
            return
        if is_stop(text):
            self._heard("user", text, True)
            return
        self.active_at = time.monotonic()
        if first:
            self._greet(1)
        await self.write(text)

    async def _warm_plan(self) -> None:
        """Start Codex now, so the first request does not wait for it, and
        say at once when it is missing or signed out. Sends nothing."""
        warm = getattr(self.cfg.chatgpt_provider(""), "warm", None)
        try:
            if warm is not None:
                await warm()
        except Exception as exc:
            why = redact(str(exc))[:160]
            self.end(words.error_key(why), why)

    def _greet(self, which: int) -> None:
        """A spoken "yes?" or "sure". Without a voice the bar already shows
        that it listens or works."""
        if self.settings.speak:
            self.reply(words.GREETING[self.settings.dialect][which])

    def reply(self, text: str, note: bool = False, ask: str = "") -> None:
        """Show an answer and, when spoken replies are on, read it. `note`: an
        answer worth reading, so it also stays on the screen as a note."""
        text = plain(text)
        if note or len(text) > LONG_REPLY:
            lines = [text] if ask else self.noted
            if text not in lines:
                lines.append(text)
            self.notify("note", ask=ask or self.current_text, text="\n".join(lines))
        self.active_at = time.monotonic()
        self.last_reply = text
        self.notify("transcript", role="agent", text=text, final=True)
        if self.voice is not None:
            self.voice.say(text)

    def user_input(self, kind: str, keycode: int | None) -> None:
        now = time.monotonic()
        if kind == "key_down" and keycode == ESC_KEYCODE:
            self.notify("draw", verb="clear", args={})
            self.tell("draw.event", kind="cleared", by="user")
            return
        if now - self.answered_at < ANSWER_GRACE_S:
            return
        if kind == "key_down" and self.front.ours():
            return  # typing to Freefall is a request, not taking over
        moving = kind in ("mouse_move", "mouse_drag")
        if not moving and kind != "key_down" and self.front.over_us():
            return  # nor is a click on its bar
        if self.takeover.event(kind, keycode, now) and self.live_input and not self.confirms:
            self.taken_at = now
            if self.running is not None:
                self.hands.user_events += 1
                self.interrupt("user-input")
                self.notify("state", state="takeover")
                return
            if self.hands.held():
                self._let_go()  # never leave the user with Shift or a button down
            planning = self.brain.planning if self.brain else None
            if planning is not None and not moving:
                # Between two actions: what is being planned is for a screen
                # the user has just changed. Look again and plan from there.
                self._drop_ready()
                planning.interrupt("user input")

    def _drop_ready(self) -> None:
        """Forget lines that were prepared and have not run."""
        self.quick, self.checking, self.fallback = None, None, False
        self.held.clear()

    def _let_go(self) -> None:
        """Release every key and button, after the line that is running."""
        with suppress(RuntimeError):  # the session is closing, which releases them too
            self.input.submit(self.hands.release)

    def interrupt(self, scope: str, corrected: bool = False) -> None:
        """Stop what is running, here first and then in the brain. `corrected`:
        a new request replaces it, so requests waiting in line still follow."""
        self.hands.stop.stopped = True
        self._drop_ready()
        self._let_go()
        self.stops += 1
        for key in list(self.confirms):
            self.answer(key, False)  # a question about work that no longer runs
        if not corrected:
            self.board.hold()
        dropped = [self.last_cmd] if self.running is not None else []
        while not self.commands.empty():
            dropped.append(self.commands.get_nowait()["cmd_id"])
        live = self.brain.live if self.brain else None
        if live is not None:
            live.heard_stop = True  # refuses late tool calls until the user speaks
        if self.voice is not None:
            self.voice.hush()
        if self.speaker is not None:
            self.speaker.hush()
        for f in self.confirms.values():
            if not f.done():
                f.set_result(False)
        self.tell("computer.input.nack", scope=scope, cmd_ids=dropped, released=[])

    def escape(self) -> None:
        self.interrupt("escape")
        self.end("ended_user")

    def pause(self) -> None:
        """The Stop button: the work stops, the session goes on listening."""
        self.interrupt("user-input")
        self.notify("state", state="paused")

    def mute(self, on: bool) -> None:
        if self.asleep and not on:
            self._wake()  # the button calls it too
        elif on and self.asleep:
            self.asleep, self.sleeper = False, self.sleeper and self.sleeper.close()
            self.notify("ear", asleep=False, by_name=False)
        self.muted, self.awake_at = on, time.monotonic()
        self.notify("muted", on=on)
        if self.via_online and self.handed and self.mic is not None:
            self.online.stop() if on else self._hand_to_online()

    async def write(self, text: str) -> None:
        """A typed request, in the same conversation as the voice."""
        text = text.strip()
        if not text:
            return
        # The Enter that sent this, and the hand leaving the keyboard, are part
        # of asking: they must not stop the work they ask for.
        self.active_at = self.answered_at = time.monotonic()
        self.notify("transcript", role="user", text=text, final=True)
        self._doze()
        if is_stop(text):
            self.pause()
            return
        live = self.brain.live if self.brain else None
        if live is None:
            await self._ask_brain(text)
            return
        live.heard_stop = False
        await live.backend.send_text(text)

    def _busy(self) -> bool:
        return self.brain is not None and self.brain.turn_busy()

    async def _ask_brain(self, text: str) -> None:
        """Plus mode: about the list of requests, or a request."""
        kind, rest = words.about_tasks(text)
        lang = self.settings.language
        busy = self._busy()
        if busy and not kind and (found := steps(text, self.apps.known)) and found[0][0] == "say":
            self.reply(found[0][1], note=True, ask=text)  # the time or the date: no reason to stop the work
            return
        if busy and not kind and not self.confirms and follows_on(text):
            self.board.queue(text)  # "open Notepad ... and write hello": one request said in two breaths
            return
        if kind == "later" and busy:
            self.reply(words.text("task_queued", lang, n=self.board.queue(rest)))
            return
        if kind == "later":
            text = rest
        elif kind == "list":
            titles = [t.title for t in self.board.open()]
            listed = "، ".join(titles[-5:]) if lang == "ar" else ", ".join(titles[-5:])
            key = "task_list" if titles else "task_none"
            self.reply(words.text(key, lang, n=len(titles), titles=listed), note=bool(titles), ask=text)
            return
        elif kind == "clear":
            self.board.clear()
            self.reply(words.text("task_cleared", lang))
            return
        elif kind == "resume":
            if busy:
                return
            while self.running is not None:  # the step that was stopped is still being noted
                await asyncio.sleep(0.01)
            saved = self.board.resume()
            if saved is None:
                self.reply(words.text("task_none", lang))
                return
            await self._run_task(saved[0], saved[1], new=False)
            return
        if busy:
            self.interrupt("user-input", corrected=True)
        await self._run_task(text, corrects=busy)

    async def _run_task(
        self, text: str, before: list[str] | None = None, new: bool = True, corrects: bool = False
    ) -> None:
        self._drop_ready()
        self.noted = []
        self.current_text, self.last_reply = text, ""  # the same answer again is still an answer
        self.task_said = self.task_ran = False
        if before:
            done = "; ".join(before)
            text = f"{text}\n(Continue this request. Already done earlier: {done}. Look at the screen first and do not repeat it.)"
        elif await self._quick(text):
            if not new:
                self._next_task()  # it came from the line and is already answered
            return
        if new:
            self.board.begin(text, corrects)
        self.tell("input.text.append", text=text)

    def _task_ended(self, d: dict) -> None:
        """The brain finished the request: forget it and take the next one."""
        if d["notes"] and d["notes"][-1] == "asked":
            return
        self._next_task()

    async def _ask_model(self, text: str) -> None:
        """An instant request whose app was not found: nothing was done yet."""
        while self._busy():
            await asyncio.sleep(0.05)
        if not self.done.is_set() and self.current_text == text:
            self.tell("input.text.append", text=f"{text}\n(No app or folder was found by that name. Look at the screen.)")

    def _next_task(self) -> None:
        self.board.finish()
        if (following := self.board.next()) is not None:
            self.notify("transcript", role="user", text=following, final=True)
            self._spawn(self._after_turn(following))

    async def _after_turn(self, text: str) -> None:
        while self._busy():
            await asyncio.sleep(0.05)
        if not self.done.is_set():
            await self._run_task(text, new=False)

    # ----------------------------------------------------------- from the brain
    async def _receive(self) -> None:
        while True:
            msg = await self.pipe.inbox.get()
            if msg is Pipe.CLOSED:
                self.end("err_other", "the brain closed the session")
                return
            if msg is Pipe.STOPPED:
                self.stops -= 1
                continue
            if isinstance(msg, bytes):
                if self.speaker is not None and msg[0] == 3:
                    self.speaker.play(msg[HEADER.size :])
                continue
            event = json.loads(msg)
            self.on_event(event["type"], event["data"])

    def on_event(self, kind: str, d: dict) -> None:
        now = time.monotonic()
        if kind == "computer.commands":
            if self.stops:
                return  # sent before the brain heard the stop
            self.active_at = now
            for item in d["cmds"]:
                self.commands.put_nowait(item)
        elif kind == "computer.label.updated":
            self._label(d["label"])
        elif kind == "ax.query":
            asyncio.ensure_future(self.answer_query(d["query_id"]))
        elif kind == "confirm.request":
            asyncio.ensure_future(self._confirm_for_brain(d))
        elif kind == "computer.safety.started" and "target" in d:
            self._point(d["target"]["x"], d["target"]["y"], d.get("frame_seq"))
        elif kind == "ink.draw" and d["shape"] != "clear":
            self.notify("ink", shape=d["shape"], params=d["params"], ttl_ms=d.get("ttl_ms", 1500), size=self._size(), **self._place())
        elif kind == "live.transcript":
            self._heard(d["role"], d["text"], bool(d.get("final")))
        elif kind == "live.activity":
            if d["who"] == "user" and d["active"]:
                self.speech_at = self.active_at = now
                self.notify("state", state="hearing")
            elif d["who"] == "user":
                self.notify("state", state="listening")
            elif d.get("interrupted") and self.speaker is not None:
                self.speaker.hush()
        elif kind == "live.state":
            self._live_state(d)
        elif kind == "say":
            if self.plus:
                self.reply(d["text"], note=True)
                self.task_said = True
            else:
                self.notify("transcript", role="agent", text=d["text"], final=True)
        elif kind == "task.updated" and self.plus and d["state"] == "done" and d.get("origin") == "user":
            note = d["notes"][-1] if d["notes"] else ""
            # After an answer, "done" only repeats it, unless something was done.
            extra = self.task_said and (len(note) < 20 or not self.task_ran)
            if note not in ("", "done", "asked", self.last_reply) and not extra:
                self.reply(note, note=not self.task_ran and not self.task_said)
            self.task_said = self.task_ran = False
            self._task_ended(d)
        elif kind == "task.updated" and self.plus and d["state"] == "stopped" and self.fallback:
            self.fallback = False
            self._spawn(self._ask_model(self.current_text))
        elif kind == "error":
            # A failed instant step is reported too, before the model tries.
            if self.plus and not self.fallback and self.board.line and (left := self.board.hold()):
                self._spawn(self._say_left(left))
            key = words.error_key(d["message"])
            if key == "step_failed" and self.blocked:
                key = "err_blocked"
            elif key == "step_failed" and self.lost:
                key = "err_not_typed"
            self.blocked = self.lost = False
            self.notify("notice", key=key, why=d["message"][:160])

    async def _say_left(self, left: int) -> None:
        await asyncio.sleep(3)  # after the message that says what went wrong
        self.notify("notice", key="tasks_left", n=left)

    def _label(self, label: str) -> None:
        if label in ("Paused", "Listening"):
            # The brain let go of the turn: drop what it queued, hold nothing.
            while not self.commands.empty():
                self.commands.get_nowait()
            self._let_go()
        state = {"Listening": "listening", "Working": "working", "Waiting for you": "waiting"}.get(label)
        if state:
            self.notify("state", state=state)

    def _live_state(self, d: dict) -> None:
        if d["on"]:
            self.live_since = time.monotonic()
            self.live_on.set()
            for pcm in self.opening:
                self.pipe.put(HEADER.pack(2, self.clock.now(), 0) + pcm)
            self.opening.clear()
            self.active_at = time.monotonic()
            self.notify("state", state="listening")
            if self.plus and (left := len(self.board.open())):
                self.notify("notice", key="tasks_left", n=left)
            return
        self.live_on.clear()
        if self.done.is_set():
            return
        why = d.get("error", "")
        held = time.monotonic() - self.live_since if self.live_since else 0
        self.live_since = None
        if held > 30:
            # A working connection that dropped (OpenAI ends each one after an
            # hour): connect again. One that never worked is not retried.
            self.notify("state", state="starting")
            self.tell("live.start", provider=self.live_provider, speak=self.settings.speak)
            return
        self.end(words.error_key(why), why)

    def _heard(self, role: str, text: str, final: bool) -> None:
        self.notify("transcript", role=role, text=text, final=final)
        if role != "user" or not final:
            return
        self.active_at = time.monotonic()
        answer = words.spoken_answer(text)
        for key, (shown, voice) in list(self.confirm_info.items()):
            # Only speech that began after the question appeared answers it.
            if answer is False or is_stop(text):
                self.answer(key, False)
            elif answer is True and voice and self.settings.voice_confirm and self.speech_at > shown:
                self.answer(key, True)
        if is_stop(text):
            self.pause()

    # ---------------------------------------------------------- confirmations
    async def ask(self, summary: str, seconds: float, forced: bool) -> bool:
        """Show the question and wait. No answer in time is a no."""
        key = secrets.token_hex(8)
        future = self.confirms[key] = self.loop.create_future()
        self.confirm_info[key] = (time.monotonic(), not forced)
        voice = self.settings.voice_confirm and not forced and self.mic is not None and not self.muted
        self.notify("confirm", id=key, summary=summary, seconds=seconds, voice=voice)
        self.notify("state", state="waiting")
        try:
            async with asyncio.timeout(seconds):
                return await future
        except TimeoutError:
            return False
        finally:
            self.confirms.pop(key, None)
            self.confirm_info.pop(key, None)
            self.answered_at = time.monotonic()
            self.notify("confirm_done", id=key)

    def answer(self, key: str, yes: bool) -> None:
        future = self.confirms.get(key)
        if future is not None and not future.done():
            future.set_result(yes)

    async def _confirm_for_brain(self, d: dict) -> None:
        summary = str(d["summary"])
        # Credentials, signatures, payments and repeat sends carry a reason in
        # the brain's words; those need a real click.
        low = summary.lower()
        forced = any(w in low for w in ("always asks", "credential", "password", "payment", "signature", "again"))
        ok = await self.ask(summary, min(55.0, float(d["countdown_s"])), forced)
        self.tell("confirm.reply", confirm_id=d["confirm_id"], approved=ok)

    # --------------------------------------------------------------- commands
    async def _work(self) -> None:
        while True:
            item = await self.commands.get()
            started = time.monotonic()
            error, observed = await self.execute(item)
            if error == "open_not_found" and self.checking and self.acts == self.acts_before:
                self.fallback = True
            self.follow()  # the next picture is of the screen the work is on
            self.last_cmd = item["cmd_id"]
            result = dict(cmd_id=item["cmd_id"], ok=error is None, at=self.clock.now())
            if error is not None:
                result["error"] = error[:200]
            if observed:
                result["observed"] = observed
            self.tell("computer.command.results", results=[result])
            self.notify("ran", ok=error is None, ms=round((time.monotonic() - started) * 1000))

    async def execute(self, item: dict) -> tuple[str | None, dict]:
        frame = self.frames.get(item.get("frame_seq")) or next(reversed(self.frames.values()), None)
        if frame is None:
            return "no_frame_mapping", {}
        cmd = parse_line(item["line"], width=frame.width, height=frame.height)
        if not isinstance(cmd, Command):
            return "bad_command", {}
        if cmd.verb in ("answer", "el_answer"):
            self.task_said = True
            self.reply(cmd.args["text"], note=True)
            return None, {"via": "overlay"}
        if cmd.verb in DRAWS:
            self.notify("draw", verb=cmd.verb, args=cmd.args, size=(frame.width, frame.height), **self._place(frame))
            return None, {"via": "overlay"}
        if cmd.verb == "open" and (m := SCREEN.match(cmd.args["text"].strip())):
            if not self.look_at(int(m[1])):
                return "open_not_found", {}
            self.acts += 1
            hwnd = self.front.hwnd()
            return None, {"via": "noop", "open": "folder", "opened_app": self._app_name(hwnd) if hwnd else ""}
        mode = self.settings.mode
        if item.get("mode", mode) != mode or (mode == "guide" and cmd.verb not in GUIDE_VERBS):
            return "guide_mode", {}
        if cmd.verb not in MUTATING and cmd.verb not in ("move", "wait", "release"):
            return None, {"via": "noop"}
        if self.live_input and self.taken_at > self.answered_at and time.monotonic() - self.taken_at < 0.5:
            # The user is moving the mouse right now, between two lines.
            self.interrupt("user-input")
            self.notify("state", state="takeover")
            return "stopped", {}
        if self.live_input and len(self.displays) > 1 and cmd.verb in ("type", "press", "hold"):
            if cmd.args.get("key") != "mouse" and (d := self._front_screen()) and frame.display:
                if d.display_id != frame.display.display_id:
                    # The keys would go to a window on a screen the brain is
                    # not looking at: show it that one and let it plan again.
                    self.pinned = None
                    self.follow()
                    return "stale_target", {}
        self.running, self.task_ran = cmd, True
        self.notify("step", **words.step(cmd))
        self.hands.stop.stopped = self.done.is_set()
        try:
            if self.live_input and not item.get("confirmed"):
                if (refused := await self._check_target(cmd, frame)) is not None:
                    return refused, {}
            eaten = getattr(self.monitor, "eaten", 0)
            before = await self._field() if cmd.verb == "type" else None
            result = await self.loop.run_in_executor(self.input, self.hands.run, cmd, frame, item.get("image"))
            if result[0] is None and cmd.verb in ("type", "press", "hold") and self.live_input:
                await asyncio.sleep(0.03)
                if getattr(self.monitor, "eaten", 0) > eaten:
                    self.blocked = True  # say why, and do not try the same again
                    return "input_blocked: another program on this computer swallows the keys", {}
                if before is not None and not await self._typed_into(before, str(cmd.args["text"])):
                    self.lost = True
                    return "not_typed: the field in focus did not change", {}
            if result[0] is None:
                if cmd.verb == "open":
                    self.pinned = None  # follow the app that was opened
                if cmd.verb == "type" and self.typing_in != "AXSearchField":
                    self.typed = True
                elif cmd.verb in ("click", "double"):
                    self.typed = False
                if cmd.verb in COORD_VERBS:
                    a = cmd.args
                    end = (a["x2"], a["y2"]) if cmd.verb == "drag" else (a["x"], a["y"])
                    self.pointer_at = Mapping.for_frame(frame).to_global(*end)
                if cmd.verb in MUTATING:
                    self.board.step(cmd)
                    # An app that has not come to the front yet did not open as
                    # far as the lines after it are concerned.
                    self.acts += cmd.verb != "open" or not self.live_input or getattr(self.hands, "arrived", True)
            return result
        except Exception as exc:
            return f"input failed: {type(exc).__name__}: {exc}"[:200], {}
        finally:
            self.running = None

    async def _check_target(self, cmd: Command, frame: Frame) -> str | None:
        """The last look before input goes out. With the whole screen shared
        the brain judges a click from the picture; this client also reads the
        control itself. A button named Send, Delete or Pay asks here when the
        brain did not, and typing into a password field is refused so that the
        brain asks. Returns an error, or None to go on."""
        mouse = cmd.verb in ("hold", "release") and cmd.args.get("key") in ("mouse", "all")
        if cmd.verb in ("click", "double", "drag") or mouse:
            a = cmd.args
            if mouse:
                at = self.pointer_at if cmd.verb == "hold" or "mouse" in self.hands.held() else None
            else:
                end = (a["x2"], a["y2"]) if cmd.verb == "drag" else (a["x"], a["y"])
                at = Mapping.for_frame(frame).to_global(*end)
            if at is None:
                return None
            # None: the read failed, was too slow or found nothing. Not
            # knowing what a click presses is a reason to ask, not to go on.
            el = await self._uia(self.reader.at, *at) or await self._uia(self.reader.at, *at)
            if self.hands.stop.stopped:
                return "stopped"  # meanwhile: no question about it either
            if not el:
                return await self._ask_unnamed(cmd, "unread_target")
        elif cmd.verb == "type" or presses_focus(cmd):
            el = await self._uia(self.reader.focus)
            self.typing_in = el["role"] if el else ""
            if el and el["role"] == "AXSecureTextField":
                return "secure_field: the focused field is a password field"
        else:
            return None
        if not el or (cmd.verb == "type" and not presses_focus(cmd)):
            return None
        if el["role"] in TEXT_FIELDS:
            return None  # focusing a field is harmless; Return in one is the brain's question
        always = always_ask_target(el)
        why = always or SafetyGate.floor(cmd, "", [el])
        if not why:
            # AXGroup is every kind of container, and anything unknown. Its name
            # ("Chat") is the area's, not that of what is drawn at the point.
            if el["role"] != "AXGroup" and any(el.get(k) for k in ("title", "label", "help")):
                return None
            # No name, or only an id, which does not say what it does.
            if el["role"] in PRESSABLE:
                return await self._ask_unnamed(cmd, "unread_target")
            # A plain part of a page or a button drawn on it: they look the
            # same from here. Asking every time would make canvases, maps and
            # games unusable, so only when there is something to send, delete
            # or pay. (Letting go was asked about when the button went down.)
            if cmd.verb != "release" and self._may_matter():
                return await self._ask_unnamed(cmd, "unnamed_target")
            return None
        if cmd.verb == "release":
            # No question with the button down: the user could not click the
            # answer. Letting go happens where it was pressed instead.
            return "denied: letting go there " + why.removeprefix("target is ")
        if await self.ask(why.removeprefix("target is "), CONFIRM_S, forced=bool(always)):
            return None
        return "denied: the user did not confirm"

    async def _field(self) -> str | None:
        read = getattr(self.reader, "content", None) if self.live_input else None
        return await self._uia(read) if read else None

    async def _typed_into(self, before: str, text: str) -> bool:
        """Whether the text reached the field. False only when that is
        certain: the field can be read, is as it was, and does not have it."""
        end = time.monotonic() + 1.0
        while True:
            now = await self._field()
            if now is None or now != before or text.strip() in now:
                return True
            if time.monotonic() > end:
                return False
            await asyncio.sleep(0.1)

    def _may_matter(self) -> bool:
        """A click on something without a name could send, delete or pay: the
        request says so in words the brain does not know, or text was just
        typed in a chat or mail app."""
        if self.plus and words.serious(self.current_text):
            return True
        hwnd = self.front.hwnd() if self.typed else None
        if not hwnd:
            return False
        w = describe(hwnd)
        return any(CHAT_APPS.search(name) for name in (self._app_name(hwnd), w.exe, w.title))

    async def _ask_unnamed(self, cmd: Command, key: str) -> str | None:
        # It may be a payment, so a spoken yes is not enough.
        if cmd.verb != "release" and await self.ask(
            words.text(key, self.settings.language), UNREAD_CONFIRM_S, forced=True
        ):
            return None
        return "denied: nothing says what the control there does"

    # ------------------------------------------------------------- the screen
    def _size(self) -> tuple[int, int]:
        f = next(reversed(self.frames.values()), None)
        return (f.width, f.height) if f else (1, 1)

    def _point(self, x: int, y: int, seq: int | None) -> None:
        f = self.frames.get(seq)
        self.notify("target", x=x, y=y, size=(f.width, f.height) if f else self._size(), **self._place(f))

    async def _uia(self, fn, *args, timeout: float = 1.8):
        """Run a UI Automation read on its thread; None when it fails or is too slow."""
        if self.uia_busy:
            await asyncio.sleep(0.05)
        self.uia_busy = True
        job = self.loop.run_in_executor(self.uia, fn, *args)
        job.add_done_callback(lambda _: setattr(self, "uia_busy", False))
        try:
            async with asyncio.timeout(timeout):
                return await asyncio.shield(job)
        except Exception:
            return None

    async def answer_query(self, query_id: str) -> None:
        w, h = self._size()
        f = next(reversed(self.frames.values()), None)
        d = (f.display if f is not None else None) or self.display  # the screen may just have been switched
        mapping = Mapping(w, h, d.x, d.y, d.width_pt, d.height_pt, d.display_id)
        found = await self._uia(self.reader.elements, self.front.hwnd(), mapping)
        self.tell("ax.result", query_id=query_id, elements=found or [], frame=[w, h])

    async def _report(self) -> None:
        """client.state: held keys, the app in front, the focused control."""
        while True:
            self.follow()
            d = self.display
            after = self.last_cmd
            hwnd = self.front.hwnd()
            app = self._app_name(hwnd) if hwnd else None
            focus = await self._uia(self.reader.focus) if self.running is None else None
            state: dict = dict(held=self.hands.held(), frontmost_app=app or None, pointer=self._pointer(d))
            if focus and self.running is None and after == self.last_cmd:
                about = {"role": focus["role"], "after_cmd": after}
                if focus.get("title"):
                    about["title"] = focus["title"]
                state["ax_focus"] = about
            self.tell("client.state", **state)
            await asyncio.sleep(0.3)

    def _app_name(self, hwnd: int) -> str:
        """The name the app was opened by, when it was opened here: the brain
        compares the two, and a program file is often called something else
        (Word is winword, Calculator runs in applicationframehost)."""
        return getattr(self.hands, "opened", {}).get(hwnd) or describe(hwnd).exe

    def _pointer(self, d) -> dict:
        try:
            x, y = cursor_position()
        except OSError:
            x, y = d.x, d.y
        return {"x": x, "y": y}

    # --------------------------------------------------------------- watching
    async def _watch(self) -> None:
        """Cost, silence and provider errors, once a second."""
        total = 0.0
        last_live, last_cost = None, 0.0
        while True:
            await asyncio.sleep(1)
            live = self.brain.live if self.brain else None
            if live is not last_live:
                total += last_cost
                last_live, last_cost, self.seen_errors = live, 0.0, 0
            if live is not None:
                last_cost = live.metrics.usage.cost(live.backend.model)
                # A crop of a list that only grows: report what is new.
                for error in live.metrics.errors[self.seen_errors :]:
                    self.provider_error(error)
                self.seen_errors = len(live.metrics.errors)
            self.spent = total + last_cost
            self.notify("cost", usd=self.spent)
            quiet = not self.mid_speech and not self.phrases.now and not self.confirms
            if quiet and time.monotonic() - max(self.awake_at, self.speech_at) > self.settings.follow_up_s:
                self._doze()  # called, and then nothing was asked
            s = self.settings
            if s.max_usd and self.spent >= s.max_usd:
                self.end("ended_budget")
            busy = self.running is not None or self.confirms or (self.brain and self.brain.turn_busy())
            if (self.speaker is not None and self.speaker.playing) or (self.voice is not None and self.voice.busy):
                self.active_at = time.monotonic()
            idle = s.follow_up_s if self.called else s.idle_minutes * 60
            if idle and not busy and time.monotonic() - self.active_at > idle:
                self.end("ended_idle")

    def provider_error(self, error: str) -> None:
        if error == "conversation_already_has_active_response" or error.startswith("closed ("):
            return  # handled where it happens
        key = words.error_key(error)
        if key in ("err_key", "err_quota", "err_model"):
            self.end(key, redact(error)[:160])
        else:
            self.notify("notice", key=key, why=redact(error)[:160])


class Engine:
    """The interface's handle on sessions: every method returns at once."""

    def __init__(self, notify: Callable[..., None]):
        self.notify = notify
        self.apps = Apps()
        self.shield = ClickThrough()
        self.session: Session | None = None
        self.ear = Ear()
        self.board: Board | None = None  # opened on the engine's thread, where SQLite wants it used
        self.standby: Standby | None = None
        self.online: Online | None = None
        self.task: asyncio.Task | None = None
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._loop, name="pilot-engine", daemon=True)
        self.thread.start()
        threading.Thread(target=self.apps.scan, name="pilot-apps", daemon=True).start()

    def listen(self, name: str, sound: bool = False) -> None:
        """Standby: reports "called" when the name is heard. Interface thread."""
        self.unlisten()

        def heard():
            if sound:
                chime()
            self.notify("called")

        try:
            self.standby = Standby(
                name,
                heard,
                lambda why: self.notify("wake_failed", why=why),
                self.ear,
                on_ready=lambda: self.notify("standby"),
            )
        except Exception as exc:
            self.notify("wake_failed", why=f"{type(exc).__name__}: {exc}"[:200])

    def prepare(self, settings: Settings) -> None:
        """Have Edge ready before the first word, or close it when the
        settings do not use it. It hears nothing until a session listens."""
        speaks = settings.speak and settings.plan_voice != "windows"
        wanted = settings.consent and settings.brain == "plus" and settings.chat != "type"
        wanted = wanted and (speaks or settings.hearing == "online")
        alive = self.online is not None and self.online.alive and self.online.silent is not settings.speak
        if wanted and not alive:
            if self.online is not None:
                self.online.close()
            try:
                self.online = Online(silent=not settings.speak)
            except Exception:
                self.online = None  # no Edge: the local model and Windows voice
        elif not wanted and self.online is not None:
            self.online.close()
            self.online = None

    def unlisten(self) -> None:
        if self.standby is not None:
            self.standby.close()
            self.standby = None

    def answer_call(self, settings: Settings, key: str) -> None:
        """Start a session with the standby microphone and what it heard."""
        standby, self.standby = self.standby, None
        if standby is None or standby.closed:
            self.start(settings, key)
        else:
            self.start(settings, key, mic=standby.hand_over, called=True, standby=standby)

    def _loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _post(self, fn, *args) -> None:
        self.loop.call_soon_threadsafe(fn, *args)

    def start(self, settings: Settings, key: str, **parts) -> None:
        self.prepare(settings)
        parts.setdefault("online", self.online)

        async def go():
            parts.setdefault("ear", self.ear)
            if self.board is None:
                try:
                    self.board = Board(board_path())
                except Exception:
                    self.board = Board()  # a locked or damaged file: this run only
            parts.setdefault("board", self.board)
            self.session = Session(settings, key, self.notify, self.apps, self.shield, **parts)
            try:
                await self.session.run()
            finally:
                if standby := parts.get("standby"):
                    standby.close()  # also when the session never got to its microphone
                self.session = None

        def begin():
            if self.task is None or self.task.done():
                self.task = self.loop.create_task(go())
                self.task.add_done_callback(self._failed)

        self._post(begin)

    def _failed(self, task: asyncio.Task) -> None:
        if not task.cancelled() and (exc := task.exception()) is not None:
            self.notify("ended", reason="err_other", why=redact(f"{type(exc).__name__}: {exc}")[:200])

    def _on(self, method: str, *args) -> None:
        def call():
            if self.session is not None:
                result = getattr(self.session, method)(*args)
                if asyncio.iscoroutine(result):
                    self.loop.create_task(result)

        self._post(call)

    def end(self) -> None:
        self._on("end")

    def pause(self) -> None:
        self._on("pause")

    def mute(self, on: bool) -> None:
        self._on("mute", on)

    def write(self, text: str) -> None:
        self._on("write", text)

    def answer(self, key: str, yes: bool) -> None:
        self._on("answer", key, yes)

    def close(self) -> None:
        """End the session and wait, so held keys are let go before exit."""
        self.unlisten()

        async def finish():
            if self.session is not None:
                self.session.end()
            if self.task is not None:
                await asyncio.gather(self.task, return_exceptions=True)
            await chatgpt.close_all()

        try:
            asyncio.run_coroutine_threadsafe(finish(), self.loop).result(8)
        except Exception:
            pass
        if self.online is not None:
            self.online.close()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(2)
