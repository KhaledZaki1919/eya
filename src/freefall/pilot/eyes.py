"""What the agent sees: the screen, and the app's controls (UI Automation)."""

from __future__ import annotations

import os
import sys
import threading
import time

from PIL import ImageDraw

from ..act.mapping import Mapping
from ..capture.backends import MSSBackend, downscale
from . import win

# UI Automation control types -> the role names the brain knows.
ROLES = {
    50000: "AXButton",
    50002: "AXCheckBox",
    50003: "AXComboBox",
    50004: "AXTextField",
    50005: "AXLink",
    50007: "AXCell",  # list item
    50011: "AXMenuItem",
    50013: "AXRadioButton",
    50015: "AXSlider",
    50019: "AXTab",  # tab item
    50020: "AXStaticText",
    50024: "AXRow",  # tree item
    50029: "AXRow",  # data item
    50030: "AXTextArea",  # document
    50031: "AXMenuButton",  # split button
}
PROPS = {
    "type": 30003,
    "name": 30005,
    "enabled": 30010,
    "id": 30011,
    "help": 30013,
    "password": 30019,
    "offscreen": 30022,
    "rect": 30001,
    "aria": 30101,
}
BROWSERS = {"chrome", "msedge", "firefox", "brave", "opera", "vivaldi"}
# A browser's own address bar in Arabic Windows; Enter there loads or searches.
ADDRESS_BARS = {
    "address and search bar",
    "search or enter address",
    "شريط العناوين والبحث",
    "شريط العنوان والبحث",
}
MAX_ELEMENTS = 280
PRESSABLE = {"AXButton", "AXMenuItem", "AXMenuButton", "AXLink"}
TEXT_FIELDS = {"AXTextField", "AXSearchField", "AXTextArea", "AXSecureTextField", "AXComboBox"}
PARENTS = 6  # how far above the element under the pointer its button is looked for
WINDOW, DOCUMENT = 50032, 50030
HAS_TEXT, HAS_VALUE, TEXT_PATTERN, VALUE_PATTERN = 30040, 30043, 10014, 10002
MAX_CONTENT = 20_000


class VaultMaskedScreen(MSSBackend):
    """The display, with password manager windows painted black before the
    picture is compared, encoded or sent. The list is read before and after
    the grab, so a window that opens in between is covered too."""

    full = None  # the last picture at the screen's own size, also masked

    def grab(self, display, max_edge):
        before = win.vault_rects()
        img = super().grab(display, 1 << 16)
        rects = before + win.vault_rects()
        if rects:
            draw = ImageDraw.Draw(img)
            sx, sy = img.width / display.width_pt, img.height / display.height_pt
            for left, top, right, bottom in rects:
                box = [
                    (left - display.x) * sx - 1,
                    (top - display.y) * sy - 1,
                    (right - display.x) * sx + 1,
                    (bottom - display.y) * sy + 1,
                ]
                if box[2] > 0 and box[3] > 0 and box[0] < img.width and box[1] < img.height:
                    draw.rectangle(box, fill="black")
        self.full = img
        return downscale(img, max_edge)


class Reader:
    """UI Automation. Every method runs on one thread that owns the COM
    objects (engine.py gives it a single-thread pool)."""

    def __init__(self) -> None:
        self.uia = None
        self.thread = None

    def _open(self):
        if self.uia is not None:
            assert self.thread == threading.get_ident(), "UI Automation belongs to one thread"
            return self.uia
        # comtypes joins the importing thread to COM as it loads; this says how.
        sys.coinit_flags = 0  # COINIT_MULTITHREADED
        import comtypes
        import comtypes.client

        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except OSError:
            pass  # this thread already joined COM another way, which works too
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as U

        self.U = U
        uia = comtypes.client.CreateObject(U.CUIAutomation8, interface=U.IUIAutomation2)
        uia.ConnectionTimeout = 1000
        uia.TransactionTimeout = 1200
        cache = uia.CreateCacheRequest()
        for prop in PROPS.values():
            cache.AddProperty(prop)
        cache.AutomationElementMode = U.AutomationElementMode_None
        self.live = uia.CreateCacheRequest()  # the same, for elements whose parents are read too
        for prop in PROPS.values():
            self.live.AddProperty(prop)
        self.live.AutomationElementMode = U.AutomationElementMode_Full
        self.walker = uia.ControlViewWalker
        kinds = [uia.CreatePropertyCondition(PROPS["type"], t) for t in ROLES]
        wanted = uia.CreateOrConditionFromArray(kinds)
        seen = uia.CreatePropertyCondition(PROPS["offscreen"], False)
        self.wanted = uia.CreateAndCondition(wanted, seen)
        self.cache = cache
        self.uia, self.thread = uia, threading.get_ident()
        return uia

    def _element(self, e, browser: bool) -> dict | None:
        """An element from its cached properties. A password field keeps its
        role and place only: its name is dropped and its value is never read."""

        def get(key):
            return e.GetCachedPropertyValue(PROPS[key])

        role = ROLES.get(get("type"))
        if role is None:
            role = "AXGroup"
        r = e.CachedBoundingRectangle
        out: dict = {"role": role, "rect": (r.left, r.top, r.right, r.bottom)}
        if get("password"):
            out["role"] = "AXSecureTextField"
            return out
        for key, name in (("name", "title"), ("id", "id"), ("help", "help")):
            value = get(key)
            if isinstance(value, str) and value.strip():
                out[name] = " ".join(value.split())[:200]
        if get("enabled") is False:
            out["enabled"] = False
        if role in ("AXTextField", "AXComboBox"):
            aria = str(get("aria") or "").lower()
            address = browser and out.get("title", "").lower() in ADDRESS_BARS
            if aria == "searchbox" or address:
                out["role"] = "AXSearchField"
        return out

    def content(self) -> str | None:
        """The text in the focused field, to see whether typing reached it.
        None when it cannot be read, is long, or is a password. The caller
        compares it and forgets it: it is never sent or written anywhere."""
        uia = self._open()
        try:
            e = uia.GetFocusedElement()
            if not e or e.CurrentIsPassword:
                return None
            if e.GetCurrentPropertyValue(HAS_TEXT):
                pattern = e.GetCurrentPattern(TEXT_PATTERN).QueryInterface(self.U.IUIAutomationTextPattern)
                text = pattern.DocumentRange.GetText(MAX_CONTENT + 1)
            elif e.GetCurrentPropertyValue(HAS_VALUE):
                text = e.GetCurrentPattern(VALUE_PATTERN).QueryInterface(self.U.IUIAutomationValuePattern).CurrentValue
            else:
                return None
            return text if text is not None and len(text) <= MAX_CONTENT else None
        except Exception:
            return None

    def elements(self, hwnd: int | None, mapping: Mapping, budget_s: float = 1.3) -> list[dict]:
        """Controls of the window in front, then the taskbar, in frame pixels."""
        uia = self._open()
        end = time.monotonic() + budget_s
        roots = []
        if hwnd:
            front = win.describe(hwnd)
            # Menus and popups are windows of their own: list them first.
            popups = [w for w in win.windows() if w.pid == front.pid and w.hwnd != front.hwnd and w.pid != os.getpid()]
            if not win.is_vault(front):
                roots = [(w.hwnd, w.exe, True) for w in popups[:3]] + [(hwnd, front.exe, False)]
        bar = win.user32.FindWindowW("Shell_TrayWnd", None)
        if bar:
            roots.append((bar, "explorer", False))
        out: list[dict] = []
        for root, exe, popup in roots:
            if time.monotonic() > end or len(out) >= MAX_ELEMENTS:
                break
            try:
                found = uia.ElementFromHandle(root).FindAllBuildCache(
                    self.U.TreeScope_Descendants, self.wanted, self.cache
                )
                count = found.Length
            except Exception:
                continue  # a window that closed or does not answer
            for i in range(count):
                if len(out) >= MAX_ELEMENTS or time.monotonic() > end:
                    break
                try:
                    el = self._element(found.GetElement(i), exe in BROWSERS)
                except Exception:
                    continue
                box = to_frame(el.pop("rect"), mapping)
                if box is None or (el["role"] == "AXStaticText" and not el.get("title")):
                    continue
                el.update(box)
                if popup:
                    el["layer"] = "popover"
                out.append(el)
        return out

    def focus(self) -> dict | None:
        """The element with keyboard focus, or None. Freefall's own never counts."""
        uia = self._open()
        try:
            e = uia.GetFocusedElementBuildCache(self.cache)
            el = self._element(e, True) if e else None
        except Exception:
            return None
        if el is not None:
            el.pop("rect", None)
        return el

    def at(self, x: int, y: int) -> dict | None:
        """The element under a screen point: what a click there would press.
        None: nothing there. A read that failed raises.

        Windows names the innermost element, often the icon or the text in a
        button. The button around it is what gets pressed, so that is the
        answer, with the inner name as its `label`. Without a button, an
        element with no name gets the nearest name around it as `ancestor`."""
        uia = self._open()
        pt = self.U.tagPOINT(int(x), int(y))
        e = uia.ElementFromPointBuildCache(pt, self.live)
        if not e:
            return None
        el = self._element(e, False)
        el.pop("rect", None)
        if e.GetCachedPropertyValue(PROPS["type"]) == DOCUMENT:
            el["role"] = "AXGroup"  # a whole page: anything may be drawn at this point
        if el["role"] in PRESSABLE | TEXT_FIELDS:
            return el
        for _ in range(PARENTS):
            e = self.walker.GetParentElementBuildCache(e, self.live)
            if not e or e.GetCachedPropertyValue(PROPS["type"]) in (WINDOW, DOCUMENT):
                break
            around = self._element(e, False)
            around.pop("rect", None)
            if around["role"] in PRESSABLE:
                if el.get("title"):
                    around["label"] = el["title"]
                return around
            if not el.get("title") and "ancestor" not in el and around.get("title"):
                el["ancestor"] = around["title"]
        return el


def to_frame(rect, m: Mapping) -> dict | None:
    """A screen rect as whole frame pixels, or None when it is not in view."""
    sx, sy = m.shot_w / m.width_pt, m.shot_h / m.height_pt
    x0, y0 = (rect[0] - m.origin_x) * sx, (rect[1] - m.origin_y) * sy
    x1, y1 = (rect[2] - m.origin_x) * sx, (rect[3] - m.origin_y) * sy
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(m.shot_w, x1), min(m.shot_h, y1)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return {"x": int(x0), "y": int(y0), "w": int(x1 - x0), "h": int(y1 - y0)}
