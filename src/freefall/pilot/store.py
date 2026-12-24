"""Settings in ~/.freefall/pilot.json; the API key in Windows Credential Manager."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

CREDENTIAL = "Freefall Voice/OpenAI API key"
MODES = ("drive", "dry-run", "guide")
VOICES = ("marin", "cedar", "coral", "shimmer", "sage", "ash", "ballad", "verse", "alloy", "echo")
DIALECTS = ("saudi", "egyptian", "same")
BRAINS = ("plus", "api")
CHATS = ("silent", "type", "both", "voice")
HEARING = ("online", "local")
PLAN_VOICES = ("zariyah", "hamed", "salma", "shakir", "windows")
PLAN_MODELS = ("gpt-6.2-sol", "")  # "": the plan's own default, slower
MODELS = ("gpt-realtime-2.1", "gpt-realtime-2.1-mini")


@dataclass
class Settings:
    language: str = "ar"  # interface: ar | en. The voice follows whatever you speak.
    brain: str = "plus"  # plus: ChatGPT plan through Codex | api: OpenAI Realtime with a key
    model: str = MODELS[0]
    helper_model: str = "gpt-6-luna"  # safety decisions, target finding, long tasks
    mode: str = "drive"
    # both: speak or type, spoken replies | voice: speak only, spoken replies
    # silent: speak or type, written replies | type: no microphone, no voice
    chat: str = "silent"
    speak: bool = False  # follows `chat`; off: no voice, no sound of any kind
    # Plus mode. Online: through Microsoft Edge, fast and natural (online.py).
    hearing: str = "online"
    plan_voice: str = "zariyah"
    plan_model: str = PLAN_MODELS[0]
    wake: bool = True  # standby: start when called by name
    name: str = "نورة"
    voice: str = "marin"
    dialect: str = "saudi"  # of the replies; "same": the one you speak
    mic_once: bool = True  # Plus mode: hear one request, then nothing until called by name again
    follow_up_s: int = 20  # after a call: back to standby when it is quiet this long
    headphones: bool = False  # with speakers, the mic is closed while it talks
    voice_confirm: bool = True
    pointer_speed: int = 4  # 1 slow .. 5 instant
    hotkey: str = "ctrl+alt+space"
    max_usd: float = 2.0  # per session, estimated; 0 = no limit
    idle_minutes: int = 5  # 0 = never
    consent: bool = False


def path() -> Path:
    return Path.home() / ".freefall" / "pilot.json"


def _clamped(s: Settings) -> Settings:
    if s.mode not in MODES:
        s.mode = "dry-run"
    if s.brain not in BRAINS:
        s.brain = "api"
    if s.model not in MODELS:
        s.model = MODELS[0]
    if s.language not in ("ar", "en"):
        s.language = "ar"
    if s.voice not in VOICES:
        s.voice = VOICES[0]
    if s.dialect not in DIALECTS:
        s.dialect = "same"
    if s.chat not in CHATS:
        s.chat = "silent"
    if s.hearing not in HEARING:
        s.hearing = "local"
    if s.plan_voice not in PLAN_VOICES:
        s.plan_voice = "windows"
    if s.plan_model not in PLAN_MODELS:
        s.plan_model = PLAN_MODELS[0]
    s.speak = s.chat in ("both", "voice")
    s.name = " ".join(s.name.split())[:30] or Settings.name
    s.follow_up_s = min(300, max(8, s.follow_up_s))
    s.pointer_speed = min(5, max(1, s.pointer_speed))
    s.max_usd = min(1000.0, max(0.0, s.max_usd))
    s.idle_minutes = min(240, max(0, s.idle_minutes))
    return s


def load(file: Path | None = None) -> Settings:
    """Saved settings; anything missing or of the wrong type keeps its default."""
    s = Settings()
    try:
        data = json.loads((file or path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return s
    if not isinstance(data, dict):
        return s
    for f in fields(s):
        value, default = data.get(f.name), getattr(s, f.name)
        if isinstance(default, float) and type(value) is int:
            value = float(value)
        if type(value) is type(default):
            setattr(s, f.name, value)
    if "brain" not in data:
        s.brain = "api"  # saved before Plus mode existed
    if "hearing" not in data:
        # Agreed to before speech could go to Microsoft: ask again.
        s.consent = False
        s.chat = "both" if s.speak else "silent"
    return _clamped(s)


def save(s: Settings, file: Path | None = None) -> None:
    target = file or path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(s), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def read_key() -> str:
    """The saved key, else OPENAI_API_KEY from the environment, else ""."""
    try:
        import win32cred

        blob = win32cred.CredRead(CREDENTIAL, win32cred.CRED_TYPE_GENERIC)["CredentialBlob"]
        if blob:
            return blob.decode("utf-16-le")
    except Exception:
        pass
    return os.environ.get("OPENAI_API_KEY", "")


def write_key(key: str) -> None:
    import win32cred

    win32cred.CredWrite(
        {
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": CREDENTIAL,
            "UserName": "openai",
            "CredentialBlob": key.strip(),
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
        },
        0,
    )


def delete_key() -> None:
    import win32cred

    try:
        win32cred.CredDelete(CREDENTIAL, win32cred.CRED_TYPE_GENERIC, 0)
    except Exception:
        pass
