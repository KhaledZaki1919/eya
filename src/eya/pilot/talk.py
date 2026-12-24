"""Speech for Plus mode, all on this computer: what was said, and the replies."""

from __future__ import annotations

import queue
import threading
from typing import Callable

from .ears import RATE
from .wake import CHUNK_S, PRE_ROLL_S, loudness

ONECORE = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech_OneCore\Voices"
CLASSIC = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech\Voices"
ARABIC = 0x01
SAUDI = 0x0401
END_S, MAX_S, MIN_VOICED = 0.7, 25.0, 4


class Phrases:
    """Cuts microphone chunks into utterances. `on_start` when someone begins
    to speak, `on_phrase(pcm)` when they have finished."""

    def __init__(self, on_start: Callable[[], None], on_phrase: Callable[[bytes], None]):
        self.on_start, self.on_phrase = on_start, on_phrase
        self.pre: list[bytes] = []
        self.now: list[bytes] = []
        self.noise, self.voiced, self.loud, self.quiet = 0.004, 0, 0, 0

    def feed(self, pcm: bytes) -> None:
        level = loudness(pcm)
        voiced = level > max(0.007, 3 * self.noise)
        if not voiced:
            self.noise += (level - self.noise) * 0.05
        elif len(self.now) * CHUNK_S > 10:
            self.noise = min(0.05, self.noise * 1.02)
        self.loud = self.loud + 1 if voiced else 0
        self.quiet = 0 if voiced else self.quiet + 1
        if not self.now:
            self.pre = [*self.pre, pcm][-round(PRE_ROLL_S / CHUNK_S) :]
            if self.loud >= 3:
                self.now, self.pre, self.voiced = self.pre, [], self.loud
                self.on_start()
            return
        self.now.append(pcm)
        self.voiced += voiced
        if self.quiet * CHUNK_S >= END_S or len(self.now) * CHUNK_S >= MAX_S:
            said, self.now = b"".join(self.now), []
            if self.voiced >= MIN_VOICED:
                self.on_phrase(said)


def voices() -> list:
    """Installed Windows voices as SAPI tokens, the modern ones first."""
    import comtypes.client as cc

    out = []
    for root in (ONECORE, CLASSIC):
        try:
            category = cc.CreateObject("SAPI.SpObjectTokenCategory")
            category.SetId(root, False)
            tokens = category.EnumerateTokens()
            out += [tokens.Item(i) for i in range(tokens.Count)]
        except Exception:
            continue
    return out


def languages(token) -> set[int]:
    return {int(x, 16) for x in token.GetAttribute("Language").split(";") if x}


def pick(tokens: list, arabic: bool):
    """The voice for a text: Saudi, else any Arabic one; None when Windows has
    no voice that can read it (an English voice skips Arabic letters)."""
    if not arabic:
        return next((t for t in tokens if any(c & 0x3FF == 0x09 for c in languages(t))), None)
    ranked = [t for t in tokens if any(c & 0x3FF == ARABIC for c in languages(t))]
    return next((t for t in ranked if SAUDI in languages(t)), ranked[0] if ranked else None)


def has_arabic_voice() -> bool:
    import comtypes

    comtypes.CoInitialize()
    try:
        return pick(voices(), True) is not None
    finally:
        comtypes.CoUninitialize()


class Voice:
    """Reads replies aloud through Windows, one after the other."""

    def __init__(self, play: Callable[[bytes], None], on_missing: Callable[[], None]):
        self.play, self.on_missing = play, on_missing
        self.q: queue.Queue = queue.Queue()
        self.turn = 0
        self.busy = False
        threading.Thread(target=self._work, name="pilot-voice", daemon=True).start()

    def say(self, text: str) -> None:
        self.busy = True
        self.q.put((self.turn, text))

    def hush(self) -> None:
        self.turn += 1

    def close(self) -> None:
        self.hush()
        self.q.put(None)

    def _work(self) -> None:
        import comtypes

        comtypes.CoInitialize()
        warned = False
        tokens = voices()
        while (item := self.q.get()) is not None:
            turn, text = item
            try:
                token = pick(tokens, any("\u0600" <= c <= "\u06ff" for c in text))
                if token is None:
                    if not warned:
                        warned = True
                        self.on_missing()
                elif turn == self.turn:
                    pcm = speak(token, text)
                    if turn == self.turn:
                        self.play(pcm)
            except Exception:
                pass  # the reply is on screen too
            finally:
                self.busy = not self.q.empty()


def speak(token, text: str) -> bytes:
    import comtypes.client as cc

    voice, stream = cc.CreateObject("SAPI.SpVoice"), cc.CreateObject("SAPI.SpMemoryStream")
    stream.Format.Type = 26  # SAFT24kHz16BitMono
    voice.Voice = token
    voice.AudioOutputStream = stream
    voice.Speak(text[:600], 16)  # SVSFIsNotXML: model text is never markup
    return bytes(bytearray(stream.GetData()))


assert RATE == 24_000
