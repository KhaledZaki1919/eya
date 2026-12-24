"""Open an app, folder or link by name, or switch to it when it is open."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import unicodedata

from ..open_links import instant_link, link_error
from . import win

FOLDERS = {
    "downloads": "shell:Downloads",
    "documents": "shell:Personal",
    "desktop": "shell:Desktop",
    "pictures": "shell:My Pictures",
    "music": "shell:My Music",
    "videos": "shell:My Video",
    "this pc": "shell:MyComputerFolder",
    "recycle bin": "shell:RecycleBinFolder",
}
# What people say -> what Windows calls it. Keys are written as `plain` leaves them.
ALIASES = {
    "كروم": "google chrome",
    "جوجل كروم": "google chrome",
    "chrome": "google chrome",
    "ايدج": "microsoft edge",
    "edge": "microsoft edge",
    "فايرفوكس": "firefox",
    "وورد": "word",
    "اكسل": "excel",
    "اكسيل": "excel",
    "باوربوينت": "powerpoint",
    "بوربوينت": "powerpoint",
    "اوتلوك": "outlook",
    "واتساب": "whatsapp",
    "واتس": "whatsapp",
    "تليجرام": "telegram",
    "تلجرام": "telegram",
    "ديسكورد": "discord",
    "سبوتيفاي": "spotify",
    "فوتوشوب": "photoshop",
    "فيجما": "figma",
    "زووم": "zoom",
    "تيمز": "microsoft teams",
    "المفكره": "notepad",
    "النوت باد": "notepad",
    "نوت باد": "notepad",
    "الاله الحاسبه": "calculator",
    "الحاسبه": "calculator",
    "الكالكوليتر": "calculator",
    "الاعدادات": "settings",
    "الرسام": "paint",
    "مدير الملفات": "file explorer",
    "الملفات": "file explorer",
    "explorer": "file explorer",
    "vs code": "visual studio code",
    "vscode": "visual studio code",
    "في اس كود": "visual studio code",
    "التنزيلات": "downloads",
    "التحميلات": "downloads",
    "الداونلودز": "downloads",
    "المستندات": "documents",
    "سطح المكتب": "desktop",
    "الصور": "pictures",
    "الموسيقى": "music",
    "الفيديوهات": "videos",
    "سله المحذوفات": "recycle bin",
}
# The same app under its Arabic Start menu name.
LOCAL_NAMES = {
    "calculator": "الحاسبه",
    "settings": "الاعدادات",
    "notepad": "المفكره",
    "paint": "الرسام",
    "file explorer": "مستكشف الملفات",
}
_ARABIC = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي", "ـ": None})


def plain(text: str) -> str:
    """Lower case, one space, Arabic letter forms joined, no marks."""
    s = unicodedata.normalize("NFKC", text).lower().translate(_ARABIC)
    s = "".join(c for c in s if unicodedata.category(c) not in ("Mn", "Cf"))
    return " ".join(re.sub(r"[^\w.+#& ]", " ", s).split())


_ALIASES = {plain(k): v for k, v in ALIASES.items()}


def best(name: str, options: list[str]) -> int | None:
    """Index of the option meant by `name`: the same name, one that starts
    with it, or one holding all its words. The shortest wins a tie."""
    want = plain(name)
    if not want:
        return None
    ranked = []
    for i, option in enumerate(options):
        have = plain(option)
        words = have.split()
        if have == want:
            rank = 0
        elif have.startswith(want + " "):
            rank = 1
        elif all(w in words for w in want.split()):
            rank = 2
        else:
            continue
        if re.search(r"uninstall|الغاء تثبيت", have):
            continue
        ranked.append((rank, len(have), i))
    return min(ranked)[2] if ranked else None


class Apps:
    def __init__(self) -> None:
        self.names: list[str] = []
        self.ids: list[str] = []
        self.ready = threading.Event()
        self.launched = False  # the last open() started an app instead of switching to it

    def scan(self) -> None:
        """Every Start menu app (desktop and Store) with its launch id."""
        script = (
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
            "@(Get-StartApps | Select-Object Name,AppID) | ConvertTo-Json -Compress"
        )
        try:
            done = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                timeout=25,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            rows = json.loads(done.stdout.decode("utf-8-sig"))
            rows = [r for r in rows if isinstance(r, dict) and r.get("Name") and r.get("AppID")]
            self.names = [r["Name"] for r in rows]
            self.ids = [r["AppID"] for r in rows]
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            self.ready.set()

    def known(self, text: str) -> bool:
        """Whether open() has something for this name. Never waits."""
        name = _ALIASES.get(plain(text), text)
        if FOLDERS.get(plain(name)):
            return True
        return any(best(c, self.names) is not None for c in (name, LOCAL_NAMES.get(plain(name), ""), text))

    def open(self, text: str) -> tuple[str | None, str, str]:
        """(error, kind, name). kind: app | folder | url | draft."""
        text, self.launched = text.strip(), False
        link = instant_link(text)
        if link is not None:
            if error := link_error(link):
                return error, "", ""
            os.startfile(link)
            return None, "draft" if link.lower().startswith("mailto:") else "url", link
        name = _ALIASES.get(plain(text), text)
        if folder := FOLDERS.get(plain(name)):
            _explorer(folder)
            return None, "folder", name
        self.ready.wait(10)
        i = None
        for candidate in (name, LOCAL_NAMES.get(plain(name), ""), text):
            i = best(candidate, self.names)
            if i is not None:
                break
        title = self.names[i] if i is not None else name
        if self.switch(title):
            return None, "app", title
        if i is None:
            return "open_not_found", "", ""
        _explorer("shell:AppsFolder\\" + self.ids[i])
        self.launched = True
        return None, "app", title

    def switch(self, title: str) -> bool:
        """Bring an open window of that app forward. Windows puts the app's
        name last in a title ("Inbox - Google Chrome"), so only the whole
        title or its last part counts, never a page that mentions the name."""
        for w in win.windows():
            if w.pid != os.getpid() and w.title and belongs(w, title):
                return win.activate(w.hwnd)
        return False


def belongs(w: win.Window, title: str) -> bool:
    """Whether a window is of the app with this name."""
    want = plain(title)
    last = plain(re.split(r"\s[-–—|]\s", w.title)[-1])
    return bool(want) and want in (last, plain(w.title), w.exe)


def _explorer(target: str) -> None:
    subprocess.Popen(["explorer.exe", target], close_fds=True)
