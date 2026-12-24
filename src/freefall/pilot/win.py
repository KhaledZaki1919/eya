"""Windows and processes: what is in front, whose window is where."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from dataclasses import dataclass

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
ENUM = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

for name, res, args in (
    ("GetForegroundWindow", wintypes.HWND, []),
    ("FindWindowW", wintypes.HWND, [wintypes.LPCWSTR, wintypes.LPCWSTR]),
    ("SetForegroundWindow", wintypes.BOOL, [wintypes.HWND]),
    ("BringWindowToTop", wintypes.BOOL, [wintypes.HWND]),
    ("ShowWindow", wintypes.BOOL, [wintypes.HWND, ctypes.c_int]),
    ("IsWindow", wintypes.BOOL, [wintypes.HWND]),
    ("GetCursorPos", wintypes.BOOL, [ctypes.POINTER(wintypes.POINT)]),
    ("WindowFromPoint", wintypes.HWND, [wintypes.POINT]),
    ("IsWindowVisible", wintypes.BOOL, [wintypes.HWND]),
    ("IsIconic", wintypes.BOOL, [wintypes.HWND]),
    ("GetWindowTextW", ctypes.c_int, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]),
    ("GetClassNameW", ctypes.c_int, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]),
    ("GetWindowThreadProcessId", wintypes.DWORD, [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]),
    ("AttachThreadInput", wintypes.BOOL, [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]),
    ("EnumWindows", wintypes.BOOL, [ENUM, wintypes.LPARAM]),
    ("GetWindowRect", wintypes.BOOL, [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]),
    ("SetWindowDisplayAffinity", wintypes.BOOL, [wintypes.HWND, wintypes.DWORD]),
    ("GetWindowLongPtrW", ctypes.c_ssize_t, [wintypes.HWND, ctypes.c_int]),
    ("SetWindowLongPtrW", ctypes.c_ssize_t, [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]),
):
    fn = getattr(user32, name)
    fn.restype, fn.argtypes = res, args
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]

GWL_EXSTYLE, WS_EX_TRANSPARENT, WDA_EXCLUDEFROMCAPTURE = -20, 0x20, 0x11

# Desktop password managers and the system's password prompts, by executable
# (clients/windows/src/winlist.rs hides the same ones).
VAULTS = {
    "1password",
    "bitwarden",
    "keepassxc",
    "keepass",
    "dashlane",
    "lastpass",
    "proton pass",
    "protonpass",
    "credentialuibroker",
}


@dataclass(frozen=True)
class Window:
    hwnd: int
    pid: int
    exe: str  # lower case, no .exe
    title: str
    rect: tuple[int, int, int, int]  # left, top, right, bottom


def _text(fn, hwnd) -> str:
    buf = ctypes.create_unicode_buffer(512)
    fn(hwnd, buf, 512)
    return buf.value


def pid_of(hwnd) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def exe_of(pid: int) -> str:
    h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf, n = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        if not kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return ""
        return os.path.splitext(os.path.basename(buf.value))[0].lower()
    finally:
        kernel32.CloseHandle(h)


def describe(hwnd) -> Window:
    r = wintypes.RECT()
    if dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:
        user32.GetWindowRect(hwnd, ctypes.byref(r))
    pid = pid_of(hwnd)
    return Window(int(hwnd), pid, exe_of(pid), _text(user32.GetWindowTextW, hwnd), (r.left, r.top, r.right, r.bottom))


def windows() -> list[Window]:
    """Visible top-level windows, front to back."""
    found: list[int] = []

    def visit(hwnd, _):
        cloaked = wintypes.DWORD()
        dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)
        if user32.IsWindowVisible(hwnd) and not cloaked.value:
            found.append(hwnd)
        return True

    user32.EnumWindows(ENUM(visit), 0)
    return [describe(h) for h in found]


def is_vault(w: Window) -> bool:
    return w.exe in VAULTS or (w.exe == "explorer" and w.title in ("Credential Manager", "إدارة بيانات الاعتماد"))


def vault_rects() -> list[tuple[int, int, int, int]]:
    return [w.rect for w in windows() if is_vault(w) and not user32.IsIconic(w.hwnd)]


class Front:
    """The app the user is working in. Freefall's own windows never count."""

    def __init__(self) -> None:
        self.last: int | None = None

    def hwnd(self) -> int | None:
        h = user32.GetForegroundWindow()
        if h and pid_of(h) != os.getpid():
            self.last = int(h)
        elif self.last and not user32.IsWindow(self.last):
            self.last = None
        return self.last

    def ours(self) -> bool:
        """Freefall's own window has the keyboard: the user is typing to it."""
        h = user32.GetForegroundWindow()
        return bool(h) and pid_of(h) == os.getpid()

    def over_us(self) -> bool:
        """The pointer is on one of Freefall's own windows: a click there is
        for Freefall. While it acts they let clicks through and do not count."""
        pt = wintypes.POINT()
        h = user32.WindowFromPoint(pt) if user32.GetCursorPos(ctypes.byref(pt)) else None
        return bool(h) and pid_of(h) == os.getpid()

    def restore(self) -> bool:
        """Give focus back to that app when a Freefall window took it."""
        h = user32.GetForegroundWindow()
        if h and pid_of(h) != os.getpid():
            return True
        return bool(self.last) and activate(self.last)


def activate(hwnd: int) -> bool:
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    here = kernel32.GetCurrentThreadId()
    front = user32.GetForegroundWindow()
    other = user32.GetWindowThreadProcessId(front, None) if front else 0
    joined = bool(other and other != here and user32.AttachThreadInput(here, other, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if joined:
            user32.AttachThreadInput(here, other, False)
    return user32.GetForegroundWindow() == hwnd


def place(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    """Move a window in physical pixels, on top, without giving it focus.
    Twice: crossing to a screen of another scale makes Windows resize it."""
    for _ in range(2):
        user32.SetWindowPos(hwnd, wintypes.HWND(-1), x, y, w, h, 0x10)


def hide_from_capture(hwnd: int) -> bool:
    return bool(user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))


class ClickThrough:
    """While the agent uses the pointer, its clicks pass through Freefall's own
    windows: it can never press its own Allow button or settings."""

    def __init__(self) -> None:
        self.hwnds: set[int] = set()

    def __enter__(self):
        self.changed = []
        for h in list(self.hwnds):
            style = user32.GetWindowLongPtrW(h, GWL_EXSTYLE)
            if user32.IsWindow(h) and not style & WS_EX_TRANSPARENT:
                user32.SetWindowLongPtrW(h, GWL_EXSTYLE, style | WS_EX_TRANSPARENT | 0x80000)
                self.changed.append((h, style))
        return self

    def __exit__(self, *exc):
        for h, style in self.changed:
            if user32.IsWindow(h):
                user32.SetWindowLongPtrW(h, GWL_EXSTYLE, style)
