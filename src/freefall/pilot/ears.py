"""Microphone in, voice out. PCM16 mono at 24 kHz both ways."""

from __future__ import annotations

import array
import math
import threading
from typing import Callable

RATE = 24_000
BLOCK = RATE * 40 // 1000


def level(pcm: bytes) -> float:
    """Loudness for the meter, 0..1."""
    a = array.array("h", pcm[: len(pcm) // 2 * 2])[::4]
    if not a:
        return 0.0
    rms = math.sqrt(sum(x * x for x in a) / len(a)) / 32768
    return min(1.0, max(0.0, (20 * math.log10(rms + 1e-6) + 55) / 45))


class Mic:
    def __init__(self, on_chunk: Callable[[bytes], None]):
        import sounddevice as sd

        def callback(data, frames, t, status):
            on_chunk(bytes(data))

        self.stream = sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK, callback=callback)
        self.stream.start()

    def close(self) -> None:
        self.stream.abort()
        self.stream.close()


class Speaker:
    def __init__(self) -> None:
        import sounddevice as sd

        self.buffer = bytearray()
        self.lock = threading.Lock()
        self.stream = sd.RawOutputStream(
            samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK, callback=self._fill
        )
        self.stream.start()

    def _fill(self, out, frames, t, status) -> None:
        with self.lock:
            n = min(len(out), len(self.buffer))
            out[:n] = self.buffer[:n]
            del self.buffer[:n]
        out[n:] = bytes(len(out) - n)

    def play(self, pcm: bytes) -> None:
        with self.lock:
            self.buffer += pcm

    def hush(self) -> None:
        with self.lock:
            self.buffer.clear()

    @property
    def playing(self) -> bool:
        return bool(self.buffer)

    def close(self) -> None:
        self.stream.abort()
        self.stream.close()
