"""Standby: wait for the assistant's name, on this computer only.

A small speech model (whisper:small through ONNX, audio/local_speech.py) reads
the first moments of each utterance. Nothing leaves the computer until the name
is heard. What was said from the name on is kept, so "Noura, open Chrome" works
in one breath: the session gets that audio first."""

from __future__ import annotations

import io
import math
import re
import threading
import wave
from collections import deque
from functools import partial
from typing import Callable

from ..audio import local_speech
from .apps import plain
from .ears import RATE, Mic

MODEL = "whisper:small"
QUICK = "whisper:base"  # a third of the time; MODEL is asked when it is unsure
CHUNK_S = 0.04
PRE_ROLL_S, FIRST_LOOK_S, END_SILENCE_S, KEEP_S = 0.5, 1.6, 0.4, 20.0
CALLS = {"يا", "هي", "هاي", "هلا", "اهلا", "مرحبا", "الو", "طيب", "hey", "hi", "ok", "okay", "hello"}


def skeleton(word: str) -> str:
    """A name without what speech models spell in several ways: نورة نوره نورا."""
    word = plain(word)
    return re.sub(r"[اه]+$", "", word) if len(word) > 3 else word


def near(a: str, b: str) -> bool:
    """Equal, or one letter apart when the name is long enough to allow it."""
    if a == b:
        return True
    if min(len(a), len(b)) < 4 or abs(len(a) - len(b)) > 1:
        return False
    short, long = sorted((a, b), key=len)
    if len(short) == len(long):
        return sum(x != y for x, y in zip(short, long)) == 1
    return any(long[:i] + long[i + 1 :] == short for i in range(len(long)))


def called(text: str, name: str) -> bool:
    """The utterance starts with the name, perhaps after "hey" or "يا"."""
    return after_name(text, name) is not None


def after_name(text: str, name: str) -> str | None:
    """What follows the name ("" when nothing does); None without the name."""
    said, want = plain(text).split(), [skeleton(w) for w in plain(name).split()]
    if not want:
        return None
    while said and said[0] in CALLS and said[0] not in plain(name).split():
        said.pop(0)
    if said and said[0].startswith("يا") and near(skeleton(said[0][2:]), want[0]):
        said[0] = said[0][2:]
    heard = [skeleton(w) for w in said[: len(want)]]
    if len(heard) != len(want) or not all(near(h, w) for h, w in zip(heard, want)):
        return None
    # Cut the original text, which keeps capitals and punctuation.
    rest = text.split()
    while rest and len(plain(" ".join(rest)).split()) > len(said) - len(want):
        rest.pop(0)
    return " ".join(rest)


def maybe(text: str, name: str) -> bool:
    """The quick model heard something that could be the name: worth asking
    the better one."""
    first = plain(name)[:1]
    said = [w for w in plain(text).split() if w not in CALLS][:2]
    return any(w.removeprefix("يا")[:1] == first or w[:1] == first for w in said)


def loudness(pcm: bytes) -> float:
    a = memoryview(pcm[: len(pcm) // 2 * 2]).cast("h")[::2]
    return math.sqrt(sum(x * x for x in a) / len(a)) / 32768 if len(a) else 0.0


def chime() -> None:
    """Two soft notes: heard you. Returns at once."""

    def play():
        import winsound

        out = bytearray()
        for hz in (660, 880):
            n = RATE * 80 // 1000
            for i in range(n):
                fade = math.sin(math.pi * i / n)
                out += int(5000 * fade * math.sin(2 * math.pi * hz * i / RATE)).to_bytes(2, "little", signed=True)
        f = io.BytesIO()
        with wave.open(f, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(bytes(out))
        try:
            winsound.PlaySound(f.getvalue(), winsound.SND_MEMORY)
        except RuntimeError:
            pass  # no sound device

    threading.Thread(target=play, daemon=True).start()


class Ear:
    """The local model, loaded once and kept."""

    def __init__(self) -> None:
        self.models: dict = {}
        self.lock = threading.Lock()

    def _model(self, spec: str):
        if spec not in self.models:
            model = local_speech.Model(spec)
            # Noise can send these models into repeating a word up to their
            # limit, for 20 seconds: a much lower limit ends that.
            inner = model.asr.asr
            inner._decoding = partial(inner._decoding, max_length=40 if spec == QUICK else 160)
            self.models[spec] = model
        return self.models[spec]

    def read(self, pcm: bytes, arabic: bool, spec: str = MODEL) -> str:
        with self.lock:
            model = self._model(spec)
            model.options = {"language": "ar" if arabic else "en"}
            return model.transcribe(pcm, RATE)

    def name(self, pcm: bytes, arabic: bool, name: str) -> str | None:
        """What follows the name, or None when it was not called."""
        if local_speech.problem(QUICK) is None:
            text = self.read(pcm, arabic, QUICK)
            rest = after_name(text, name)
            if rest is not None or not maybe(text, name):
                return rest
        return after_name(self.read(pcm, arabic), name)


class Standby:
    """Owns the microphone until the name is heard, then hands it over."""

    def __init__(self, name: str, on_call: Callable[[], None], on_error: Callable[[str], None], ear, mic=Mic, on_ready=None):
        self.on_ready = on_ready or (lambda: None)
        self.name, self.on_call, self.on_error, self.ear = name, on_call, on_error, ear
        self.arabic = bool(re.search(r"[\u0600-\u06ff]", name))
        self.lock = threading.Lock()
        self.pre: deque[bytes] = deque(maxlen=round(PRE_ROLL_S / CHUNK_S))
        self.heard: list[bytes] = []  # this utterance, or everything since the call
        self.noise = 0.004
        self.loud = self.quiet = 0
        self.speaking = self.asked = self.woke = self.closed = False
        self.job: bytes | None = None
        self.after: list[bytes] = []  # sound that came while the model read the job
        self.whole = False  # the job held the entire utterance
        self.only_name = False  # called, and nothing else was said
        self.wake = threading.Event()
        self.sink: Callable[[bytes], None] | None = None
        self.mic = mic(self.feed)
        threading.Thread(target=self._work, name="pilot-standby", daemon=True).start()

    def feed(self, pcm: bytes) -> None:
        """One 40 ms chunk, on the microphone's thread."""
        with self.lock:
            if self.sink is not None:
                sink = self.sink
            else:
                sink = None
                self._listen(pcm)
        if sink is not None:
            sink(pcm)

    def _listen(self, pcm: bytes) -> None:
        if self.woke:
            self.heard.append(pcm)
            del self.heard[: -round(KEEP_S / CHUNK_S)]
            return
        level = loudness(pcm)
        voiced = level > max(0.007, 3 * self.noise)
        if not voiced:
            self.noise += (level - self.noise) * 0.05
        elif self.speaking and len(self.heard) > 250:
            self.noise = min(0.05, self.noise * 1.02)  # a steady sound for 10 s is the room, not a voice
        self.loud = self.loud + 1 if voiced else 0
        self.quiet = 0 if voiced else self.quiet + 1
        if not self.speaking:
            self.pre.append(pcm)
            if self.loud >= 3:
                self.speaking, self.asked, self.heard = True, False, list(self.pre)
                self.pre.clear()
            return
        self.heard.append(pcm)
        if self.job is not None:
            self.after.append(pcm)
        del self.heard[: -round(KEEP_S / CHUNK_S)]
        ended = self.quiet * CHUNK_S >= END_SILENCE_S
        if not self.asked and (ended or len(self.heard) * CHUNK_S >= PRE_ROLL_S + FIRST_LOOK_S):
            self.asked, self.whole, self.job, self.after = True, ended, b"".join(self.heard), []
            self.wake.set()
        if ended and self.job is None:  # keep the audio while the model still reads it
            self.speaking = False
            self.heard = []

    def _work(self) -> None:
        try:
            self.ear.name(bytes(RATE), self.arabic, self.name)  # load the model now, not at the first call
        except Exception as exc:
            self.close()
            self.on_error(f"{type(exc).__name__}: {exc}"[:200])
            return
        if not self.closed:
            self.on_ready()
        while True:
            self.wake.wait()
            self.wake.clear()
            if self.closed:
                return
            pcm = self.job
            if pcm is None:
                continue
            try:
                whole = self.whole
                rest = self.ear.name(pcm, self.arabic, self.name)
                hit = rest is not None
            except Exception as exc:
                self.close()
                self.on_error(f"{type(exc).__name__}: {exc}"[:200])
                return
            with self.lock:
                self.job = None
                self.woke = hit and not self.closed
                self.only_name = self.woke and whole and rest == ""
                if self.only_name:
                    # "Nora, what time is it?": the pause after the name looked
                    # like the end, and the request came while it was read.
                    voiced = sum(loudness(c) > max(0.007, 3 * self.noise) for c in self.after)
                    self.only_name = voiced < 3
                    self.heard = [] if self.only_name else self.after
            if self.woke:
                self.on_call()
                return

    def hand_over(self, sink: Callable[[bytes], None]) -> "Standby":
        """The session's microphone: what was said so far, then live sound."""
        with self.lock:
            for pcm in self.heard:
                sink(pcm)
            self.heard = []
            self.sink = sink
        return self

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.wake.set()
            self.mic.close()
