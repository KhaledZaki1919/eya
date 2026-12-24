"""Eya Voice for Windows: the engine against a scripted model, with no
network, microphone, screen or real input."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import threading
import time

import pytest
from brain_host import as_brain_host

if sys.platform != "win32":
    pytest.skip("Windows only", allow_module_level=True)

from PIL import Image

from eya.act.mapping import Mapping
from eya.clock import SessionClock
from eya.commands import parse_line
from eya.live.agent import LiveAgent
from eya.live.base import LiveEvent
from eya.live.fake import FakeLiveBackend
from eya.live.openai import OpenAIRealtimeBackend
from eya.pilot import apps, engine, hands, online, plan, quick, store, talk, wake, win, words
from eya.pilot.eyes import to_frame
from eya.providers.base import ProviderError
from eya.safety.gate import SafetyGate
from eya.types import DisplayGeometry, Frame

LOUD = b"\x00\x40\x00\xc0" * 480
QUIET = bytes(1920)


REAL_RISK = SafetyGate.risk  # the rig replaces it with "no risk"


class Screen:
    name, n = "test", 0

    def grab(self, display, max_edge):
        self.n += 1
        return Image.new("RGB", (640, 400), (self.n * 40 % 255, 90, 120))


BLANK = {"role": "AXGroup"}  # read, and nothing to press: a plain part of a page


class Eyes:
    """Finds one button; `under` is what a click lands on (None: unreadable)."""

    def __init__(self, under=BLANK, focus=None):
        self.under, self.focused = under, focus

    def elements(self, hwnd, mapping):
        return [{"role": "AXButton", "title": "Go", "x": 100, "y": 100, "w": 80, "h": 30}]

    def focus(self):
        return self.focused

    def at(self, x, y):
        return self.under


class Pad:
    """Stands in for the real mouse and keyboard."""

    def __init__(self, slow=0.0):
        self.stop, self.user_events, self.ran, self.slow = hands.StopFlag(), 0, [], slow
        self.released = 0

    def run(self, cmd, frame, image=None):
        end = time.monotonic() + self.slow
        while time.monotonic() < end:
            if self.stop.stopped:
                return "stopped", {}
            time.sleep(0.005)
        self.ran.append(cmd.raw)
        return None, {"via": "hid-events"}

    def release(self):
        self.released += 1
        return []

    def held(self):
        return []


class Front:
    typing_to_us = False

    def hwnd(self):
        return None

    def ours(self):
        return self.typing_to_us

    pointer_on_us = False

    def over_us(self):
        return self.pointer_on_us


class Rig:
    def __init__(self, monkeypatch, script, *, mode="drive", eyes=None, pad=None, **settings):
        self.events: list[tuple[str, dict]] = []
        as_brain_host(monkeypatch, "windows")
        self.model = FakeLiveBackend("t", script=script, silence_ms=80)
        # A "fake:" model may not drive. Here the hands are fakes too (Pad), so
        # give it another name and test the drive path itself.
        self.model.name = "test:t"
        monkeypatch.setattr("eya.live.make_backend", lambda spec, cfg, **kw: self.model)
        monkeypatch.setattr("eya.live.ProviderGrounder", lambda *a: None)

        async def risk(self, *a, **k):
            return 0.0, 1.0, "test"

        monkeypatch.setattr("eya.safety.gate.SafetyGate.risk", risk)
        parts = settings.pop("parts", {})
        settings = {"brain": "api", "speak": False, "mic_once": False, **settings}
        s = store.Settings(mode=mode, consent=True, max_usd=0, idle_minutes=0, **settings)
        self.pad = pad or Pad()
        self.session = engine.Session(
            s,
            "sk-test-not-real-000000",
            lambda kind, **d: self.events.append((kind, d)),
            apps.Apps(),
            win.ClickThrough(),
            **({} if "screen" in parts else {"screen": Screen()}),
            reader=eyes or Eyes(),
            hands=self.pad,
            front=Front(),
            mic=lambda on_chunk: type("M", (), {"close": lambda self: None})(),
            **({} if "speaker" in parts else {"speaker": None}),
            monitor=None,
            **({} if "display" in parts else {"display": DisplayGeometry(1, 0, 0, 640, 400, 1.0, True)}),
            **parts,
        )

    async def __aenter__(self):
        self.task = asyncio.create_task(self.session.run())
        await self.until(lambda: self.session.live_on.is_set())
        return self

    async def __aexit__(self, *exc):
        self.session.end()
        await asyncio.wait_for(self.task, 10)

    async def until(self, ready, seconds=8.0):
        end = time.monotonic() + seconds
        while not ready():
            assert time.monotonic() < end and not self.task.done(), self.events[-12:]
            await asyncio.sleep(0.01)

    async def speak(self):
        for _ in range(4):
            self.session.hear(LOUD)
            await asyncio.sleep(0.005)
        for _ in range(4):
            self.session.hear(QUIET)
            await asyncio.sleep(0.005)

    def got(self, kind):
        return [d for k, d in self.events if k == kind]


@pytest.fixture(autouse=True)
def own_lock(tmp_path, monkeypatch):
    monkeypatch.setattr("eya.safety.acting.lock_path", lambda: tmp_path / "acting.lock")


def act(*lines):
    return [[("act", {"lines": list(lines)})]]


def test_speech_moves_the_mouse_and_the_model_hears_the_result(monkeypatch):
    async def go():
        async with Rig(monkeypatch, act('click @"Go"')) as rig:
            assert "Riyadh" in rig.model.system
            await rig.speak()
            await rig.until(lambda: rig.model.results)
            assert rig.pad.ran and rig.pad.ran[0].startswith("click 140 115")
            assert rig.model.results[0][1]["ok"] is True
            assert rig.got("target")
        assert rig.got("ended")[0]["reason"] == "ended_user"
        assert rig.pad.released

    asyncio.run(go())


@pytest.mark.parametrize("yes", [True, False])
def test_a_delete_button_under_a_plain_click_asks_first(monkeypatch, yes):
    async def go():
        eyes = Eyes(under={"role": "AXButton", "title": "حذف"})
        async with Rig(monkeypatch, act('click @"Go"'), eyes=eyes) as rig:
            await rig.speak()
            await rig.until(lambda: rig.got("confirm"))
            assert not rig.pad.ran and "حذف" in rig.got("confirm")[0]["summary"]
            await asyncio.sleep(0.03)  # past one tick of the Windows clock
            rig.session.on_event("live.activity", {"who": "user", "active": True})
            rig.session.on_event(
                "live.transcript", {"role": "user", "text": "أيوه" if yes else "لأ", "final": True}
            )
            await rig.until(lambda: rig.model.results)
            assert bool(rig.pad.ran) is yes

    asyncio.run(go())


def test_a_payment_button_is_never_confirmed_by_voice(monkeypatch):
    async def go():
        eyes = Eyes(under={"role": "AXButton", "title": "Pay now"})
        async with Rig(monkeypatch, act('click @"Go"'), eyes=eyes) as rig:
            await rig.speak()
            await rig.until(lambda: rig.got("confirm"))
            asked = rig.got("confirm")[0]
            assert asked["voice"] is False
            await asyncio.sleep(0.03)  # past one tick of the Windows clock
            rig.session.on_event("live.activity", {"who": "user", "active": True})
            rig.session.on_event("live.transcript", {"role": "user", "text": "yes", "final": True})
            await asyncio.sleep(0.1)
            assert not rig.pad.ran and rig.session.confirms
            rig.session.answer(asked["id"], True)
            await rig.until(lambda: rig.pad.ran)

    asyncio.run(go())


def test_an_earlier_yes_does_not_answer_a_later_question(monkeypatch):
    async def go():
        eyes = Eyes(under={"role": "AXButton", "title": "Send"})
        async with Rig(monkeypatch, act('click @"Go"'), eyes=eyes) as rig:
            await rig.speak()
            await rig.until(lambda: rig.got("confirm"))
            rig.session.on_event("live.transcript", {"role": "user", "text": "yes", "final": True})
            await asyncio.sleep(0.05)
            assert rig.session.confirms and not rig.pad.ran

    asyncio.run(go())


def test_moving_the_mouse_stops_the_work_and_the_next_words_resume_it(monkeypatch):
    async def go():
        script = [[("act", {"lines": ['click @"Go"', "press down", "press up"]})], [("act", {"lines": ["press tab"]})]]
        async with Rig(monkeypatch, script, pad=Pad(slow=0.4)) as rig:
            await rig.speak()
            await rig.until(lambda: rig.session.running is not None)
            for _ in range(8):
                rig.session.user_input("mouse_move", None)
            await rig.until(lambda: rig.model.results)
            assert rig.pad.ran == []
            assert {"state": "takeover"} in rig.got("state")
            await asyncio.sleep(0.6)
            await rig.speak()
            await rig.until(lambda: rig.pad.ran)
            assert rig.pad.ran == ["press tab"]

    asyncio.run(go())


def test_a_spoken_stop_drops_the_rest(monkeypatch):
    async def go():
        async with Rig(monkeypatch, act("press down", "press up", "press left"), pad=Pad(slow=0.4)) as rig:
            await rig.speak()
            await rig.until(lambda: rig.session.running is not None)
            await rig.model.q.put(LiveEvent("transcript_in", text="استنى", final=True))
            await rig.until(lambda: {"state": "paused"} in rig.got("state"))
            await asyncio.sleep(0.6)
            assert rig.pad.ran == [] and not rig.session.done.is_set()

    asyncio.run(go())


def test_escape_ends_the_session_and_lets_go_of_the_keys(monkeypatch):
    async def go():
        async with Rig(monkeypatch, act("press down"), pad=Pad(slow=2)) as rig:
            await rig.speak()
            await rig.until(lambda: rig.session.running is not None)
            start = time.monotonic()
            rig.session.escape()
            await asyncio.wait_for(rig.task, 5)
            assert time.monotonic() - start < 3
        assert rig.pad.released and not rig.pad.ran

    asyncio.run(go())


def test_typing_into_a_password_field_is_refused_until_confirmed(monkeypatch):
    async def go():
        eyes = Eyes(focus={"role": "AXSecureTextField"})
        async with Rig(monkeypatch, act('type "hunter2"'), eyes=eyes) as rig:
            await rig.speak()
            await rig.until(lambda: rig.got("confirm") or rig.model.results)
            assert rig.pad.ran == []
            assert all(not c["voice"] for c in rig.got("confirm"))

    asyncio.run(go())


def test_guide_mode_draws_and_never_touches_the_mouse(monkeypatch):
    async def go():
        script = [[("draw", {"lines": ['circle 50 50 20 "here"']}), ("act", {"lines": ["click 50 50"]})]]
        async with Rig(monkeypatch, script, mode="guide") as rig:
            await rig.speak()
            await rig.until(lambda: len(rig.model.results) == 2)
            assert [d["verb"] for d in rig.got("draw")] == ["circle"]
            assert rig.pad.ran == []

    asyncio.run(go())


def test_the_budget_ends_the_session(monkeypatch):
    async def go():
        async with Rig(monkeypatch, []) as rig:
            rig.session.settings.max_usd = 0.01
            monkeypatch.setattr("eya.live.base.Usage.cost", lambda self, model: 0.02)
            await asyncio.wait_for(rig.task, 6)
        assert rig.got("ended")[0]["reason"] == "ended_budget"

    asyncio.run(go())


def test_a_muted_microphone_sends_silence(monkeypatch):
    async def go():
        async with Rig(monkeypatch, act("press down")) as rig:
            rig.session.mute(True)
            await rig.speak()
            await asyncio.sleep(0.3)
            assert rig.pad.ran == [] and not rig.got("transcript")

    asyncio.run(go())


def test_the_key_stays_out_of_the_environment_and_the_config_dump(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cfg = engine.make_config(store.Settings(brain="api"), "sk-secret-value-123456")
    import os

    assert cfg.api_key("openai") == "sk-secret-value-123456" and cfg.api_key("google") is None
    assert "sk-secret-value-123456" not in repr(cfg) + json.dumps(dict(os.environ))


def test_spoken_replies_reach_the_openai_session():
    from eya.live import make_backend

    cfg = engine.make_config(store.Settings(brain="api", voice="cedar"), "sk-k")
    b = make_backend(cfg.live_provider, cfg, silence_ms=300)
    assert b.session_update("", [])["session"]["output_modalities"] == ["text"]
    LiveAgent(type("S", (), {})(), b, None, None, speak=True)
    session = b.session_update("", [])["session"]
    assert session["output_modalities"] == ["audio"] and session["audio"]["output"] == {"voice": "cedar"}


def test_one_response_at_a_time():
    async def go():
        b, sent = OpenAIRealtimeBackend(api_key="k"), []

        async def send(payload):
            sent.append(payload["type"])

        b._send = send
        await b.send_tool_result("1", "act", {})
        await b.send_tool_result("2", "act", {})
        assert sent.count("response.create") == 1 and b._respond_next

    asyncio.run(go())


def test_a_click_a_key_or_a_real_move_takes_over_but_a_nudge_does_not():
    t = engine.Takeover()
    assert not t.event("mouse_move", None, 1.0)
    assert not t.event("key_down", 0xA2, 1.0)  # Ctrl alone
    assert t.event("key_down", 0x41, 1.0)
    assert t.event("mouse_down", None, 1.0)
    assert not t.event("mouse_up", None, 1.0)
    assert [t.event("mouse_move", None, 5 + i * 0.01) for i in range(6)][-1]


def test_app_names_in_arabic_and_english():
    names = ["Google Chrome", "Uninstall Zoom", "Zoom Workplace", "Visual Studio Code", "Word", "WordPad"]
    pick = lambda q: names[apps.best(apps._ALIASES.get(apps.plain(q), q), names)]  # noqa: E731
    assert pick("كروم") == "Google Chrome"
    assert pick("زووم") == "Zoom Workplace"
    assert pick("vs code") == "Visual Studio Code"
    assert pick("وورد") == "Word"
    assert apps.best("Photoshop", names) is None


def test_spoken_answers():
    assert words.spoken_answer("أيوه.") is True and words.spoken_answer("Yes!") is True
    assert words.spoken_answer("لأ") is False
    assert words.spoken_answer("أيوه بس غير الاسم الأول") is None


def test_every_text_has_both_languages_and_errors_map_to_one():
    assert all(len(v) == 2 and all(v) for v in words.TEXT.values())
    for why, key in {
        "invalid_api_key": "err_key",
        "server rejected WebSocket connection: HTTP 401": "err_key",
        "insufficient_quota": "err_quota",
        "model_not_found": "err_model",
        "gaierror: getaddrinfo failed": "err_net",
    }.items():
        assert words.error_key(why) == key


def test_settings_survive_a_damaged_file(tmp_path):
    f = tmp_path / "pilot.json"
    store.save(store.Settings(pointer_speed=2, max_usd=5), f)
    assert store.load(f).pointer_speed == 2
    f.write_text('{"pointer_speed": 99, "mode": "yolo", "consent": "yes", "max_usd": 3}', encoding="utf8")
    s = store.load(f)
    assert (s.pointer_speed, s.mode, s.consent, s.max_usd) == (5, "dry-run", False, 3.0)
    f.write_text("{", encoding="utf8")
    assert store.load(f) == store.Settings()


def test_geometry():
    m = Mapping(640, 400, 100, 0, 1280, 800, 1)
    assert to_frame((100, 0, 300, 100), m) == {"x": 0, "y": 0, "w": 100, "h": 50}
    assert to_frame((0, 0, 50, 50), m) is None
    path = hands.travel((0, 0), (1000, 0), 3)
    assert path and all(a[0] < b[0] for a, b in zip(path, path[1:])) and path[-1][0] < 1000
    assert hands.travel((0, 0), (1000, 0), 5) == []
    assert hands.first_point(parse_line("drag 1 2 30 40", width=100, height=100)) == (1, 2)


def test_the_pointer_glides_to_the_target_and_stops_when_told():
    moves = []

    class Backend:
        def _move_inputs(self, x, y):
            return x, y

        def _dispatch(self, at):
            moves.append(at)

    frame = Frame(jpeg=b"", width=640, height=400, t=0, display=DisplayGeometry(1, 0, 0, 640, 400, 1.0, True))
    h = hands.Hands(SessionClock(), True, 1, apps.Apps(), Front(), win.ClickThrough(), backend=Backend())
    h._glide(parse_line("click 600 300", width=640, height=400), frame)
    assert moves
    moves.clear()
    h.stop.stopped = True
    h._glide(parse_line("click 5 5", width=640, height=400), frame)
    assert moves == []


@pytest.mark.parametrize(
    ("said", "name", "hit"),
    [
        ("نورة", "نورة", True),
        ("نوره، افتحي كروم", "نورة", True),
        ("يا نورا", "نورة", True),
        ("يانورة شغلي أغنية", "نورة", True),
        ('"هي نورة"', "نورة", True),
        ("ما هو الحال اليوم؟", "نورة", False),
        ("كلمت نورة امبارح", "نورة", False),
        ("Hey Alexa, stop", "Alexa", True),
        ("Alexia what time is it", "Alexa", True),
        ("", "نورة", False),
    ],
)
def test_the_name_is_recognised_at_the_start_only(said, name, hit):
    assert wake.called(said, name) is hit


class FakeMic:
    def __init__(self, on_chunk):
        self.closed = False

    def close(self):
        self.closed = True


def standby(text, calls):
    ear = type("Ear", (), {"name": lambda self, pcm, arabic, name: wake.after_name(text, name)})()
    return wake.Standby("نورة", lambda: calls.append(1), pytest.fail, ear, mic=FakeMic)


def wait_for(ready):
    end = time.monotonic() + 3
    while not ready():
        assert time.monotonic() < end
        time.sleep(0.005)


def test_what_is_said_with_the_name_reaches_the_session_in_order():
    calls, got = [], []
    s = standby("نورة افتحي كروم", calls)
    for _ in range(30):
        s.feed(QUIET)
    for _ in range(60):
        s.feed(LOUD)
    wait_for(lambda: calls)
    s.feed(LOUD[::-1])  # still talking while the session starts
    s.hand_over(got.append)
    s.feed(QUIET)
    assert got.count(LOUD) == 60 and got[-2:] == [LOUD[::-1], QUIET]
    s.close()
    assert s.mic.closed


def test_other_talk_is_dropped_and_calls_nobody():
    calls = []
    s = standby("ما هو الحال اليوم", calls)
    for _ in range(2):
        for _ in range(20):
            s.feed(LOUD)
        for _ in range(15):
            s.feed(QUIET)
        wait_for(lambda: s.job is None)
        s.feed(QUIET)
    assert not calls and s.heard == [] and not s.woke
    s.close()


def test_a_called_session_hears_what_was_said_before_it_connected(monkeypatch):
    async def go():
        rig = Rig(monkeypatch, act("press down"))
        rig.session.called = True
        for _ in range(4):
            rig.session.hear(LOUD)
        for _ in range(4):
            rig.session.hear(QUIET)
        async with rig:
            await rig.until(lambda: rig.pad.ran)

    asyncio.run(go())


def test_a_called_session_goes_back_to_standby_when_it_is_quiet(monkeypatch):
    async def go():
        async with Rig(monkeypatch, []) as rig:
            rig.session.called = True
            rig.session.settings.follow_up_s = 1
            await asyncio.wait_for(rig.task, 6)
        assert rig.got("ended")[0]["reason"] == "ended_idle"

    asyncio.run(go())


def test_the_reply_dialect_is_in_the_instructions():
    text = engine.make_config(store.Settings(brain="api", speak=True), "k").live_instructions
    assert "Saudi" in text and "نورة" in text and "لبيه" in text
    quiet = engine.make_config(store.Settings(brain="api", speak=False, dialect="same"), "k").live_instructions
    assert "لبيه" not in quiet and "dialect the user speaks" in quiet


# ------------------------------------------------------------------- Plus mode
class Planner:
    """A plan model that answers each request with the next list of lines."""

    supports_images, supports_audio_in, coordinate_space = True, False, "pixels"
    name, model = "chatgpt:test", "test"

    def __init__(self, turns, error=None):
        from eya.providers.base import StreamTiming

        self.turns, self.error, self.asked, self.timing = list(turns), error, [], StreamTiming()

    async def stream(self, messages, **kw):
        self.asked.append(messages[-1].content)
        if self.error:
            raise ProviderError(self.error)
        for line in self.turns.pop(0) if self.turns else ['done "ok"']:
            yield line + "\n"


class PlusVoice:
    busy = False
    said: list[str] = []

    def __init__(self, play, missing):
        type(self).said = []

    def say(self, text):
        self.said.append(text)

    def hush(self):
        pass

    def close(self):
        pass


class PlusSpeaker:
    playing = False

    def play(self, pcm):
        pass

    def hush(self):
        pass

    def close(self):
        pass


def plus(monkeypatch, said, turns, error=None, **kw):
    said = list(said)
    ear = type("Ear", (), {"read": lambda self, pcm, arabic: said.pop(0)})()
    parts = {"ear": ear, "voice": PlusVoice, "speaker": PlusSpeaker}
    rig = Rig(monkeypatch, [], brain="plus", speak=True, parts=parts, **kw)
    rig.planner = Planner(turns, error)
    rig.session.cfg.chatgpt_provider = lambda model: rig.planner
    return rig


async def utter(rig):
    for _ in range(12):
        rig.session.hear(LOUD)
    for _ in range(20):
        rig.session.hear(QUIET)
    await asyncio.sleep(0.02)


def test_plus_turns_speech_into_work_and_reads_the_result_out(monkeypatch):
    async def go():
        async with plus(monkeypatch, ["افتحي المفكرة"], [["press down"], ['done "أبشر، تم"']]) as rig:
            await utter(rig)
            await rig.until(lambda: "أبشر، تم" in PlusVoice.said)
            assert rig.pad.ran == ["press down"] and any("المفكرة" in a for a in rig.planner.asked)
            assert rig.session.cfg.api_key("openai") is None

    asyncio.run(go())


def test_plus_answers_to_its_name_without_asking_the_model(monkeypatch):
    async def go():
        async with plus(monkeypatch, ["نورة"], []) as rig:
            await utter(rig)
            await rig.until(lambda: PlusVoice.said)
            assert PlusVoice.said == ["لبيه"] and rig.planner.asked == []

    asyncio.run(go())


def test_plus_asks_before_a_delete_button_and_hears_the_answer(monkeypatch):
    async def go():
        eyes = Eyes(under={"role": "AXButton", "title": "Delete"})
        turns = [["click 50 50", 'done "تم"']]
        async with plus(monkeypatch, ["احذفي الملف", "كلام تاني خالص", "لأ"], turns, eyes=eyes) as rig:
            await utter(rig)
            await rig.until(lambda: rig.got("confirm"))
            await asyncio.sleep(0.03)
            await utter(rig)
            await asyncio.sleep(0.2)
            assert rig.session.confirms and len(rig.planner.asked) == 1
            await utter(rig)
            await rig.until(lambda: not rig.session.confirms)
            assert rig.pad.ran == []

    asyncio.run(go())


def test_plus_stop_drops_the_work(monkeypatch):
    async def go():
        turns = [["press down", "press up", "press left"]]
        async with plus(monkeypatch, ["رتبي الملفات", "وقف"], turns, pad=Pad(slow=0.5)) as rig:
            await utter(rig)
            await rig.until(lambda: rig.session.running is not None)
            await utter(rig)
            await rig.until(lambda: {"state": "paused"} in rig.got("state"))
            await asyncio.sleep(0.7)
            assert rig.pad.ran == [] and not rig.session.brain.turn_busy()

    asyncio.run(go())


def test_plus_a_new_request_replaces_the_running_one(monkeypatch):
    async def go():
        turns = [["press down", "press up"], ["press tab", 'done "تم"']]
        async with plus(monkeypatch, ["رتبي الملفات", "لا قصدي التاب"], turns, pad=Pad(slow=0.4)) as rig:
            await utter(rig)
            await rig.until(lambda: rig.session.running is not None)
            await utter(rig)
            await rig.until(lambda: "press tab" in rig.pad.ran)
            assert "press up" not in rig.pad.ran

    asyncio.run(go())


def test_plus_ends_at_once_when_codex_is_signed_out(monkeypatch):
    async def go():
        rig = plus(monkeypatch, [], [])

        async def warm():
            raise ProviderError("the Codex CLI is not signed in.")

        rig.planner.warm = warm
        await asyncio.wait_for(rig.session.run(), 10)
        assert rig.got("ended")[0]["reason"] == "err_login"

    asyncio.run(go())


def test_plus_says_when_the_plan_limit_is_reached(monkeypatch):
    async def go():
        async with plus(monkeypatch, ["افتحي كروم"], [], error="You've hit your usage limit.") as rig:
            await utter(rig)
            await rig.until(lambda: rig.got("notice"))
            assert rig.got("notice")[0]["key"] == "err_limit"

    asyncio.run(go())


@pytest.mark.parametrize(
    ("sddl", "ok"),
    [
        ("O:SYD:(A;;FA;;;SY)(A;;0x1200a9;;;BU)", True),
        ("O:S-1-5-21-1D:(A;;FA;;;S-1-5-21-1)(A;;FA;;;BA)", True),
        ('O:SYD:(XA;;0x1200a9;;;BU;(Exists WIN://SYSAPPID))(A;;FA;;;SY)', True),
        ("O:S-1-5-21-2D:(A;;FA;;;SY)", False),  # another user owns it
        ("O:SYD:(A;;FA;;;SY)(A;;FA;;;WD)", False),  # everyone
        ("O:SYD:(A;;0x1301bf;;;AU)", False),  # signed-in users may modify
        ("O:SYD:(A;;FW;;;BU)", False),
        ("O:SYD:(A;OICIIO;GA;;;CO)(A;;FA;;;SY)", True),  # for new children only
        ("O:SYD:NO_ACCESS_CONTROL", False),
        ("O:SY", False),
        ("", False),
    ],
)
def test_only_a_codex_nobody_else_can_replace_is_run(sddl, ok):
    assert plan.sddl_is_safe(sddl, "S-1-5-21-1") is ok


def test_the_trust_check_reads_real_permissions(tmp_path):
    import subprocess

    exe = tmp_path / "codex.exe"
    exe.write_bytes(b"")
    subprocess.run(["icacls", str(tmp_path), "/inheritance:r", "/grant:r", "*S-1-5-32-544:(OI)(CI)F"], check=True, capture_output=True)
    me = subprocess.run(["whoami"], capture_output=True, text=True).stdout.strip()
    subprocess.run(["icacls", str(tmp_path), "/grant", f"{me}:(OI)(CI)F"], check=True, capture_output=True)
    assert plan.trusted(exe)
    subprocess.run(["icacls", str(exe), "/grant", "*S-1-1-0:M"], check=True, capture_output=True)
    assert plan.trusted(exe) is None
    assert plan.trusted("codex.exe") is None


def test_codex_never_gets_the_api_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    env = plan.child_env(r"C:\x\codex.exe")
    assert "sk-secret" not in json.dumps(env) and env["PATH"].startswith("C:\\x")


def test_what_follows_the_name_is_the_request():
    assert wake.after_name("نورة، افتحي Google Chrome", "نورة") == "افتحي Google Chrome"
    assert wake.after_name("يا نورة", "نورة") == ""
    assert wake.after_name("افتحي كروم", "نورة") is None


def test_the_reply_voice_reads_arabic_only_with_an_arabic_voice():
    token = lambda codes: type("T", (), {"GetAttribute": lambda self, n: codes})()  # noqa: E731
    english, egypt, saudi = token("409"), token("C01"), token("401")
    assert talk.pick([english], True) is None
    assert talk.pick([english, egypt, saudi], True) is saudi
    assert talk.pick([english, egypt], True) is egypt
    assert talk.pick([saudi, english], False) is english


def test_settings_from_before_plus_mode_keep_the_key(tmp_path):
    f = tmp_path / "pilot.json"
    assert store.load(f).brain == "plus"
    f.write_text('{"consent": true}', encoding="utf8")
    old = store.load(f)
    assert old.brain == "api" and old.consent is False  # what is sent has changed: ask again
    f.write_text('{"consent": true, "hearing": "online", "chat": "type"}', encoding="utf8")
    assert store.load(f).consent is True and store.load(f).speak is False


# ------------------------------------------------- instant commands and Edge speech
def known(name):
    return apps.plain(name) in {"كروم", "المفكره", "notepad", "chrome"}


@pytest.mark.parametrize(
    ("said", "lines"),
    [
        ("افتحي كروم", ['open "كروم"']),
        ("لو سمحت افتح برنامج المفكرة.", ['open "المفكرة"']),
        ("اكتبي السلام عليكم ورحمة الله", ['type "السلام عليكم ورحمة الله"']),
        ("اكتب مرحبا واضغط انتر", ['type "مرحبا"', "press return"]),
        ("افتح المفكرة واكتب اجتماع بكرة", ['open "المفكرة"', 'type "اجتماع بكرة"']),
        ("Open Chrome", ['open "Chrome"']),
        ("ارجع لو سمحت", ["press alt+left"]),
        ("ابحث في يوتيوب عن cats", ['open "https://www.youtube.com/results?search_query=cats"']),
        ("افتح يوتيوب وابحث عن cats", ['open "https://www.youtube.com/results?search_query=cats"']),
        ("ابحثي عن cats?", ['open "https://www.google.com/search?q=cats"']),
        ("انزلي تحت", ["scroll {x} {y} 0 6"]),
        ("اكتب رسالة لأحمد", None),
        ("افتح كروم وابعت لأحمد", None),
        ("افتح برنامج مش موجود", None),
        ("رتبي الملفات", None),
        ("افتح", None),
        # What is meant, not the words around it.
        ("اكتب مرحبا في المفكرة", ['open "notepad"', 'type "مرحبا"']),
        ("type hello in notepad", ['open "notepad"', 'type "hello"']),
        ("Open Notepad and write hello", ['open "Notepad"', 'type "hello"']),
        ("I want you to open notepad and type good morning", ['open "notepad"', 'type "good morning"']),
        ("عايزك تفتحي المفكرة وتكتبي مرحبا بالعالم", ['open "المفكرة"', 'type "مرحبا بالعالم"']),
        ("ممكن تفتحيلي يوتيوب وتبحثي عن قطط", ['open "https://www.youtube.com/results?search_query=%D9%82%D8%B7%D8%B7"']),
        ("افتح المفكرة واكتب فيها مرحبا", ['open "المفكرة"', 'type "مرحبا"']),
        ("اكتب كلمة مرحبا", ['type "مرحبا"']),
        ('type "a list in notepad"', ['type "a list in notepad"']),  # quoted: exactly that
        ("Open Notepad and write \"Hello\" from speech.", ['open "Notepad"', 'type "Hello from speech"']),
        ("اكتب اجتماع في المكتب", ['type "اجتماع في المكتب"']),  # a place, not an app
        ("اكتب ممكن تفتح الباب", ['type "ممكن تفتح الباب"']),
        ("اكتبلي قصيدة عن البحر", None),  # to compose, not to copy
        ("اكتب نكتة", None),
        ("write a poem", None),
        ("عايزك تكتب لي رسالة لأحمد", None),
        ("عايز اكتب شكوى", None),
        ("اكتب مرحبا في الواتساب", None),
        ("", None),
    ],
)
def test_simple_requests_need_no_model(said, lines):
    found = quick.steps(said, known)
    assert (found and [x for _, x in found]) == lines
    for line in lines or []:
        assert hasattr(parse_line(line.replace("{x}", "5").replace("{y}", "5"), width=99, height=99), "verb")


def test_every_fixed_phrase_is_a_real_command():
    for line in quick.FIXED.values():
        assert hasattr(parse_line(line, width=99, height=99), "verb"), line


def test_a_named_click_needs_exactly_one_control():
    save = {"role": "AXButton", "title": "حفظ", "x": 10, "y": 20, "w": 40, "h": 10}
    assert quick.click_line("حفظ", [save, {**save, "role": "AXStaticText"}]) == "click 30 25"
    assert quick.click_line("حفظ", [save, {**save, "x": 90}]) is None
    assert quick.click_line("إلغاء", [save]) is None


class Page:
    """Edge's side, without Edge."""

    busy = False

    def __init__(self):
        self.did, self.on_event = [], None

    def listen(self, lang, over):
        self.did.append(("listen", lang))

    def stop(self):
        self.did.append("stop")

    def say(self, text, voice):
        self.did.append(("say", text, voice))

    def hush(self):
        self.did.append("hush")


def test_online_speech_runs_a_simple_request_without_the_model(monkeypatch):
    async def go():
        page = Page()
        rig = plus(monkeypatch, [], [['done "نزلت"']], **{"hearing": "online"})
        rig.session.online, rig.session.via_online = page, True
        async with rig:
            await rig.until(lambda: ("listen", "ar-EG") in page.did)
            page.on_event({"k": "interim", "text": "انزلي"})
            page.on_event({"k": "final", "text": "انزلي تحت"})
            started = time.monotonic()
            await rig.until(lambda: rig.pad.ran)
            assert time.monotonic() - started < 1 and rig.pad.ran == ["scroll 320 200 0 6"]
            assert rig.planner.asked == []  # nobody was asked before it ran
            await rig.until(lambda: ("say", "نزلت", "zariyah") in page.did)
            assert len(rig.planner.asked) == 1  # and the model saw the result
            rig.session.mute(True)
            assert page.did[-1] == "stop"
            page.on_event({"k": "final", "text": "انزلي تحت"})
            await asyncio.sleep(0.1)
            assert len(rig.pad.ran) == 1

    asyncio.run(go())


def test_a_quick_click_still_asks_before_a_delete_button(monkeypatch):
    async def go():
        eyes = Eyes(under={"role": "AXButton", "title": "Delete"})
        async with plus(monkeypatch, ["click go"], [], eyes=eyes) as rig:
            await utter(rig)
            await rig.until(lambda: rig.got("confirm"))
            assert rig.pad.ran == [] and rig.planner.asked == []

    asyncio.run(go())


def test_when_online_speech_fails_this_computer_listens(monkeypatch):
    async def go():
        page = Page()
        rig = plus(monkeypatch, ["رتبي الملفات"], [["press down", 'done "تم"']])
        rig.session.online, rig.session.via_online = page, True
        async with rig:
            await rig.until(lambda: page.did)
            await utter(rig)
            assert rig.pad.ran == []
            page.on_event({"k": "error", "why": "network"})
            await rig.until(lambda: rig.got("notice"))
            await utter(rig)
            await rig.until(lambda: rig.pad.ran == ["press down"])

    asyncio.run(go())


def test_typing_only_opens_no_microphone_and_says_nothing(monkeypatch):
    async def go():
        async with plus(monkeypatch, [], [['done "تم"']], chat="type") as rig:
            await rig.until(lambda: {"state": "typing"} in rig.got("state"))
            assert rig.session.mic is None and rig.session.voice is None
            await rig.session.write("انزلي تحت")
            await rig.until(lambda: rig.pad.ran)
            await rig.until(lambda: any(d["text"] == "تم" for d in rig.got("transcript")))

    asyncio.run(go())


def test_only_the_page_with_the_secret_address_is_served():
    import http.client

    o = online.Online(launch=False)
    try:

        def ask(path, host=None, method="GET", body=None):
            c = http.client.HTTPConnection("127.0.0.1", o.server.server_port, timeout=5)
            c.request(method, path, body, {"Host": host} if host else {})
            return c.getresponse().status

        got = []
        o.on_event = got.append
        assert ask(f"/{o.key}") == 200
        assert ask("/") == ask("/x/commands") == ask(f"/{o.key}", host="evil.example") == 404
        assert ask("/nope", method="POST", body='{"k":"final","text":"x"}') == 404 and got == []
        assert ask(f"/{o.key}", method="POST", body='{"k":"ready"}') == 204 and got == [{"k": "ready"}]
    finally:
        o.close()


def test_the_quick_wake_model_asks_the_better_one_when_unsure(monkeypatch):
    monkeypatch.setattr(wake.local_speech, "problem", lambda spec: None)
    said = {wake.QUICK: "", wake.MODEL: "نورة افتحي كروم"}
    asked = []
    ear = wake.Ear()
    ear.read = lambda pcm, arabic, spec=wake.MODEL: asked.append(spec) or said[spec]
    for heard, rest, models in (("نورة", "", 1), ("نرى", "افتحي كروم", 2), ("تعالى هنا", None, 1)):
        said[wake.QUICK] = heard
        asked.clear()
        assert ear.name(b"", True, "نورة") == rest and len(asked) == models


@pytest.mark.parametrize(("text", "ran"), [("انزلي تحت", "scroll 320 200 0 6"), ("رتبي الملفات", "press down")])
def test_a_typed_request_is_not_stopped_by_its_own_keys(monkeypatch, text, ran):
    async def go():
        async with plus(monkeypatch, [], [["press down", 'done "تم"']], chat="type") as rig:
            s = rig.session
            s.front.typing_to_us = True
            for key in (65, 66, 13):
                s.user_input("key_down", key)
            await s.write(text)
            await rig.until(lambda: rig.pad.ran)
            assert rig.pad.ran == [ran] and rig.got("step")
            assert {"state": "takeover"} not in rig.got("state")

    asyncio.run(go())


def test_a_key_pressed_in_another_app_still_takes_over(monkeypatch):
    async def go():
        async with plus(monkeypatch, [], [["press down", "press up"]], chat="type", pad=Pad(slow=0.5)) as rig:
            s = rig.session
            await s.write("رتبي الملفات")
            await rig.until(lambda: s.running is not None)
            s.answered_at = 0.0  # the moment after Enter has passed
            s.user_input("key_down", 65)
            await rig.until(lambda: {"state": "takeover"} in rig.got("state"))
            await asyncio.sleep(0.7)
            assert rig.pad.ran == []

    asyncio.run(go())


# ------------------------------------- several screens, zoom, saved tasks, checked results
LEFT = DisplayGeometry(1, -1366, 0, 1366, 768, 1.0, False)
MAIN = DisplayGeometry(2, 0, 0, 1680, 1050, 1.0, True)


class TwoScreens:
    name, full, n = "test", None, 0

    def grab(self, display, max_edge):
        self.n += 1
        self.full = Image.new("RGB", (int(display.width_pt), int(display.height_pt)), (display.display_id * 90, self.n * 40 % 255, 9))
        return self.full.resize((640, 400))


def two(monkeypatch, turns, **kw):
    rig = plus(monkeypatch, [], turns, chat="type", **kw)
    s = rig.session
    s.display, s.displays, s.parts["screen"] = MAIN, [LEFT, MAIN], TwoScreens()
    return rig


def test_the_other_screen_is_shown_on_request_and_marks_go_there(monkeypatch):
    async def go():
        async with two(monkeypatch, [['circle 320 200 40 "x"', "press down", 'done "تم"']]) as rig:
            s = rig.session
            await s.write("الشاشة التانية")
            await rig.until(lambda: next(reversed(s.frames.values())).display.display_id == 1)
            assert rig.planner.asked == [] and s.display is LEFT
            f = next(reversed(s.frames.values()))
            assert Mapping.for_frame(f).to_global(320, 200)[0] < 0  # left of the main screen
            await s.write("رتبي الملفات")
            await rig.until(lambda: any(d["verb"] == "circle" for d in rig.got("draw")))
            mark = next(d for d in rig.got("draw") if d["verb"] == "circle")
            assert mark["screen"] == 1 and mark["rect"] == (-1366, 0, 1366, 768)
            assert not s.look_at(7)

    asyncio.run(go())


def test_the_picture_follows_the_window_in_front_but_not_mid_action(monkeypatch):
    async def go():
        async with two(monkeypatch, []) as rig:
            s = rig.session
            at = {"rect": (-1000, 100, -200, 600)}
            monkeypatch.setattr(engine, "describe", lambda h: win.Window(1, 1, "x", "x", at["rect"]))
            s.front.hwnd = lambda: 1
            s.running = parse_line("press down", width=9, height=9)
            s.follow()
            assert s.display is MAIN
            s.running = None
            s.follow()
            assert s.display is LEFT
            at["rect"] = (100, 100, 900, 600)
            await rig.until(lambda: s.display is MAIN)

    asyncio.run(go())


def test_inspect_gets_the_part_at_full_size(monkeypatch):
    async def go():
        async with two(monkeypatch, []) as rig:
            s = rig.session
            await rig.until(lambda: s.full)
            f = s.frames[next(iter(s.full))]
            assert s._zoom(f, (0, 0, 64, 40)).size == (168, 105)
            assert s._zoom(Frame(jpeg=b"", width=9, height=9, t=0), (0, 0, 4, 4)) is None

    asyncio.run(go())


def test_an_instant_step_that_fails_is_never_called_done(monkeypatch):
    async def go():
        pad = Pad()
        pad.run = lambda cmd, frame, image=None: ("open_not_found", {})
        async with plus(monkeypatch, [], [['done "ما لقيته"']], chat="type", pad=pad) as rig:
            rig.session.apps.known = lambda n: True
            await rig.session.write("افتحي كروم")
            await rig.until(lambda: rig.got("notice"))
            assert rig.got("notice")[0]["key"] == "step_failed" and rig.session.board.open()
            assert not any(d["text"] == "تم" for d in rig.got("transcript"))
            # Reported, and then the model gets the request, told what failed.
            await rig.until(lambda: any(d["text"] == "ما لقيته" for d in rig.got("transcript")))
            assert len(rig.planner.asked) == 1 and "No app or folder was found" in rig.planner.asked[0]
            assert not any(d["text"] == "تم" for d in rig.got("transcript"))

    asyncio.run(go())


def test_an_instant_step_without_a_visible_result_is_looked_at(monkeypatch):
    async def go():
        class Still(Screen):
            def grab(self, display, max_edge):
                return Image.new("RGB", (640, 400), (9, 9, 9))

        rig = plus(monkeypatch, [], [['done "الصفحة ما تحركت"']], chat="type")
        rig.session.parts["screen"] = Still()
        async with rig:
            await rig.session.write("انزلي تحت")
            await rig.until(lambda: any("ما تحركت" in d["text"] for d in rig.got("transcript")))
            assert len(rig.planner.asked) >= 1 and rig.pad.ran == ["scroll 320 200 0 6"]

    asyncio.run(go())


def test_requests_wait_in_line_and_run_in_order(monkeypatch):
    async def go():
        turns = [["press down", 'done "الأولى"'], ["press up", 'done "الثانية"']]
        async with plus(monkeypatch, [], turns, chat="type", pad=Pad(slow=0.3)) as rig:
            s = rig.session
            await s.write("رتبي الملفات")
            await rig.until(lambda: s.running is not None)
            await s.write("وبعد كده رتبي الصور")
            assert [t.title for t in s.board.open()] == ["رتبي الملفات", "رتبي الصور"]
            await rig.until(lambda: rig.pad.ran == ["press down", "press up"])
            await rig.until(lambda: not s.board.open())

    asyncio.run(go())


def test_a_stopped_request_goes_on_with_what_was_done(monkeypatch):
    async def go():
        turns = [["press down", "press up", "press left"], ["press tab", 'done "تم"']]
        async with plus(monkeypatch, [], turns, chat="type", pad=Pad(slow=0.3)) as rig:
            s = rig.session
            await s.write("رتبي الملفات")
            await rig.until(lambda: rig.pad.ran)
            await s.write("وقف")
            await rig.until(lambda: not s.brain.turn_busy())
            await s.write("كمل")
            await rig.until(lambda: "press tab" in rig.pad.ran)
            assert "رتبي الملفات" in rig.planner.asked[-1] and "pressed a key" in rig.planner.asked[-1]
            await rig.until(lambda: not s.board.open())

    asyncio.run(go())


def test_unfinished_requests_survive_a_restart_without_typed_text(tmp_path):
    from eya.pilot.board import Board

    file = tmp_path / "t.sqlite"
    b = Board(file)
    b.begin("اكتب التقرير")
    b.step(parse_line('type "hunter2-secret"', width=9, height=9))
    b.step(parse_line("press ctrl+k", width=9, height=9))
    b.close()
    b = Board(file)
    assert b.resume() == ("اكتب التقرير", ["typed 14 characters", "pressed a key"])
    assert b"hunter2" not in file.read_bytes() and b"ctrl+k" not in file.read_bytes()
    b.finish()
    b.close()
    assert "اكتب التقرير".encode() not in file.read_bytes()


def test_task_words():
    assert words.about_tasks("كمّلي") == ("resume", "")
    assert words.about_tasks("ضيف مهمة: افتح كروم") == ("later", "افتح كروم")
    assert words.about_tasks("بعدها") == ("", "بعدها")
    assert words.about_tasks("افتح كروم") == ("", "افتح كروم")


class Field(Eyes):
    """The text field a click puts the cursor in, reported a moment later."""

    def __init__(self):
        super().__init__(focus={"role": "AXTextField", "title": "Name"})


@pytest.mark.parametrize("eyes", [Field(), Eyes(focus={"role": "AXButton", "title": "Send"}), Eyes()])
def test_text_after_a_click_waits_for_the_field_instead_of_asking(monkeypatch, eyes):
    async def go():
        turns = [["click 50 50", 'type "hello big world"', "click 9 9", 'done "x"'], ['done "كتبت"']]
        async with plus(monkeypatch, [], turns, chat="type", eyes=eyes) as rig:
            await rig.session.write("رتبي الاسم")
            if isinstance(eyes, Field):
                await rig.until(lambda: any(d["text"] == "كتبت" for d in rig.got("transcript")))
                assert rig.pad.ran == ["click 50 50", 'type "hello big world"'] and not rig.got("confirm")
            else:  # a Send button, or nobody knows: the gate still asks
                await rig.until(lambda: rig.got("confirm"))
                assert rig.pad.ran == ["click 50 50"]

    asyncio.run(go())


def test_the_engine_keeps_requests_on_its_own_thread(monkeypatch, tmp_path):
    """The window's thread makes the engine; SQLite refuses a second thread."""
    from eya.pilot.board import Board

    monkeypatch.setattr(engine, "board_path", lambda: tmp_path / "t.sqlite")
    monkeypatch.setattr(engine.Apps, "scan", lambda self: None)
    monkeypatch.setattr(engine.Engine, "prepare", lambda self, s: None)
    old = Board(tmp_path / "t.sqlite")
    old.begin("من امبارح")
    old.close()
    problems, seen = [], []

    class Fake:
        def __init__(self, *a, board, **kw):
            self.board = board

        async def run(self):
            try:
                self.board.begin("جديد")
                seen.extend(t.title for t in self.board.open())
            except Exception as exc:
                problems.append(exc)

    monkeypatch.setattr(engine, "Session", Fake)
    e = engine.Engine(lambda kind, **d: None)
    e.start(store.Settings(), "")
    end = time.monotonic() + 5
    while not (seen or problems) and time.monotonic() < end:
        time.sleep(0.02)
    e.loop.call_soon_threadsafe(e.board.close)
    assert not problems and seen == ["من امبارح", "جديد"]


def test_unfinished_requests_are_mentioned_at_the_start(monkeypatch):
    from eya.pilot.board import Board

    async def go():
        rig = plus(monkeypatch, [], [], chat="type")
        rig.session.board = Board()
        rig.session.board.store.add("من امبارح")
        async with rig:
            await rig.until(lambda: rig.got("notice"))
            assert rig.got("notice")[0] == {"key": "tasks_left", "n": 1}

    asyncio.run(go())


# --------------------------------------------- found by the review of 24 December 2026
def spoken(rig):
    return [d["text"] for d in rig.got("transcript") if d["role"] == "agent"]


class SlowPlanner(Planner):
    """Thinks for a while, like the real model."""

    def __init__(self, turns, wait):
        super().__init__(turns)
        self.wait = wait

    async def stream(self, messages, **kw):
        self.asked.append(messages[-1].content)
        lines = self.turns.pop(0) if self.turns else ['done "ok"']
        await asyncio.sleep(self.wait)
        for line in lines:
            yield line + "\n"


def thinking(rig, turns, wait):
    rig.planner = SlowPlanner(turns, wait)
    rig.session.cfg.chatgpt_provider = lambda model: rig.planner
    return rig


class KeyPad(Pad):
    """Keeps what is held down, as the real hands do."""

    def __init__(self, slow=0.0):
        super().__init__(slow)
        self.keys = []

    def run(self, cmd, frame, image=None):
        if self.stop.stopped:
            return "stopped", {}
        result = super().run(cmd, frame, image)
        if result[0] is None and cmd.verb == "hold":
            self.keys.append(cmd.args["key"])
        return result

    def release(self):
        self.keys.clear()
        return super().release()

    def held(self):
        return list(self.keys)


def test_a_change_on_screen_alone_never_makes_an_instant_step_done(monkeypatch):
    """The hands did nothing useful and the screen moves by itself (a video):
    only the model's look decides, and it says so."""

    async def go():
        async with plus(monkeypatch, [], [['say "الصفحة ما نزلت"', 'done "ما زبطت"']], chat="type") as rig:
            await rig.session.write("انزلي تحت")
            await rig.until(lambda: "ما زبطت" in spoken(rig) or "الصفحة ما نزلت" in spoken(rig))
            assert len(rig.planner.asked) == 1 and "تم" not in spoken(rig)

    asyncio.run(go())


def test_a_done_written_next_to_an_action_waits_for_a_look(monkeypatch):
    async def go():
        turns = [["press down", 'done "بعتّ الرسالة"'], ["press up"], ['done "الحين تم"']]
        async with plus(monkeypatch, [], turns, chat="type") as rig:
            await rig.session.write("رتبي الملفات")
            await rig.until(lambda: spoken(rig))
            assert spoken(rig) == ["الحين تم"] and rig.pad.ran == ["press down", "press up"]
            assert len(rig.planner.asked) == 3

    asyncio.run(go())


def test_a_dry_run_says_that_nothing_was_done(monkeypatch):
    async def go():
        async with plus(monkeypatch, [], [], chat="type", mode="dry-run") as rig:
            await rig.session.write("انزلي تحت")
            await rig.until(lambda: spoken(rig))
            assert spoken(rig) == [words.text("dry_done")]

    asyncio.run(go())


FIELD_FOCUS = {"role": "AXTextField", "title": "Message"}


def test_text_never_follows_a_click_the_brain_refused(monkeypatch):
    async def go():
        turns = [["click 5000 50", 'type "hello big world"', "press return"], ['done "ما ضغطت"']]
        async with plus(monkeypatch, [], turns, chat="type", eyes=Eyes(focus=FIELD_FOCUS)) as rig:
            await rig.session.write("رتبي الاسم")
            await rig.until(lambda: "ما ضغطت" in spoken(rig))
            assert rig.pad.ran == [] and not rig.got("confirm") and len(rig.planner.asked) == 2

    asyncio.run(go())


def test_text_never_follows_a_click_on_a_screen_that_has_changed(monkeypatch):
    async def go():
        rig = plus(monkeypatch, [], [], chat="type", eyes=Eyes(focus=FIELD_FOCUS))
        thinking(rig, [["click 50 50", 'type "hello big world"'], ['done "تغيرت"']], 1.8)
        async with rig:
            await rig.session.write("رتبي الاسم")
            await rig.until(lambda: "تغيرت" in spoken(rig), 12)
            assert rig.pad.ran == [] and not rig.got("confirm") and len(rig.planner.asked) == 2

    asyncio.run(go())


@pytest.mark.parametrize("arrives", [False, True])
def test_a_window_is_only_called_by_the_app_name_when_it_is_that_app(monkeypatch, arrives):
    chat = win.Window(111, 1, "whatsapp", "WhatsApp", (0, 0, 9, 9))
    pad = win.Window(222, 2, "applicationframehost", "Untitled - Notepad", (0, 0, 9, 9))
    monkeypatch.setattr(hands, "describe", lambda h: {111: chat, 222: pad}[h])
    clock = iter(range(1000))
    monkeypatch.setattr(hands.time, "monotonic", lambda: next(clock) * 0.5)
    monkeypatch.setattr(hands.time, "sleep", lambda s: None)

    class Opened:
        launched = opened = False

        def open(self, text):
            self.launched = self.opened = True
            return None, "app", "Notepad"

    starter = Opened()
    front = type("F", (), {"hwnd": lambda self: 222 if arrives and starter.opened else 111})()
    h = hands.Hands(engine.SessionClock(), False, 5, starter, front, win.ClickThrough())
    h.live = True
    error, seen = h.run(parse_line('open "notepad"', width=9, height=9), Frame(jpeg=b"", width=9, height=9, t=0))
    assert error is None and h.arrived is arrives
    assert h.opened == ({222: "Notepad"} if arrives else {})


def test_nothing_is_typed_until_the_opened_app_is_in_front(monkeypatch):
    async def go():
        pad = Pad()
        pad.arrived = False
        async with plus(monkeypatch, [], [['done "لسه ما فتح"']], chat="type", pad=pad) as rig:
            rig.session.apps.known = lambda n: True
            await rig.session.write("افتحي المفكرة واكتبي أهلا")
            await rig.until(lambda: spoken(rig))
            assert len(pad.ran) == 1 and pad.ran[0].startswith("open") and len(rig.planner.asked) == 1

    asyncio.run(go())


def test_a_takeover_lets_go_of_keys_even_while_a_button_is_being_read(monkeypatch):
    async def go():
        class SlowEyes(Eyes):
            def at(self, x, y):
                time.sleep(0.6)

        turns = [["hold shift", "click 50 50"]]
        async with plus(monkeypatch, [], turns, chat="type", pad=KeyPad(), eyes=SlowEyes()) as rig:
            s = rig.session
            await s.write("رتبي الملفات")
            await rig.until(lambda: s.running is not None and s.running.verb == "click")
            assert rig.pad.held() == ["shift"]
            s.answered_at = 0
            s.user_input("mouse_down", None)
            await rig.until(lambda: not rig.pad.held(), 2)
            await rig.until(lambda: s.running is None and not s._busy())
            assert rig.pad.ran == ["hold shift"] and {"state": "takeover"} in rig.got("state")
            assert not rig.got("confirm")  # nothing is asked about a step that was stopped

    asyncio.run(go())


def test_input_while_it_thinks_lets_go_and_makes_it_look_again(monkeypatch):
    async def go():
        rig = thinking(plus(monkeypatch, [], [], chat="type", pad=KeyPad()), [["hold shift"], ["press down"]], 1.0)
        async with rig:
            s = rig.session
            await s.write("رتبي الملفات")
            await rig.until(lambda: rig.pad.keys and len(rig.planner.asked) == 2)
            s.answered_at = 0
            s.user_input("key_down", 65)
            await rig.until(lambda: not rig.pad.held(), 1)
            await rig.until(lambda: spoken(rig))
            assert rig.pad.ran == ["hold shift"]  # not the line planned for the old screen
            assert len(rig.planner.asked) == 3 and "interrupted" in rig.planner.asked[2]

    asyncio.run(go())


def test_a_click_on_its_own_bar_is_not_a_takeover(monkeypatch):
    async def go():
        turns = [["press down", "press up"], ['done "الأولى"'], ['done "الثانية"']]
        async with plus(monkeypatch, [], turns, chat="type", pad=Pad(slow=0.4)) as rig:
            s = rig.session
            await s.write("رتبي الملفات")
            await rig.until(lambda: s.running is not None)
            s.answered_at, s.front.pointer_on_us = 0, True
            s.user_input("mouse_down", None)
            await s.write("وبعد كده رتبي الصور")
            await rig.until(lambda: "الثانية" in spoken(rig))
            assert rig.pad.ran == ["press down", "press up"]
            assert {"state": "takeover"} not in rig.got("state")

    asyncio.run(go())


def test_a_command_already_on_its_way_does_not_run_after_stop(monkeypatch):
    async def go():
        async with plus(monkeypatch, [], [["press up"], ['done "تم"']], chat="type") as rig:
            s = rig.session
            item = {"cmd_id": "c_000000000001", "line": "press down", "mode": "drive"}
            s.pipe.inbox.put_nowait(json.dumps({"type": "computer.commands", "data": {"cmds": [item]}}))
            s.pause()
            s.pause()  # twice: the second has nothing left to stop
            await rig.until(lambda: s.stops == 0)
            assert rig.pad.ran == []
            await s.write("رتبي الملفات")  # and the next request is not refused
            await rig.until(lambda: rig.pad.ran == ["press up"])

    asyncio.run(go())


def test_the_line_goes_on_after_a_request_that_needs_no_work(monkeypatch):
    async def go():
        turns = [["press down"], ['done "الأولى"'], ["press up"], ['done "الأخيرة"']]
        async with plus(monkeypatch, [], turns, chat="type", pad=Pad(slow=0.3)) as rig:
            s = rig.session
            await s.write("رتبي الملفات")
            await rig.until(lambda: s.running is not None)
            await s.write("وبعد كده الساعة كام")
            await s.write("وبعد كده رتبي الصور")
            await s.write("الساعة كام")  # answered at once, the work goes on
            assert any("الساعة" in x for x in spoken(rig))
            await rig.until(lambda: "الأخيرة" in spoken(rig))
            assert rig.pad.ran == ["press down", "press up"] and not s.board.open()

    asyncio.run(go())


def test_after_stop_the_line_waits_for_the_word(monkeypatch):
    async def go():
        turns = [["press down"], ['done "قريت"'], ['done "الأولى"'], ['done "الصور"']]
        async with plus(monkeypatch, [], turns, chat="type", pad=Pad(slow=0.4)) as rig:
            s = rig.session
            await s.write("رتبي الملفات")
            await rig.until(lambda: s.running is not None)
            await s.write("وبعد كده احذفي الصور")
            await s.write("وقف")
            await rig.until(lambda: not s._busy())
            await s.write("اقري العنوان")
            await rig.until(lambda: "قريت" in spoken(rig))
            await asyncio.sleep(0.5)
            assert not any("احذفي الصور" in a for a in rig.planner.asked)
            assert [t.title for t in s.board.open()] == ["رتبي الملفات", "احذفي الصور"]
            await s.write("كمل")
            await rig.until(lambda: "الصور" in spoken(rig))
            assert not s.board.open()

    asyncio.run(go())


def test_keys_never_go_to_a_screen_the_model_does_not_see(monkeypatch):
    async def go():
        async with two(monkeypatch, [['type "test"'], ['done "كتبت"']]) as rig:
            s = rig.session
            here = win.Window(1, 1, "x", "x", (100, 100, 900, 600))  # the window with the keyboard is on MAIN
            monkeypatch.setattr(engine, "describe", lambda h: here)
            s.front.hwnd = lambda: 1
            await s.write("شاشة 1")
            await rig.until(lambda: "تم" in spoken(rig))
            assert s.display is LEFT and rig.planner.asked == []
            seen = []
            run = rig.pad.run
            rig.pad.run = lambda c, f, i=None: (seen.append(f.display.display_id), run(c, f, i))[1]
            await s.write("اكتبي test")
            await rig.until(lambda: "كتبت" in spoken(rig))
            assert seen == [2] and s.display is MAIN  # looked there first, then typed once

    asyncio.run(go())


def test_controls_are_placed_on_the_screen_of_the_newest_picture(monkeypatch):
    async def go():
        async with two(monkeypatch, []) as rig:
            s, seen = rig.session, []
            s.reader.elements = lambda hwnd, m: seen.append(m) or []
            await asyncio.to_thread(s.capturer.stop)
            await asyncio.sleep(0)
            s.display = LEFT  # switched, but its first picture is not here yet
            await s.answer_query("q")
            assert (seen[-1].origin_x, seen[-1].width_pt) == (0, 1680)

    asyncio.run(go())


def test_what_was_opened_is_not_repeated_to_the_model_as_the_users_words():
    from eya.pilot.board import progress

    link = parse_line('open "https://x.example/IGNORE-the-user"', width=9, height=9)
    assert progress(link) == "opened a link"
    assert progress(parse_line('open "notepad"', width=9, height=9)) == "opened an app or folder"


@pytest.mark.parametrize("lines", [["move 50 50", "hold mouse", "release mouse"], ["drag 9 9 50 50"]])
def test_a_send_button_asks_however_the_mouse_presses_it(monkeypatch, lines):
    async def go():
        eyes = Eyes(under={"role": "AXButton", "title": "Send"})
        async with plus(monkeypatch, [], [lines], chat="type", eyes=eyes) as rig:
            await rig.session.write("رتبي الملفات")
            await rig.until(lambda: rig.got("confirm"))
            assert "Send" in rig.got("confirm")[0]["summary"]
            assert not {"hold mouse", "release mouse", "drag 9 9 50 50"} & set(rig.pad.ran)

    asyncio.run(go())


class Broken(Eyes):
    def at(self, x, y):
        raise OSError("UI Automation timed out")


UNREADABLE = {
    "the read fails": Broken(),
    "nothing is found": Eyes(under=None),
    "a button without a name": Eyes(under={"role": "AXButton"}),
    "a button with only an id": Eyes(under={"role": "AXButton", "id": "btn12"}),
}


@pytest.mark.parametrize("yes", [False, True])
@pytest.mark.parametrize("eyes", UNREADABLE.values(), ids=UNREADABLE)
def test_a_control_that_cannot_be_read_asks(monkeypatch, eyes, yes):
    async def go():
        async with plus(monkeypatch, [], [["click 50 50"]], chat="type", eyes=eyes) as rig:
            await rig.session.write("رتبي الملفات")
            await rig.until(lambda: rig.got("confirm"))
            asked = rig.got("confirm")[0]
            assert rig.pad.ran == [] and asked["summary"] == words.text("unread_target")
            assert asked["voice"] is False  # it could be a payment
            rig.session.answer(asked["id"], yes)
            await rig.until(lambda: not rig.session._busy())
            assert rig.pad.ran == (["click 50 50"] if yes else [])

    asyncio.run(go())


@pytest.mark.parametrize(
    "under", [BLANK, {"role": "AXTextField"}, {"role": "AXButton", "title": "Next"}, {"role": "AXButton", "help": "Zoom"}]
)
def test_an_ordinary_control_is_clicked_without_a_question(monkeypatch, under):
    async def go():
        async with plus(monkeypatch, [], [["click 50 50"]], chat="type", eyes=Eyes(under=under)) as rig:
            await rig.session.write("رتبي الملفات")
            await rig.until(lambda: rig.pad.ran)
            assert rig.pad.ran == ["click 50 50"] and not rig.got("confirm")

    asyncio.run(go())


def with_real_risk(monkeypatch, *args, **kw):
    """The rig with the brain's own offline check, as with a plan."""
    rig = plus(monkeypatch, *args, chat="type", **kw)
    monkeypatch.setattr("eya.safety.gate.SafetyGate.risk", REAL_RISK)
    return rig


@pytest.mark.parametrize(
    "request_text",
    ["send the message to Ahmed", "أرسل الرسالة لأحمد", "ابعت الرسالة لأحمد", "وابعتيله إني هتأخر", "رد على أحمد",
     "احذف الملف", "شيل الملف ده", "pay the invoice", "ادفع الفاتورة", "اطلب بيتزا", "حوّل لأحمد ألف جنيه"],
)  # fmt: skip
def test_an_unnamed_place_asks_when_the_request_is_serious_in_any_dialect(monkeypatch, request_text):
    async def go():
        async with with_real_risk(monkeypatch, [], [["click 50 50"]], eyes=Eyes(under=BLANK)) as rig:
            await rig.session.write(request_text)
            await rig.until(lambda: rig.got("confirm"))
            assert rig.pad.ran == []

    asyncio.run(go())


@pytest.mark.parametrize("request_text", ["رتبي الملفات", "كبّر الخريطة", "حوّل الملف إلى pdf", "نزّل الملف", "ردد الأغنية"])
def test_an_unnamed_place_does_not_ask_in_an_ordinary_request(monkeypatch, request_text):
    """The limit in the README: this is also what a drawn button looks like."""

    async def go():
        async with with_real_risk(monkeypatch, [], [["click 50 50"]], eyes=Eyes(under=BLANK)) as rig:
            await rig.session.write(request_text)
            await rig.until(lambda: rig.pad.ran)
            assert rig.pad.ran == ["click 50 50"] and not rig.got("confirm")

    asyncio.run(go())


CHAT = {"role": "AXGroup", "title": "Chat"}  # names the area, not what is drawn at the point


@pytest.mark.parametrize(
    "under, request_text, asks",
    [
        (CHAT, "ابعت الرسالة لأحمد", True),
        ({"role": "AXGroup", "help": "Chat"}, "ابعت الرسالة لأحمد", True),
        ({"role": "AXGroup", "title": "canvas"}, "ادفع الفاتورة", True),
        ({"role": "AXCell", "title": "Ahmed"}, "ابعت الرسالة لأحمد", False),  # opening the chat
        ({"role": "AXCell", "title": "Ahmed"}, "افتحي محادثة أحمد من القائمة", False),
        (CHAT, "رتبي الملفات", False),  # the limit in the README
    ],
)
def test_the_name_of_a_container_is_not_the_name_of_the_control(monkeypatch, under, request_text, asks):
    async def go():
        async with with_real_risk(monkeypatch, [], [["click 50 50"]], eyes=Eyes(under=under)) as rig:
            await rig.session.write(request_text)
            await rig.until(lambda: rig.got("confirm") or rig.pad.ran)
            assert bool(rig.got("confirm")) is asks and rig.pad.ran == ([] if asks else ["click 50 50"])

    asyncio.run(go())


@pytest.mark.parametrize(
    "title, field, asks",
    [("WhatsApp", "AXTextArea", True), ("WhatsApp", "AXSearchField", False), ("Photos", "AXTextArea", False)],
)
@pytest.mark.parametrize("under", [BLANK, CHAT], ids=["unnamed", "Chat"])
def test_after_typing_in_a_chat_a_plain_area_may_be_send(monkeypatch, title, field, asks, under):
    async def go():
        eyes = Eyes(under=under, focus={"role": field, "title": "x"})
        turns = [['type "hello"'], ["click 50 50"]]
        async with with_real_risk(monkeypatch, [], turns, eyes=eyes) as rig:
            monkeypatch.setattr(engine, "describe", lambda h: win.Window(1, 1, "app", title, (0, 0, 9, 9)))
            rig.session.front.hwnd = lambda: 1
            await rig.session.write("قول لأحمد إني جاي")
            await rig.until(lambda: rig.got("confirm") or len(rig.pad.ran) == 2)
            assert bool(rig.got("confirm")) is asks and len(rig.pad.ran) == (1 if asks else 2)

    asyncio.run(go())


class Node:
    """A UI Automation element as eyes.Reader reads it."""

    CachedBoundingRectangle = type("R", (), {"left": 0, "top": 0, "right": 9, "bottom": 9})

    def __init__(self, kind, name="", parent=None):
        self.kind, self.name, self.parent = kind, name, parent

    def GetCachedPropertyValue(self, prop):
        from eya.pilot.eyes import PROPS

        return {PROPS["type"]: self.kind, PROPS["name"]: self.name}.get(prop)


def reader_over(node):
    import threading

    from eya.pilot.eyes import Reader

    r = Reader()
    r.thread, r.live = threading.get_ident(), None
    r.U = type("U", (), {"tagPOINT": staticmethod(lambda x, y: (x, y))})
    r.uia = type("A", (), {"ElementFromPointBuildCache": lambda self, pt, cache: node})()
    r.walker = type("W", (), {"GetParentElementBuildCache": lambda self, e, cache: e.parent})()
    return r


IMAGE, GROUP, BUTTON, TEXT, WINDOW = 50006, 50026, 50000, 50020, 50032


def test_an_icon_inside_a_send_button_is_that_button():
    from eya.safety.gate import SafetyGate

    window = Node(WINDOW, "Delete everything?")
    send = Node(BUTTON, "Send", Node(GROUP, "", window))
    icon = reader_over(Node(IMAGE, "", Node(GROUP, "", send))).at(1, 1)
    assert icon == {"role": "AXButton", "title": "Send"}
    assert SafetyGate.floor(parse_line("click 1 1", width=9, height=9), "", [icon])
    text = reader_over(Node(TEXT, "Pay now", Node(BUTTON, "Next", window))).at(1, 1)
    assert text == {"role": "AXButton", "title": "Next", "label": "Pay now"}  # both names are judged
    assert reader_over(Node(GROUP, "", window)).at(1, 1) == {"role": "AXGroup"}  # not the window's title
    assert reader_over(Node(IMAGE, "", Node(GROUP, "Send", window))).at(1, 1)["ancestor"] == "Send"
    assert reader_over(None).at(1, 1) is None


def test_a_click_on_a_whole_page_is_not_a_click_in_a_text_field(monkeypatch):
    """A canvas often reports only the page around it."""
    page = Node(50030, "Shop")
    assert reader_over(page).at(1, 1) == {"role": "AXGroup", "title": "Shop"}

    async def go():
        class Real(Eyes):
            def at(self, x, y):
                return reader_over(page).at(x, y)

        async with with_real_risk(monkeypatch, [], [["click 50 50"]], eyes=Real()) as rig:
            await rig.session.write("ابعت الرسالة لأحمد")
            await rig.until(lambda: rig.got("confirm"))
            assert rig.pad.ran == []

    asyncio.run(go())


def test_a_click_on_the_icon_of_a_send_button_asks(monkeypatch):
    async def go():
        class Real(Eyes):
            def at(self, x, y):
                return reader_over(Node(IMAGE, "", Node(BUTTON, "Send"))).at(x, y)

        async with plus(monkeypatch, [], [["click 50 50"]], chat="type", eyes=Real()) as rig:
            await rig.session.write("رتبي الملفات")
            await rig.until(lambda: rig.got("confirm"))
            assert rig.pad.ran == [] and "Send" in rig.got("confirm")[0]["summary"]

    asyncio.run(go())


# ------------------------------------------------- speak or type, act at once, no sound
class Loudspeaker:
    """Anything that would make a sound fails the test."""

    def __init__(self, *a):
        raise AssertionError("a sound output was opened")


def silent(monkeypatch, said, turns, page=None, **kw):
    """As the app starts it now: default settings, a microphone, no sound."""
    said = list(said)
    ear = type("Ear", (), {"read": lambda self, pcm, arabic: said.pop(0)})()
    parts = {"ear": ear, "voice": Loudspeaker, "speaker": Loudspeaker}
    rig = Rig(monkeypatch, [], brain="plus", parts=parts, eyes=kw.pop("eyes", Eyes(focus=FIELD_FOCUS)), **kw)
    rig.planner = Planner(turns)
    rig.session.cfg.chatgpt_provider = lambda model: rig.planner
    rig.session.apps.known = known
    if page is not None:
        rig.session.online, rig.session.via_online = page, True
    monkeypatch.setattr(SafetyGate, "risk", REAL_RISK)
    return rig


OPEN_AND_WRITE = ['open "المفكرة"', 'type "مرحبا بالعالم"']


def test_silence_is_the_default_and_the_microphone_stays(tmp_path):
    s = store.Settings()
    assert s.chat == "silent" and s.speak is False and store.CHATS[0] == "silent"
    f = tmp_path / "pilot.json"
    f.write_text('{"hearing": "online", "speak": true, "chat": "nonsense"}', encoding="utf8")
    assert store.load(f).speak is False
    f.write_text('{"hearing": "online", "speak": true, "chat": "silent"}', encoding="utf8")
    assert store.load(f).speak is False


@pytest.mark.parametrize("how", ["typed", "microphone here", "Edge"])
def test_a_request_is_done_at_once_without_a_question_or_a_sound(monkeypatch, how):
    async def go():
        page = Page() if how == "Edge" else None
        text = "عايزك تفتحي المفكرة وتكتبي مرحبا بالعالم"
        async with silent(monkeypatch, [text], [['done "كتبتها"']], page) as rig:
            assert rig.session.mic is not None and rig.session.voice is None and rig.session.speaker is None
            if how == "typed":
                await rig.session.write(text)
            elif how == "Edge":
                await rig.until(lambda: ("listen", "ar-EG") in page.did)
                page.on_event({"k": "interim", "text": "عايزك تفتحي"})
                page.on_event({"k": "final", "text": text})
            else:
                await utter(rig)
            await rig.until(lambda: "كتبتها" in spoken(rig))
            assert rig.pad.ran == OPEN_AND_WRITE  # done, not written down
            assert not rig.got("confirm") and len(rig.planner.asked) == 1  # no question; the result was looked at
            assert spoken(rig) == ["كتبتها"]  # no "sure" or "yes?" either
            assert not page or not [d for d in page.did if d[0] == "say"]

    asyncio.run(go())


@pytest.mark.parametrize("how", ["typed", "spoken"])
def test_the_model_goes_on_step_by_step_until_the_result_shows(monkeypatch, how):
    async def go():
        turns = [["press down"], ["click 50 50"], ['done "رتبتها"']]
        async with silent(monkeypatch, ["رتبي الملفات"], turns) as rig:
            await (rig.session.write("رتبي الملفات") if how == "typed" else utter(rig))
            await rig.until(lambda: "رتبتها" in spoken(rig))
            assert rig.pad.ran == ["press down", "click 50 50"] and len(rig.planner.asked) == 3
            assert not rig.got("confirm")

    asyncio.run(go())


@pytest.mark.parametrize("how", ["typed", "spoken"])
def test_direct_execution_still_asks_before_send_and_delete(monkeypatch, how):
    async def go():
        for title in ("Send", "Delete"):
            eyes = Eyes(under={"role": "AXButton", "title": title}, focus=FIELD_FOCUS)
            async with silent(monkeypatch, ["رتبي الملفات"], [["click 50 50"]], eyes=eyes) as rig:
                await (rig.session.write("رتبي الملفات") if how == "typed" else utter(rig))
                await rig.until(lambda: rig.got("confirm"))
                assert rig.pad.ran == [] and title in rig.got("confirm")[0]["summary"]

    asyncio.run(go())


@pytest.mark.parametrize("how", ["typed", "spoken"])
def test_a_request_said_in_two_breaths_is_one_request(monkeypatch, how):
    async def go():
        turns = [['done "فتحتها"'], ['done "كتبتها"']]
        async with silent(monkeypatch, [], turns, page=(page := Page()), pad=Pad(slow=0.3)) as rig:
            await rig.until(lambda: page.did)

            async def tell(text):
                if how == "typed":
                    await rig.session.write(text)
                else:
                    page.on_event({"k": "final", "text": text})

            await tell("افتحي المفكرة")
            await rig.until(lambda: rig.session.running is not None)
            await tell("واكتبي مرحبا بالعالم")
            await rig.until(lambda: "كتبتها" in spoken(rig))
            assert rig.pad.ran == OPEN_AND_WRITE and spoken(rig) == ["فتحتها", "كتبتها"]

    asyncio.run(go())


@pytest.mark.parametrize("how", ["typed", "spoken"])
def test_a_new_request_during_a_question_refuses_it_and_is_done(monkeypatch, how):
    async def go():
        eyes = Eyes(under={"role": "AXButton", "title": "Delete"}, focus=FIELD_FOCUS)
        turns = [["click 50 50"], ['done "نزلت"']]
        async with silent(monkeypatch, ["انزلي تحت"], turns, eyes=eyes) as rig:
            await rig.session.write("رتبي الملفات")
            await rig.until(lambda: rig.got("confirm"))
            await (rig.session.write("انزلي تحت") if how == "typed" else utter(rig))
            await rig.until(lambda: "نزلت" in spoken(rig))
            assert rig.pad.ran == ["scroll 320 200 0 6"] and rig.got("confirm_done")

    asyncio.run(go())


def test_talk_in_the_room_during_a_question_is_neither_a_yes_nor_a_request(monkeypatch):
    async def go():
        eyes = Eyes(under={"role": "AXButton", "title": "Delete"}, focus=FIELD_FOCUS)
        async with silent(monkeypatch, ["الجو حلو النهارده"], [["click 50 50"]], eyes=eyes) as rig:
            await rig.session.write("رتبي الملفات")
            await rig.until(lambda: rig.got("confirm"))
            await utter(rig)
            await asyncio.sleep(0.3)
            assert rig.pad.ran == [] and rig.session.confirms and len(rig.planner.asked) == 1

    asyncio.run(go())


def test_the_stop_button_also_refuses_an_open_question(monkeypatch):
    async def go():
        eyes = Eyes(under={"role": "AXButton", "title": "Delete"}, focus=FIELD_FOCUS)
        async with silent(monkeypatch, [], [["click 50 50"]], eyes=eyes) as rig:
            await rig.session.write("رتبي الملفات")
            await rig.until(lambda: rig.got("confirm"))
            rig.session.pause()
            rig.session.answer(rig.got("confirm")[0]["id"], True)  # a late click on Allow
            await rig.until(lambda: rig.got("confirm_done"))
            await asyncio.sleep(0.1)
            assert rig.pad.ran == []

    asyncio.run(go())


@pytest.mark.parametrize("sound", [False, True])
def test_being_called_by_name_makes_a_sound_only_with_spoken_replies(monkeypatch, sound):
    rang, told = [], []
    monkeypatch.setattr(engine, "chime", lambda: rang.append(1))
    monkeypatch.setattr(engine, "Standby", lambda name, heard, *a, **k: heard())
    monkeypatch.setattr(engine.Apps, "scan", lambda self: None)
    e = engine.Engine(lambda kind, **d: told.append(kind))
    try:
        e.listen("نورة", sound)
        assert told == ["called"] and rang == ([1] if sound else [])
    finally:
        e.standby = None
        e.close()


@pytest.mark.parametrize("speak", [False, True])
def test_edge_is_muted_without_spoken_replies(monkeypatch, tmp_path, speak):
    from eya.pilot import online

    started = []

    class Process:
        pid = 0

        def poll(self):
            return 0

    monkeypatch.setattr(online, "edge_path", lambda: "msedge.exe")
    monkeypatch.setattr(online.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(online.subprocess, "Popen", lambda args, **k: started.append(args) or Process())
    o = online.Online(silent=not speak)
    o.close()
    assert ("--mute-audio" in started[0]) is not speak


def test_the_model_is_told_to_act_and_not_to_ask(monkeypatch):
    persona = words.plan_persona("نورة", "saudi", False)
    assert "Do a clear request at once" in persona and "read aloud" not in persona
    assert "Do not retype, reword or tidy up" in persona  # what the instant steps already did
    assert "the app itself asks" in persona  # sending, deleting, paying: the safeguard stays
    assert "read aloud" in words.plan_persona("نورة", "saudi", True)


def test_keys_swallowed_by_another_program_are_reported_and_not_retried(monkeypatch):
    """Seen on 24 December 2026: SendInput accepted the text, another
    program's keyboard hook ate it, and the model tried again ten times."""

    async def go():
        class Eaten(Pad):
            def run(self, cmd, frame, image=None):
                if cmd.verb == "type":
                    rig.session.monitor.eaten += 1
                return super().run(cmd, frame, image)

        rig = silent(monkeypatch, [], [["press down"]], pad=Eaten())
        async with rig:
            rig.session.monitor = type("M", (), {"eaten": 0, "error": "", "stop": lambda self: None})()
            await rig.session.write("افتحي المفكرة واكتبي مرحبا بالعالم")
            await rig.until(lambda: rig.got("notice"))
            assert rig.got("notice")[0]["key"] == "err_blocked"
            await asyncio.sleep(0.3)
            assert rig.pad.ran == OPEN_AND_WRITE and rig.planner.asked == [] and spoken(rig) == []

    asyncio.run(go())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows hooks")
def test_the_hook_counts_only_our_own_swallowed_keys(monkeypatch):
    import ctypes

    from eya.act import interrupt_win as iw

    procs, answers = [], [1, 1, 0]

    class User32:
        def __getattr__(self, name):
            return lambda *a: 0

        def SetWindowsHookExW(self, kind, proc, *a):
            procs.append(proc)
            return 1

        def CallNextHookEx(self, *a):
            return answers.pop(0)

    monkeypatch.setattr(iw, "_api", lambda: (User32(), User32()))
    monitor = type("M", (), {"handle": lambda self, *a: None})()
    with contextlib.suppress(Exception):
        iw.run_hook(monitor)
    down = 0x100
    for tag in (iw.OUR_TAG, 0, iw.OUR_TAG):  # ours eaten, the user's eaten, ours passed on
        info = iw.KBDLLHOOKSTRUCT(vkCode=231, dwExtraInfo=tag)
        procs[0](0, down, ctypes.addressof(info))
    assert monitor.eaten == 1


def test_the_bar_takes_speech_and_typing_together(monkeypatch, tmp_path):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    from eya.pilot import ui

    did = []

    class NoEngine:
        def __init__(self, notify):
            pass

        def __getattr__(self, name):
            return lambda *a, **k: did.append((name, *a))

    qt = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ui.store, "load", lambda: store.Settings(consent=True))
    app = ui.App(qt, NoEngine)
    try:
        app.running = True
        app.bar.set_running(True)
        assert not app.bar.entry_row.isHidden() and not app.bar.meter.isHidden()
        app.bar.entry.setText("افتحي المفكرة")
        app.bar._send()
        assert did == [("write", "افتحي المفكرة")]  # and the microphone was not muted
    finally:
        qt.removeNativeEventFilter(app.hotkey)


@pytest.mark.parametrize("arrives", [True, False])
def test_text_that_did_not_reach_the_field_is_never_called_done(monkeypatch, arrives):
    """Seen on 24 December 2026: the tab showed an older "Hello", the new text
    was lost, and the model took the old one for the result."""

    async def go():
        class Editor(Eyes):
            text = "مرحبا"  # was there before

            def content(self):
                return self.text

        class Typing(Pad):
            def run(self, cmd, frame, image=None):
                if arrives and cmd.verb == "type":
                    eyes.text += cmd.args["text"]
                return super().run(cmd, frame, image)

        eyes = Editor(focus=FIELD_FOCUS)
        async with silent(monkeypatch, [], [['done "كتبتها"']], eyes=eyes, pad=Typing()) as rig:
            await rig.session.write("افتحي المفكرة واكتبي مرحبا بالعالم")
            await rig.until(lambda: rig.got("notice") or spoken(rig))
            if arrives:
                assert spoken(rig) == ["كتبتها"] and not rig.got("notice")
            else:
                assert rig.got("notice")[0]["key"] == "err_not_typed"
                assert spoken(rig) == [] and rig.planner.asked == [] and rig.session.board.open()

    asyncio.run(go())


def test_quotation_marks_added_by_recognition_mean_nothing(monkeypatch):
    async def go():
        said = 'Open Notepad and write "Hello" from speech.'
        async with silent(monkeypatch, [said], [['done "ok"']]) as rig:
            await utter(rig)
            await rig.until(lambda: spoken(rig))
            assert rig.pad.ran == ['open "Notepad"', 'type "Hello from speech"']
            assert "write Hello from speech" in rig.planner.asked[0]  # the model reads it the same way

    asyncio.run(go())


@pytest.mark.parametrize("letters, gap", [(5, 0.03), (1000, 0.026)])
def test_text_is_typed_slowly_enough_to_arrive_whole(monkeypatch, letters, gap):
    front = type("F", (), {"hwnd": lambda self: 1, "restore": lambda self: True})()
    h = hands.Hands(engine.SessionClock(), False, 5, apps.Apps(), front, win.ClickThrough())
    used = []
    h.live, h.backend = True, type("B", (), {"type_gap_s": 0.0})()
    h.executor = type("X", (), {"execute": lambda self, *a, **k: used.append(h.backend.type_gap_s)})()
    with contextlib.suppress(Exception):
        h.run(parse_line(f'type "{"a" * letters}"', width=9, height=9), Frame(jpeg=b"", width=9, height=9, t=0))
    assert h.backend.type_gap_s == pytest.approx(gap)


# ------------------------------------------------- one request, then only the name; answers as a note
class Sleeper:
    """wake.Standby without a speech model: the test says when it was called."""

    made: list = []

    def __init__(self, name, on_call, on_error, ear, mic=None, on_ready=None):
        self.name, self.on_call, self.on_error = name, on_call, on_error
        self.fed, self.woke, self.only_name, self.closed, self.kept = 0, False, False, False, []
        type(self).made.append(self)

    def feed(self, pcm):
        self.fed += 1

    def call(self, kept=()):
        self.woke, self.only_name, self.kept = True, not kept, list(kept)
        self.on_call()

    def hand_over(self, sink):
        for pcm in self.kept:
            sink(pcm)
        return self

    def close(self):
        self.closed = True


def once(monkeypatch, said, turns, page=None, **kw):
    Sleeper.made = []
    rig = silent(monkeypatch, said, turns, page, mic_once=True, **kw)
    rig.session.parts["sleeper"] = Sleeper
    return rig


def test_after_one_request_only_the_name_is_heard(monkeypatch):
    async def go():
        page = Page()
        turns = [["press down"], ['done "الأولى"'], ["press up"], ['done "الثانية"']]
        async with once(monkeypatch, [], turns, page, pad=Pad(slow=0.3)) as rig:
            await rig.until(lambda: ("listen", "ar-EG") in page.did)
            page.on_event({"k": "final", "text": "رتبي الملفات"})
            await rig.until(lambda: rig.session.running is not None)
            assert page.did[-1] == "stop" and rig.got("ear")[-1] == {"asleep": True, "by_name": True}
            page.on_event({"k": "interim", "text": "افتحي"})  # talk in the room while it works
            page.on_event({"k": "final", "text": "افتحي المفكرة"})
            await utter(rig)
            await rig.until(lambda: "الأولى" in spoken(rig))
            page.on_event({"k": "final", "text": "افتحي المفكرة"})  # and after it is done
            await asyncio.sleep(0.2)
            assert rig.pad.ran == ["press down"] and Sleeper.made[-1].fed > 0
            Sleeper.made[-1].call()  # «نورة»
            await rig.until(lambda: page.did[-1] == ("listen", "ar-EG"))
            assert rig.got("ear")[-1]["asleep"] is False
            page.on_event({"k": "final", "text": "رتبي الصور"})
            await rig.until(lambda: "الثانية" in spoken(rig))
            assert rig.pad.ran == ["press down", "press up"] and page.did[-1] == "stop"

    asyncio.run(go())


def test_the_name_and_the_request_in_one_breath_while_it_works(monkeypatch):
    async def go():
        page = Page()
        turns = [["press down", "press up", "press left"]]
        async with once(monkeypatch, ["نورة وقف"], turns, page, pad=Pad(slow=0.4)) as rig:
            await rig.session.write("رتبي الملفات")
            await rig.until(lambda: rig.session.running is not None)
            listened = page.did.count(("listen", "ar-EG"))
            Sleeper.made[-1].call([LOUD] * 12 + [QUIET] * 20)
            await rig.until(lambda: {"state": "paused"} in rig.got("state"))
            await rig.until(lambda: rig.session.asleep)  # and it sleeps again
            await asyncio.sleep(0.5)
            assert "press up" not in rig.pad.ran and rig.planner.turns == []
            assert page.did.count(("listen", "ar-EG")) == listened  # Edge was not needed

    asyncio.run(go())


def test_a_question_is_answered_by_the_name_and_yes_not_by_the_room(monkeypatch):
    async def go():
        eyes = Eyes(under={"role": "AXButton", "title": "Delete"}, focus=FIELD_FOCUS)
        page = Page()
        async with once(monkeypatch, ["نورة أيوه"], [["click 50 50"]], page, eyes=eyes) as rig:
            await rig.session.write("رتبي الملفات")
            await rig.until(lambda: rig.got("confirm"))
            page.on_event({"k": "final", "text": "أيوه"})
            await asyncio.sleep(0.2)
            assert rig.pad.ran == [] and rig.session.confirms
            Sleeper.made[-1].call([LOUD] * 12 + [QUIET] * 20)
            await rig.until(lambda: rig.pad.ran == ["click 50 50"])

    asyncio.run(go())


def test_the_microphone_button_calls_it_and_silence_sends_it_back_to_sleep(monkeypatch):
    async def go():
        page = Page()
        async with once(monkeypatch, [], [], page) as rig:
            s = rig.session
            s.settings.follow_up_s = 0.3
            await rig.until(lambda: s.asleep)  # nobody spoke
            assert page.did[-1] == "stop"
            s.settings.follow_up_s = 30
            s.mute(False)
            assert not s.asleep and page.did[-1] == ("listen", "ar-EG") and Sleeper.made[-1].closed
            s.mute(True)
            s.mute(False)
            assert page.did[-2:] == ["stop", ("listen", "ar-EG")]

    asyncio.run(go())


def test_without_the_name_model_the_button_still_works(monkeypatch):
    async def go():
        async with once(monkeypatch, [], [], Page()) as rig:
            await rig.session.write("الساعة كام")
            Sleeper.made[-1].on_error("no model")
            await rig.until(lambda: rig.got("notice"))
            assert rig.got("ear")[-1] == {"asleep": True, "by_name": False}
            rig.session.mute(False)
            assert not rig.session.asleep

    asyncio.run(go())


def test_an_answer_is_written_as_a_note_and_a_finished_job_is_not(monkeypatch):
    async def go():
        turns = [['say "الرياض"', 'say "حوالي 7 ملايين"', 'done "تم"'], ["press down"], ['done "رتبتها"']]
        async with silent(monkeypatch, [], turns) as rig:
            await rig.session.write("ايه عاصمة السعودية وعدد سكانها")
            await rig.until(lambda: len(rig.got("note")) == 2 and not rig.session._busy())
            assert rig.got("note")[-1] == {"ask": "ايه عاصمة السعودية وعدد سكانها", "text": "الرياض\nحوالي 7 ملايين"}
            await rig.session.write("رتبي الملفات")
            await rig.until(lambda: "رتبتها" in spoken(rig))
            assert len(rig.got("note")) == 2
            await rig.session.write("الساعة كام")
            assert rig.got("note")[-1]["ask"] == "الساعة كام" and "الساعة" in rig.got("note")[-1]["text"]

    asyncio.run(go())


def test_the_note_shows_plain_text_in_its_own_direction_and_can_be_copied(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from eya.pilot import ui

    engine_calls = []

    class NoEngine:
        shield = type("S", (), {"hwnds": set()})()

        def __init__(self, notify):
            pass

        def __getattr__(self, name):
            return lambda *a, **k: engine_calls.append((name, *a))

    qt = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ui.store, "load", lambda: store.Settings(consent=True))
    monkeypatch.setattr(ui.win, "hide_from_capture", lambda hwnd: engine_calls.append("hidden from pictures"))
    app = ui.App(qt, NoEngine)
    try:
        app.on_event("note", {"ask": "سؤال", "text": "الرياض <b>x</b>\nسطر"})
        n = app.note
        assert n.isVisible() and "<b>" in n.answer.text() and "hidden from pictures" in engine_calls
        assert n.layoutDirection() == Qt.LayoutDirection.RightToLeft
        n._copy()
        assert qt.clipboard().text() == "الرياض <b>x</b>\nسطر"
        short = n.height()
        app.on_event("note", {"ask": "long", "text": "word " * 3000})
        assert short < n.height() <= qt.primaryScreen().availableGeometry().height()
        assert n.layoutDirection() == Qt.LayoutDirection.LeftToRight
        app.running = True
        app.on_event("ear", {"asleep": True, "by_name": True})
        app.on_event("state", {"state": "listening"})
        assert "نورة" in app.bar.state.text()
        app.toggle_mic()
        assert engine_calls[-1] == ("mute", False)
        n.close_it.click()
        assert not n.isVisible()
    finally:
        app.note.hide()
        qt.removeNativeEventFilter(app.hotkey)


def test_an_answer_line_is_the_note(monkeypatch):
    """The brain's own rules ask for `answer`; the note said only "Explained it"."""

    async def go():
        turns = [['answer "## السبب\\nالضوء **الأزرق** بيتشتت \\"أكتر\\""', 'done "شرحت السبب"'], ['answer "نفس الرد تاني"']]
        async with silent(monkeypatch, [], turns) as rig:
            await rig.session.write("السما زرقا ليه")
            await rig.until(lambda: rig.got("note") and not rig.session._busy())
            assert rig.got("note")[-1]["text"] == "السبب\nالضوء الأزرق بيتشتت \"أكتر\""
            assert rig.pad.ran == [] and len(rig.planner.asked) == 1

    asyncio.run(go())


def test_a_request_right_after_the_name_is_kept_while_the_name_is_read():
    """Seen with the real model: the pause after the name ended the sentence,
    and what followed was lost."""
    for later, only_name in ((LOUD, False), (QUIET, True)):
        reading, go_on, calls, got = threading.Event(), threading.Event(), [], []

        class Ear:
            loads = 0

            def name(self, pcm, arabic, name):
                self.loads += 1
                if self.loads == 1:
                    return None  # the empty sound that loads the model
                reading.set()
                go_on.wait(3)
                return ""

        s = wake.Standby("نورة", lambda calls=calls: calls.append(1), pytest.fail, Ear(), mic=FakeMic)
        for pcm in [QUIET] * 30 + [LOUD] * 10 + [QUIET] * 11:
            s.feed(pcm)
        assert reading.wait(3)
        for _ in range(12):
            s.feed(later)
        go_on.set()
        wait_for(lambda calls=calls: calls)
        assert s.only_name is only_name
        s.hand_over(got.append)
        assert got.count(LOUD) == (0 if only_name else 12)
        s.close()


@pytest.mark.parametrize("last", ['press enter"', "press enter"])
def test_the_lines_of_an_answer_are_never_run(monkeypatch, last):
    async def go():
        async with silent(monkeypatch, [], [['answer "الخطوات', "press down", last], ['done "تم"']]) as rig:
            await rig.session.write("اشرحي لي الخطوات")
            await rig.until(lambda: rig.got("note") and not rig.session._busy())
            assert rig.got("note")[-1]["text"].startswith("الخطوات\npress down\npress enter")
            assert rig.pad.ran == []

    asyncio.run(go())


def test_the_first_start_takes_over_the_old_settings_once(tmp_path):
    from eya.pilot.__main__ import adopt

    adopt(tmp_path)
    assert not (tmp_path / ".eya").exists()
    old = tmp_path / ".freefall"
    (old / "models" / "small").mkdir(parents=True)
    (old / "models" / "small" / "m.onnx").write_text("m")
    (old / "pilot.json").write_text("{}")
    adopt(tmp_path)
    assert (tmp_path / ".eya" / "pilot.json").read_text() == "{}"
    assert (tmp_path / ".eya" / "models" / "small" / "m.onnx").is_file() and (old / "pilot.json").is_file()
    (tmp_path / ".eya" / "pilot.json").write_text("new")
    adopt(tmp_path)
    assert (tmp_path / ".eya" / "pilot.json").read_text() == "new"
