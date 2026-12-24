"""Everything drawn over the screen: the target ring, highlights and notes.
Clicks pass through it and it is left out of the pictures the model gets."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from ..draw import base_verb
from . import theme, win

FADE_S, SHOW_S, TARGET_S = 0.3, 9.0, 0.9
NAMED = {
    "red": "#e5484d",
    "orange": "#f76b15",
    "yellow": "#ffc53d",
    "green": "#30a46c",
    "mint": "#3dd9b0",
    "teal": "#12a594",
    "cyan": "#00a2c7",
    "blue": "#3e63dd",
    "indigo": "#5b5bd6",
    "purple": "#8e4ec6",
    "pink": "#d6409f",
    "brown": "#ad7f58",
    "white": "#ffffff",
    "gray": "#8b8d98",
    "grey": "#8b8d98",
    "black": "#1c2024",
}


def paint_color(value: str | None) -> QColor:
    if not value:
        return QColor("#00a2c7")
    if value.startswith("#"):  # #RRGGBB or #RRGGBBAA
        c = QColor(value[:7])
        if len(value) == 9:
            c.setAlpha(int(value[7:], 16))
        return c
    return QColor(NAMED.get(value, "#00a2c7"))


class Overlay(QWidget):
    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.items: list[dict] = []
        self.target: tuple | None = None
        self.timer = QTimer(self, interval=33)
        self.timer.timeout.connect(self._tick)

    def begin(self, rect: tuple[int, int, int, int] | None = None) -> None:
        """Cover one screen; `rect` is its place in physical pixels, which
        may be negative (a screen to the left of the main one)."""
        self.setGeometry(QGuiApplication.primaryScreen().geometry())
        self.show()
        hwnd = int(self.winId())
        win.hide_from_capture(hwnd)
        if rect is not None:
            win.place(hwnd, *rect)

    def end(self) -> None:
        self.clear()
        self.hide()

    def clear(self) -> None:
        self.items.clear()
        self.target = None
        self.update()

    def point(self, x, y, size) -> None:
        self.target = (x / size[0], y / size[1], time.monotonic())
        self.timer.start()
        self.update()

    def draw(self, verb: str, args: dict, size, ttl_s: float | None = None) -> None:
        verb = base_verb(verb)
        if verb == "clear":
            self.clear()
            return
        name = args.get("id")
        if verb == "erase":
            if name:
                self.items = [i for i in self.items if i["args"].get("id") != name]
            elif "w" in args:
                box = QRectF(args["x"], args["y"], args["w"], args["h"])
                self.items = [i for i in self.items if not box.contains(anchor(i["args"]))]
            self.update()
            return
        if name:
            self.items = [i for i in self.items if i["args"].get("id") != name]
        words = str(args.get("text") or args.get("label") or "")
        ttl = math.inf if args.get("keep") else ttl_s or SHOW_S + len(words) / 15
        self.items.append(dict(verb=verb, args=args, size=size, at=time.monotonic(), ttl=ttl))
        del self.items[:-60]
        self.timer.start()
        self.update()

    def _tick(self) -> None:
        now = time.monotonic()
        self.items = [i for i in self.items if now - i["at"] < i["ttl"]]
        if self.target and now - self.target[2] > TARGET_S:
            self.target = None
        if not self.items and not self.target:
            self.timer.stop()
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        now = time.monotonic()
        for item in self.items:
            age = now - item["at"]
            p.setOpacity(max(0.0, min(1.0, age / FADE_S + 0.2, (item["ttl"] - age) / FADE_S)))
            self._item(p, item)
        if self.target:
            x, y, at = self.target
            t = min(1.0, (now - at) / TARGET_S)
            p.setOpacity(1 - t)
            r = 26 - 12 * t
            c = QPointF(x * self.width(), y * self.height())
            for width, col in ((6, QColor(255, 255, 255, 200)), (3, theme.color("primary"))):
                p.setPen(QPen(col, width))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(c, r, r)

    def _item(self, p: QPainter, item: dict) -> None:
        a, verb = item["args"], item["verb"]
        sx, sy = self.width() / item["size"][0], self.height() / item["size"][1]

        def pt(x, y):
            return QPointF(x * sx, y * sy)

        ink = paint_color(a.get("color"))
        path = QPainterPath()
        note_at = None
        if verb in ("box", "highlight", "ellipse", "rect"):
            r = QRectF(pt(a["x"], a["y"]), pt(a["x"] + a["w"], a["y"] + a["h"]))
            if verb == "ellipse":
                path.addEllipse(r)
            else:
                path.addRoundedRect(r, 8, 8)
            if verb == "highlight":
                fill = QColor(ink)
                fill.setAlpha(60)
                p.fillPath(path, fill)
            note_at = r.bottomLeft() + QPointF(0, 8)
        elif verb == "circle":
            path.addEllipse(pt(a["x"], a["y"]), a["r"] * sx, a["r"] * sy)
            note_at = pt(a["x"], a["y"] + a["r"]) + QPointF(0, 8)
        elif verb == "point_at":
            path.addEllipse(pt(a["x"], a["y"]), 22, 22)
            note_at = pt(a["x"], a["y"]) + QPointF(26, 18)
        elif verb in ("line", "arrow"):
            start, end = pt(a["x1"], a["y1"]), pt(a["x2"], a["y2"])
            path.moveTo(start)
            path.lineTo(end)
            if verb == "arrow":
                angle = math.atan2(end.y() - start.y(), end.x() - start.x())
                for turn in (2.6, -2.6):
                    path.moveTo(end)
                    path.lineTo(end + QPointF(16 * math.cos(angle + turn), 16 * math.sin(angle + turn)))
            note_at = start + QPointF(8, 8)
        elif verb in ("stroke", "pen", "marker"):
            pts = a.get("pts") or [[a["x"], a["y"]], *a["moves"]]
            path.addPolygon(QPolygonF([pt(*q[:2]) for q in pts if q]))
        elif verb == "step":
            c = pt(a["x"], a["y"])
            p.setPen(QPen(QColor("white"), 2))
            p.setBrush(ink)
            p.drawEllipse(c, 16, 16)
            p.setFont(theme.text_font(16, 700))
            p.drawText(QRectF(c.x() - 16, c.y() - 16, 32, 32), Qt.AlignmentFlag.AlignCenter, str(a["n"]))
            note_at = c + QPointF(22, -14)
        elif verb == "answer" and "x" not in a:
            note_at = QPointF(self.width() / 2 - 210, self.height() * 0.12)
        elif "x" in a:
            note_at = pt(a["x"], a["y"])
        width = a.get("width") or (14 if verb == "marker" else 4)
        if not path.isEmpty():
            if verb != "marker":  # a light edge keeps ink visible on any background
                p.strokePath(path, QPen(QColor(255, 255, 255, 170), width + 3))
            else:
                ink.setAlpha(110)
            pen = QPen(ink, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.strokePath(path, pen)
        words = a.get("text") or a.get("label")
        if words and note_at is not None:
            self._note(p, note_at, str(words))

    def _note(self, p: QPainter, at: QPointF, words: str) -> None:
        p.setFont(theme.text_font(15, 600))
        words = theme.directed(words)
        side = Qt.AlignmentFlag.AlignRight if theme.rtl(words) else Qt.AlignmentFlag.AlignLeft
        flags = Qt.TextFlag.TextWordWrap | side | Qt.AlignmentFlag.AlignAbsolute
        size = p.fontMetrics().boundingRect(0, 0, 400, 2000, flags, words)
        box = QRectF(at.x(), at.y(), size.width() + 26, size.height() + 18)
        box.moveLeft(max(8.0, min(box.left(), self.width() - box.width() - 8)))
        box.moveTop(max(8.0, min(box.top(), self.height() - box.height() - 8)))
        p.setPen(QPen(theme.color("outline_variant"), 1))
        p.setBrush(theme.color("surface_container_high", 245))
        p.drawRoundedRect(box, 12, 12)
        p.setPen(theme.color("on_surface"))
        rtl = theme.rtl(words)
        p.setLayoutDirection(Qt.LayoutDirection.RightToLeft if rtl else Qt.LayoutDirection.LeftToRight)
        p.drawText(box.adjusted(12, 8, -12, -8), flags, words)


def anchor(a: dict) -> QPointF:
    if "pts" in a:
        return QPointF(*a["pts"][0][:2])
    return QPointF(a.get("x", a.get("x1", 0)), a.get("y", a.get("y1", 0)))
