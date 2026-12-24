"""The floating bar, the confirmation card, settings and the tray icon."""

from __future__ import annotations

import ctypes
import json
import os
import threading
import time
import urllib.error
import urllib.request
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QGuiApplication, QIcon, QPainter, QPixmap, QTextOption
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStyle,
    QStyleOptionButton,
    QStyleOptionComboBox,
    QStylePainter,
    QSystemTrayIcon,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..audio import local_speech
from . import plan, store, talk, theme, win, words
from .engine import Engine
from .overlay import Overlay
from .wake import MODEL as WAKE_MODEL
from .wake import QUICK

HOTKEYS = ("ctrl+alt+space", "ctrl+shift+space", "ctrl+alt+f", "f9")
MODS = {"ctrl": 2, "alt": 1, "shift": 4}
VKS = {"space": 0x20, "f": 0x46, "f9": 0x78}
WM_HOTKEY, HOTKEY_ID = 0x0312, 0x4646


class Bridge(QObject):
    """Engine events, moved to the interface thread."""

    event = Signal(str, dict)
    key_tested = Signal(str)
    plan_tested = Signal(str)
    download = Signal(float)  # 0..1, -1 failed, 2 done


class Hotkey(QAbstractNativeEventFilter):
    def __init__(self, pressed) -> None:
        super().__init__()
        self.pressed = pressed

    def set(self, combo: str) -> bool:
        win.user32.UnregisterHotKey(None, HOTKEY_ID)
        *mods, key = combo.split("+")
        flags = sum(MODS[m] for m in mods) | 0x4000  # MOD_NOREPEAT
        return bool(win.user32.RegisterHotKey(None, HOTKEY_ID, flags, VKS[key]))

    def nativeEventFilter(self, kind, message):
        if kind in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                self.pressed()
                return True, 0
        return False, 0


def check_key(key: str, model: str) -> str:
    """"" when OpenAI accepts the key and offers the model, else a TEXT key."""
    req = urllib.request.Request("https://api.openai.com/v1/models", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            ids = {m.get("id") for m in json.load(r).get("data", [])}
    except urllib.error.HTTPError as exc:
        return words.error_key(str(exc.code))
    except (OSError, ValueError):
        return "err_net"
    return "key_ok" if model in ids else "err_model"


def app_icon() -> QIcon:
    px = QPixmap(64, 64)
    px.fill(Qt.GlobalColor.transparent)
    p = QPainter(px)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor(theme.LIGHT["primary"]))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawEllipse(2, 2, 60, 60)
    p.setPen(QColor("white"))
    p.setFont(theme.icon_font(34))
    p.drawText(px.rect(), Qt.AlignmentFlag.AlignCenter, theme.ICONS["mic"])
    p.end()
    return QIcon(px)


class Meter(QWidget):
    """Microphone level: five bars."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(30, 24)
        self.value = 0.0

    def set(self, value: float) -> None:
        self.value = max(value, self.value * 0.7)
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(theme.color("primary"))
        for i, share in enumerate((0.5, 0.8, 1.0, 0.8, 0.5)):
            h = 4 + 20 * self.value * share
            p.drawRoundedRect(i * 6, round((24 - h) / 2), 4, round(h), 2, 2)


class Check(QCheckBox):
    """The style sheet draws the box; this draws the check mark in it."""

    def paintEvent(self, e) -> None:
        super().paintEvent(e)
        if self.isChecked():
            option = QStyleOptionButton()
            self.initStyleOption(option)
            box = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, self)
            p = QPainter(self)
            p.setFont(theme.icon_font(14))
            p.setPen(theme.color("on_primary"))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, "\ue73e")


class Combo(QComboBox):
    """The style sheet removes the arrow; this draws it."""

    def paintEvent(self, e) -> None:
        # Qt draws the text left to right from the left in every language, so
        # the frame is drawn alone and the text here.
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        p = QStylePainter(self)
        p.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        how = QTextOption(Qt.AlignmentFlag.AlignLeading | Qt.AlignmentFlag.AlignVCenter)
        how.setTextDirection(self.layoutDirection())
        how.setWrapMode(QTextOption.WrapMode.NoWrap)
        p.setPen(theme.color("on_surface" if self.isEnabled() else "outline"))
        room = self.rect().adjusted(36 if rtl else 13, 0, -13 if rtl else -36, 0)
        p.drawText(QRectF(room), self.currentText(), how)
        p.setFont(theme.icon_font(12))
        p.setPen(theme.color("on_surface_variant" if self.isEnabled() else "outline"))
        x = 12 if rtl else self.width() - 28
        p.drawText(x, 0, 16, self.height(), Qt.AlignmentFlag.AlignCenter, "\ue70d")

    def wheelEvent(self, e) -> None:
        e.ignore()  # scrolling the page must not change a setting


def wake_problem() -> bool:
    return any(local_speech.problem(m) is not None for m in (QUICK, WAKE_MODEL))


def label(name: str, wrap: bool = False) -> QLabel:
    w = QLabel()
    w.setObjectName(name)
    w.setWordWrap(wrap)
    w.setTextFormat(Qt.TextFormat.PlainText)  # model and app text is never markup
    return w


def button(kind: str) -> QPushButton:
    b = QPushButton()
    b.setProperty("kind", kind)
    return b


class Bar(QWidget):
    WIDTH = 560

    def __init__(self, app: "App") -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool,
        )
        self.app = app
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedWidth(self.WIDTH)
        self.confirm_id = ""
        self.deadline = 0.0
        self.drag = None

        self.card = QFrame(objectName="card")
        self.card_title, self.card_text, self.card_hint = label("title"), label("body", True), label("help", True)
        self.allow, self.deny = button("filled"), button("outlined")
        self.allow.clicked.connect(lambda: self._answer(True))
        self.deny.clicked.connect(lambda: self._answer(False))
        row = QHBoxLayout()
        row.addWidget(self.card_hint, 1)
        row.addWidget(self.deny)
        row.addWidget(self.allow)
        box = QVBoxLayout(self.card)
        box.setContentsMargins(20, 16, 20, 16)
        box.setSpacing(8)
        box.addWidget(self.card_title)
        box.addWidget(self.card_text)
        box.addLayout(row)
        self.card.hide()

        self.frame = QFrame(objectName="bar")
        self.main = self._tool("main", self.app.toggle_mic)
        self.state, self.caption = label("state"), label("caption")
        self.meter = Meter()
        self.type = self._tool("type", self._toggle_type)
        self.type.setCheckable(True)
        self.stop = self._tool("stop", app.engine.pause)
        self.gear = self._tool("gear", app.open_settings)
        self.end = self._tool("end", app.end_or_hide)
        texts = QVBoxLayout()
        texts.setSpacing(0)
        texts.addWidget(self.state)
        texts.addWidget(self.caption)
        line = QHBoxLayout()
        line.setSpacing(4)
        line.addWidget(self.main)
        line.addSpacing(8)
        line.addLayout(texts, 1)
        for w in (self.meter, self.type, self.stop, self.gear, self.end):
            line.addWidget(w)
        self.entry = QLineEdit()
        self.entry.setMaxLength(4000)
        self.entry.returnPressed.connect(self._send)
        self.send = self._tool("send", self._send)
        self.entry_row = QWidget()
        entry = QHBoxLayout(self.entry_row)
        entry.setContentsMargins(8, 4, 0, 4)
        entry.addWidget(self.entry, 1)
        entry.addWidget(self.send)
        self.entry_row.hide()
        inside = QVBoxLayout(self.frame)
        inside.setContentsMargins(8, 7, 8, 7)
        inside.setSpacing(0)
        inside.addLayout(line)
        inside.addWidget(self.entry_row)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(4, 4, 4, 4)
        outer.setSpacing(8)
        outer.addWidget(self.card)
        outer.addWidget(self.frame)
        self.clock = QTimer(self, interval=250)
        self.clock.timeout.connect(self._count)
        self.set_running(False)

    def _tool(self, name: str, slot) -> QToolButton:
        b = QToolButton(objectName=name)
        b.setFont(theme.icon_font())
        b.clicked.connect(lambda *_: slot())
        return b

    def icon(self, b: QToolButton, glyph: str, name: str) -> None:
        # The style sheet sets the text font for every widget; icons need theirs.
        b.setStyleSheet(f'font-family: "{theme.icon_font().family()}"; font-size: 18px;')
        b.setText(theme.ICONS[glyph])
        b.setToolTip(self.app.t(name))
        b.setAccessibleName(self.app.t(name))

    def retext(self) -> None:
        t = self.app.t
        self.setLayoutDirection(self.app.direction())
        self.icon(self.type, "keyboard", "type")
        self.icon(self.stop, "stop", "stop")
        self.icon(self.gear, "settings", "settings")
        self.icon(self.send, "send", "send")
        self.icon(self.end, "close", "end")
        self.entry.setPlaceholderText(t("type_hint"))
        self.entry.setAccessibleName(t("type"))
        self.card_title.setText(t("confirm_title"))
        self.allow.setText(t("allow"))
        self.deny.setText(t("deny"))
        self.set_mic()

    def set_mic(self) -> None:
        if not self.app.running:
            self.icon(self.main, "keyboard" if self.app.settings.chat == "type" else "mic", "start")
        elif self.app.asleep:
            self.icon(self.main, "mic_off", "listen_once")
        elif self.app.muted:
            self.icon(self.main, "mic_off", "unmute")
        else:
            self.icon(self.main, "mic", "mute")

    def set_running(self, on: bool) -> None:
        chat = self.app.settings.chat
        self.meter.setVisible(on and chat != "type")
        self.main.setVisible(not (on and chat == "type"))
        self.type.setVisible(on and chat in ("both", "silent"))
        self.stop.setVisible(on)
        if not on:
            self.type.setChecked(False)
            self.entry_row.hide()
            self.close_confirm()
        elif chat == "type":  # the field is the whole conversation
            self.entry_row.show()
            self.entry.setFocus()
        elif chat == "silent":  # speak or type, whichever is easier
            self.type.setChecked(True)
            self.entry_row.show()
        self.fit()

    def say(self, state: str = "", caption: str | None = None) -> None:
        if state:
            self.state.setText(state)
        if caption is not None:
            space = self.WIDTH - (320 if self.app.running else 190)
            metrics = self.caption.fontMetrics()
            line = " ".join(caption.split())
            # The end of what is being said is the part worth seeing.
            start = 0
            while start < len(line) and metrics.horizontalAdvance("…" + line[start:]) > space:
                start += 1
            self.caption.setText(theme.directed(("…" if start else "") + line[start:]) if line else "")
            self.caption.setToolTip(caption[:600])
        self.caption.setVisible(bool(self.caption.text()))

    def ask(self, key: str, summary: str, seconds: float, voice: bool) -> None:
        self.confirm_id, self.deadline, self.voice = key, time.monotonic() + seconds, voice
        self.card_text.setText(summary[:600])
        self._count()
        self.card.show()
        self.clock.start()
        self.show()
        self.fit()

    def close_confirm(self, key: str = "") -> None:
        if key and key != self.confirm_id:
            return
        self.confirm_id = ""
        self.clock.stop()
        self.card.hide()
        self.fit()

    def _count(self) -> None:
        left = max(0, round(self.deadline - time.monotonic()))
        how = self.app.t("confirm_voice" if self.voice else "confirm_click")
        if self.app.asleep and self.voice:
            how = self.app.t("confirm_name", name=self.app.settings.name) if self.app.by_name else self.app.t("confirm_click")
        self.card_hint.setText(f"{how} · {self.app.t('seconds', n=left)}")

    def _answer(self, yes: bool) -> None:
        if self.confirm_id:
            self.app.engine.answer(self.confirm_id, yes)

    def _toggle_type(self) -> None:
        self.entry_row.setVisible(self.type.isChecked())
        self.fit()
        if self.app.running and self.app.settings.chat == "both":
            self.app.engine.mute(self.type.isChecked())  # what the room says is not the request
        if self.type.isChecked():
            self.activateWindow()
            self.entry.setFocus()

    def _send(self) -> None:
        text = self.entry.text().strip()
        if text:
            self.app.engine.write(text)
            self.entry.clear()

    def fit(self) -> None:
        """Resize to the content, keeping the bottom edge where it is."""
        bottom, left = self.geometry().bottom(), self.x()
        self.layout().activate()
        self.resize(self.WIDTH, self.sizeHint().height())
        if self.isVisible():
            self.move(left, bottom - self.height() + 1)

    def place(self) -> None:
        area = QGuiApplication.primaryScreen().availableGeometry()
        self.move(area.center().x() - self.width() // 2, area.bottom() - self.height() - 16)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.app.own_window(self)

    def mousePressEvent(self, e) -> None:
        self.drag = e.globalPosition().toPoint() - self.pos()

    def mouseMoveEvent(self, e) -> None:
        if self.drag is not None:
            self.move(e.globalPosition().toPoint() - self.drag)

    def mouseReleaseEvent(self, e) -> None:
        self.drag = None


class Note(QWidget):
    """The answer to a question, kept on the screen until it is closed or the
    next answer replaces it. Left out of the pictures the model gets."""

    WIDTH = 400

    def __init__(self, app: "App") -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool,
        )
        self.app, self.text, self.drag, self.placed = app, "", None, False
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedWidth(self.WIDTH)
        self.frame = QFrame(objectName="note")
        self.ask, self.answer = label("title", True), label("answer", True)
        self.answer.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.answer.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeading)
        self.copy, self.close_it = QToolButton(objectName="note_copy"), QToolButton(objectName="note_close")
        for b, slot in ((self.copy, self._copy), (self.close_it, self.hide)):
            b.setFont(theme.icon_font())
            b.clicked.connect(lambda *_, slot=slot: slot())
        top = QHBoxLayout()
        top.setSpacing(4)
        top.addWidget(self.ask, 1)
        for b in (self.copy, self.close_it):
            top.addWidget(b, 0, Qt.AlignmentFlag.AlignTop)
        page = QWidget(objectName="note_page")
        inner = QVBoxLayout(page)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.addWidget(self.answer)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(page)
        box = QVBoxLayout(self.frame)
        box.setContentsMargins(20, 12, 20, 20)
        box.setSpacing(8)
        box.addLayout(top)
        box.addWidget(self.scroll)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.frame)

    def _icon(self, b: QToolButton, glyph: str, name: str) -> None:
        self.app.bar.icon(b, glyph, name)

    def write(self, ask: str, text: str) -> None:
        self.text = text
        rtl = theme.rtl(text)
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft if rtl else Qt.LayoutDirection.LeftToRight)
        ask = " ".join(ask.split())
        self.ask.setText(theme.directed(ask[:120] + ("…" if len(ask) > 120 else "")))
        self.answer.setText("\n".join(theme.directed(line) if line else "" for line in text.split("\n")))
        self._icon(self.copy, "copy", "note_copy")
        self._icon(self.close_it, "close", "note_close")
        self.setAccessibleName(text[:600])
        area = QGuiApplication.primaryScreen().availableGeometry()
        wide = self.WIDTH - 20 - 20 - 14  # margins, and room for a scroll bar
        self.scroll.setFixedHeight(min(self.answer.heightForWidth(wide) + 8, area.height() * 6 // 10))
        self.scroll.verticalScrollBar().setValue(0)
        self.layout().activate()
        self.resize(self.WIDTH, self.sizeHint().height())
        if not self.placed:  # later answers stay where the user dragged it
            self.placed = True
            self.move(area.right() - self.WIDTH - 24, area.top() + 24)
        self.show()
        self.raise_()

    def _copy(self) -> None:
        QGuiApplication.clipboard().setText(self.text)
        self._icon(self.copy, "check", "note_copy")

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.app.own_window(self)

    def mousePressEvent(self, e) -> None:
        self.drag = e.globalPosition().toPoint() - self.pos()

    def mouseMoveEvent(self, e) -> None:
        if self.drag is not None:
            self.move(e.globalPosition().toPoint() - self.drag)

    def mouseReleaseEvent(self, e) -> None:
        self.drag = None


class SettingsWindow(QWidget):
    def __init__(self, app: "App") -> None:
        super().__init__(objectName="settings")
        self.app = app
        self.setWindowIcon(app_icon())
        self.setMinimumSize(420, 480)
        self.resize(600, 760)
        self.outer = QVBoxLayout(self)
        self.outer.setContentsMargins(0, 0, 0, 0)
        self.build()

    def build(self) -> None:
        while self.outer.count():
            old = self.outer.takeAt(0).widget()
            if old is not None:
                old.deleteLater()
        t, s = self.app.t, self.app.settings
        self.setWindowTitle(t("title"))
        self.setLayoutDirection(self.app.direction())
        page = QWidget(objectName="page")
        col = QVBoxLayout(page)
        col.setContentsMargins(24, 24, 24, 24)
        col.setSpacing(8)

        def add(widget, text: str = "", gap: int = 0):
            if gap:
                col.addSpacing(gap)
            if text:
                widget.setText(text)
            col.addWidget(widget)
            return widget

        def section(key: str):
            add(label("section"), t(key), 16)

        def check(key: str, value: bool) -> QCheckBox:
            box = add(Check(), t(key))
            box.setChecked(value)
            return box

        def field(key: str, widget):
            name = add(QLabel(), t(key))
            name.setWordWrap(True)
            name.setBuddy(widget)
            widget.setAccessibleName(t(key))
            return add(widget)

        def combo(key: str, options: list[tuple[str, str]], value: str) -> Combo:
            box = Combo()
            for data, text in options:
                box.addItem(("\u200f" if s.language == "ar" and theme.rtl(text) else "") + text, data)
            box.setCurrentIndex(max(0, box.findData(value)))
            return field(key, box)

        add(label("headline"), ("\u200f" if s.language == "ar" else "") + t("title"))
        section("sec_consent")
        add(label("help", True), t("consent_body"))
        self.consent = check("consent", s.consent)

        section("sec_brain")
        self.brain = combo("brain", [(b, t(f"brain_{b}")) for b in store.BRAINS], s.brain)
        self.plan_part = QWidget()
        plan_box = QVBoxLayout(self.plan_part)
        plan_box.setContentsMargins(0, 0, 0, 0)
        plan_help = label("help", True)
        plan_help.setText(t("plus_help"))
        self.plan_test = button("outlined")
        self.plan_test.setText(t("plan_test"))
        self.plan_test.clicked.connect(self.test_plan)
        self.plan_state = label("help", True)
        self.plan_model = Combo()
        for data, key in zip(store.PLAN_MODELS, ("pm_fast", "pm_full")):
            self.plan_model.addItem(("\u200f" if s.language == "ar" else "") + t(key), data)
        self.plan_model.setCurrentIndex(store.PLAN_MODELS.index(s.plan_model))
        self.plan_model.setAccessibleName(t("plan_model"))
        model_name = QLabel(t("plan_model"))
        model_name.setBuddy(self.plan_model)
        plan_row = QHBoxLayout()
        plan_row.addWidget(self.plan_test)
        plan_row.addStretch(1)
        plan_box.addWidget(plan_help)
        plan_box.addLayout(plan_row)
        plan_box.addWidget(self.plan_state)
        plan_box.addWidget(model_name)
        plan_box.addWidget(self.plan_model)
        add(self.plan_part)
        page_col, self.key_part = col, QWidget()
        col = QVBoxLayout(self.key_part)
        col.setContentsMargins(0, 0, 0, 0)
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self.key.setPlaceholderText(t("key_saved") if store.read_key() else t("key_hint"))
        self.key.setAccessibleName(t("sec_key"))
        add(self.key)
        add(label("help", True), t("key_help"))
        row = QHBoxLayout()
        self.test, self.forget = button("outlined"), button("text")
        self.test.setText(t("key_test"))
        self.forget.setText(t("key_delete"))
        self.test.clicked.connect(self.test_key)
        self.forget.clicked.connect(self.delete_key)
        row.addWidget(self.test)
        row.addWidget(self.forget)
        row.addStretch(1)
        col.addLayout(row)
        self.key_state = add(label("help", True))
        col = page_col
        add(self.key_part)

        section("sec_chat")
        self.chat = combo("chat", [(c, t(f"chat_{c}")) for c in store.CHATS], s.chat)

        section("sec_control")
        self.mode = combo("mode", [(m, t(f"mode_{m}")) for m in store.MODES], s.mode)
        self.speed = QSlider(Qt.Orientation.Horizontal)
        self.speed.setRange(1, 5)
        self.speed.setPageStep(1)
        self.speed.setValue(s.pointer_speed)
        field("speed", self.speed)
        ends = QHBoxLayout()
        for key in ("slow", "fast"):
            end = label("help")
            end.setText(t(key))
            ends.addWidget(end)
            if key == "slow":
                ends.addStretch(1)
        col.addLayout(ends)
        self.hotkey = combo("hotkey", [(h, h.title().replace("+", " + ")) for h in HOTKEYS], s.hotkey)

        section("sec_wake")
        self.wake = check("wake", s.wake)
        self.name = QLineEdit(s.name)
        self.name.setMaxLength(30)
        field("name", self.name)
        add(label("help", True), t("wake_help"))
        self.get = button("outlined")
        self.get.setText(t("wake_get"))
        self.get.clicked.connect(self.download)
        get_row = QHBoxLayout()
        get_row.addWidget(self.get)
        get_row.addStretch(1)
        col.addLayout(get_row)
        self.get_state = add(label("help", True))
        if not wake_problem():
            self.get.hide()
            self.get_state.setText(t("wake_ready"))
        self.once = check("mic_once", s.mic_once)
        add(label("help", True), t("mic_once_help"))
        self.follow = QSpinBox(buttonSymbols=QSpinBox.ButtonSymbols.NoButtons, minimum=8, maximum=300)
        self.follow.setValue(s.follow_up_s)
        field("follow_up_s", self.follow)

        section("sec_voice")
        self.dialect = combo("dialect", [(d, t(f"dialect_{d}")) for d in store.DIALECTS], s.dialect)
        self.api_voice = QWidget()
        page_col, col = col, QVBoxLayout(self.api_voice)
        col.setContentsMargins(0, 0, 0, 0)
        self.voice = combo("voice", [(v, v.title()) for v in store.VOICES], s.voice)
        col, self.plan_voice = page_col, QWidget()
        add(self.api_voice)
        voice_box = QVBoxLayout(self.plan_voice)
        voice_box.setContentsMargins(0, 0, 0, 0)
        page_col, col = col, voice_box
        self.hearing = combo("hearing", [(h, t(f"hearing_{h}")) for h in store.HEARING], s.hearing)
        self.reply_voice = combo("plan_voice", [(v, t(f"pv_{v}")) for v in store.PLAN_VOICES], s.plan_voice)
        self.windows_voice = QWidget()
        voice_box.addWidget(self.windows_voice)
        col, voice_box = page_col, QVBoxLayout(self.windows_voice)
        voice_box.setContentsMargins(0, 0, 0, 0)
        arabic = talk.has_arabic_voice()
        voice_state = label("help", True)
        voice_state.setText(t("voice_ready" if arabic else "voice_missing"))
        voice_box.addWidget(voice_state)
        if not arabic:
            get_voice = button("outlined")
            get_voice.setText(t("voice_get"))
            get_voice.clicked.connect(lambda: os.startfile("ms-settings:speech"))
            voice_row = QHBoxLayout()
            voice_row.addWidget(get_voice)
            voice_row.addStretch(1)
            voice_box.addLayout(voice_row)
        add(self.plan_voice)
        self.headphones = check("headphones", s.headphones)
        self.voice_confirm = check("voice_confirm", s.voice_confirm)
        add(label("help", True), t("voice_confirm_help"))

        page_col, self.cost_part = col, QWidget()
        col = QVBoxLayout(self.cost_part)
        col.setContentsMargins(0, 0, 0, 0)
        section("sec_cost")
        names = [(store.MODELS[0], t("model_full")), (store.MODELS[1], t("model_mini"))]
        self.model = combo("model", names, s.model)
        self.max_usd = QDoubleSpinBox(buttonSymbols=QDoubleSpinBox.ButtonSymbols.NoButtons, minimum=0, maximum=1000, singleStep=0.5, decimals=2, prefix="$ ")
        self.max_usd.setValue(s.max_usd)
        field("max_usd", self.max_usd)
        col = page_col
        add(self.cost_part)
        self.idle = QSpinBox(buttonSymbols=QSpinBox.ButtonSymbols.NoButtons, minimum=0, maximum=240)
        self.idle.setValue(s.idle_minutes)
        field("idle_minutes", self.idle)
        self.language = combo("language", [("ar", "العربية"), ("en", "English")], s.language)
        col.addStretch(1)

        for box in (self.brain, self.chat, self.reply_voice):
            box.currentIndexChanged.connect(self.show_brain)
        self.show_brain()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        self.outer.addWidget(scroll, 1)
        foot = QWidget(objectName="page")
        bottom = QHBoxLayout(foot)
        bottom.setContentsMargins(24, 12, 24, 16)
        self.result = label("help", True)
        bottom.addWidget(self.result, 1)
        save = button("filled")
        save.setText(t("save"))
        save.clicked.connect(self.save)
        bottom.addWidget(save)
        self.outer.addWidget(foot)

    def show_brain(self) -> None:
        """Only what the chosen way of running needs."""
        plus = self.brain.currentData() == "plus"
        for part in (self.plan_part, self.plan_voice):
            part.setVisible(plus)
        for part in (self.key_part, self.api_voice, self.cost_part):
            part.setVisible(not plus)
        chat = self.chat.currentData()
        self.windows_voice.setVisible(self.reply_voice.currentData() == "windows")
        self.reply_voice.setEnabled(chat in ("both", "voice"))
        self.hearing.setEnabled(chat != "type")
        self.headphones.setEnabled(chat in ("both", "voice"))
        self.voice_confirm.setEnabled(chat != "type")
        self.wake.setEnabled(chat != "type")
        self.once.setEnabled(plus and chat != "type")

    def test_plan(self) -> None:
        self.show_plan("plan_testing")
        signal = self.app.bridge.plan_tested
        threading.Thread(target=lambda: signal.emit(plan.status()), daemon=True).start()

    def show_plan(self, key: str) -> None:
        self.plan_test.setEnabled(key != "plan_testing")
        self.mark(self.plan_state, key, "plan_ok")

    def mark(self, where: QLabel, key: str, good: str) -> None:
        where.setObjectName("good" if key == good else "error" if key.startswith("err") else "help")
        where.style().unpolish(where)
        where.style().polish(where)
        where.setText(self.app.t(key))

    def values(self) -> store.Settings:
        s = store.Settings(helper_model=self.app.settings.helper_model)
        s.language, s.model = self.language.currentData(), self.model.currentData()
        s.brain = self.brain.currentData()
        s.mode, s.hotkey = self.mode.currentData(), self.hotkey.currentData()
        s.chat, s.headphones = self.chat.currentData(), self.headphones.isChecked()
        s.hearing, s.plan_voice = self.hearing.currentData(), self.reply_voice.currentData()
        s.plan_model = self.plan_model.currentData()
        s.wake, s.name = self.wake.isChecked(), self.name.text()
        s.voice, s.dialect = self.voice.currentData(), self.dialect.currentData()
        s.follow_up_s, s.mic_once = self.follow.value(), self.once.isChecked()
        s.voice_confirm, s.consent = self.voice_confirm.isChecked(), self.consent.isChecked()
        s.pointer_speed, s.idle_minutes = self.speed.value(), self.idle.value()
        s.max_usd = self.max_usd.value()
        return store._clamped(s)

    def save(self) -> None:
        if key := self.key.text().strip():
            store.write_key(key)
        problem = self.app.apply(self.values())
        self.build()
        self.result.setText(problem or self.app.t("next_session" if self.app.running else "saved"))

    def test_key(self) -> None:
        if key := self.key.text().strip():
            store.write_key(key)
            self.key.clear()
            self.key.setPlaceholderText(self.app.t("key_saved"))
        key, model = store.read_key(), self.model.currentData()
        if not key:
            self.show_key_state("err_no_key")
            return
        self.test.setEnabled(False)
        self.show_key_state("key_testing")
        signal = self.app.bridge.key_tested
        threading.Thread(target=lambda: signal.emit(check_key(key, model)), daemon=True).start()

    def download(self) -> None:
        self.get.setEnabled(False)
        signal = self.app.bridge.download

        def work():
            try:
                local_speech.install(QUICK, lambda done: signal.emit(done * 0.24))
                local_speech.install(WAKE_MODEL, lambda done: signal.emit(0.24 + done * 0.76))
            except Exception:
                signal.emit(-1.0)
            else:
                signal.emit(2.0)

        self.show_download(0.0)
        threading.Thread(target=work, daemon=True).start()

    def show_download(self, done: float) -> None:
        t = self.app.t
        self.get.setEnabled(done == -1)
        self.get.setVisible(done <= 1)
        if done < 0:
            self.get_state.setText(t("err_download"))
        elif done <= 1:
            self.get_state.setText(t("wake_getting", n=round(done * 100)))
        else:
            self.get_state.setText(t("wake_ready"))
            self.app.arm()

    def show_key_state(self, key: str) -> None:
        self.test.setEnabled(key != "key_testing")
        self.mark(self.key_state, key, "key_ok")

    def delete_key(self) -> None:
        store.delete_key()
        self.key.clear()
        self.key.setPlaceholderText(self.app.t("key_hint"))
        self.key_state.setText("")

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.app.own_window(self)


class App(QObject):
    def __init__(self, qt: QApplication, engine_type=Engine) -> None:
        super().__init__()
        self.qt = qt
        self.settings = store.load()
        self.running = self.muted = False
        self.asleep = self.by_name = False  # not listening until called
        self.bridge = Bridge()
        self.engine = engine_type(lambda kind, **data: self.bridge.event.emit(kind, data))
        self.bridge.event.connect(self.on_event)
        self.overlays: dict[int, Overlay] = {}  # one for each screen that was marked
        self.bar = Bar(self)
        self.note = Note(self)
        self.window = SettingsWindow(self)
        self.bridge.key_tested.connect(self.window.show_key_state)
        self.bridge.plan_tested.connect(self.window.show_plan)
        self.bridge.download.connect(self.window.show_download)
        self.tray = QSystemTrayIcon(app_icon(), self)
        self.tray.activated.connect(self._tray_clicked)
        self.menu = QMenu()
        self.tray.setContextMenu(self.menu)
        self.hotkey = Hotkey(self.toggle)
        qt.installNativeEventFilter(self.hotkey)
        qt.styleHints().colorSchemeChanged.connect(lambda _: self.restyle())
        self.restyle()

    def t(self, key: str, **values) -> str:
        return words.text(key, self.settings.language, **values)

    def direction(self):
        return Qt.LayoutDirection.RightToLeft if self.settings.language == "ar" else Qt.LayoutDirection.LeftToRight

    def restyle(self) -> None:
        self.qt.setPalette(theme.palette())
        self.qt.setStyleSheet(theme.sheet())
        self.bar.retext()
        self.menu.clear()
        for key, slot in (("show", self.show_bar), ("settings", self.open_settings), ("quit", self.quit)):
            action = QAction(self.t(key), self.menu)
            action.triggered.connect(slot)
            self.menu.addAction(action)
        self.tray.setToolTip(self.t("title"))
        if not self.running:
            self.bar.say(self.t("idle"), "")

    def begin(self) -> None:
        self.tray.show()
        self.bar.show()
        self.bar.fit()
        self.bar.place()
        if not self.hotkey.set(self.settings.hotkey):
            self.bar.say(caption=self.t("err_hotkey"))
        if self.missing():
            self.open_settings()
        self.arm()

    def arm(self) -> None:
        """Wait for the name, when that is set up and nothing is running."""
        s = self.settings
        if self.running:
            return
        self.engine.unlisten()
        self.engine.prepare(s)
        if s.wake and not self.missing() and s.chat != "type" and local_speech.problem(WAKE_MODEL) is None:
            self.bar.say(self.t("loading"))
            self.engine.listen(s.name, s.speak)
        else:
            self.bar.say(self.t("idle"))

    def own_window(self, w: QWidget) -> None:
        """Keep a window out of the pictures and out of the agent's reach."""
        hwnd = int(w.winId())
        win.hide_from_capture(hwnd)
        self.engine.shield.hwnds.add(hwnd)

    def apply(self, s: store.Settings) -> str:
        """Save; "" or what could not be applied."""
        self.settings = s
        store.save(s)
        self.restyle()
        self.arm()
        return "" if self.hotkey.set(s.hotkey) else self.t("err_hotkey")

    # ---------------------------------------------------------------- actions
    def missing(self) -> str:
        """What the user still has to do before a session, as a TEXT key."""
        if not self.settings.consent:
            return "err_consent"
        if self.settings.brain == "plus":
            return "" if plan.find() else "err_codex"
        return "" if store.read_key() else "err_no_key"

    def start(self, called: bool = False) -> None:
        key = store.read_key() if self.settings.brain == "api" else ""
        if missing := self.missing():
            self.bar.say(caption=self.t(missing))
            self.open_settings()
            return
        self.running, self.muted = True, False
        self.window.hide()
        self.bar.set_running(True)
        self.bar.set_mic()
        self.bar.say(self.t("starting"), "")
        self.show_bar()
        settings = store.Settings(**vars(self.settings))
        if called:
            self.engine.answer_call(settings, key)
        else:
            self.engine.unlisten()
            self.engine.start(settings, key)

    def toggle(self) -> None:
        self.engine.end() if self.running else self.start()

    def toggle_mic(self) -> None:
        self.engine.mute(not (self.muted or self.asleep)) if self.running else self.start()

    def end_or_hide(self) -> None:
        self.engine.end() if self.running else self.bar.hide()

    def show_bar(self) -> None:
        self.bar.show()
        self.bar.raise_()

    def open_settings(self) -> None:
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()

    def _tray_clicked(self, why) -> None:
        if why == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_bar()

    def quit(self) -> None:
        self.engine.close()
        self.tray.hide()
        self.qt.quit()

    def marks(self, d: dict) -> Overlay:
        """The layer over the screen these marks belong to."""
        overlay = self.overlays.setdefault(d["screen"], Overlay())
        if not overlay.isVisible():
            overlay.begin(d["rect"])
        return overlay

    # ----------------------------------------------------------------- events
    def on_event(self, kind: str, d: dict) -> None:
        bar = self.bar
        if kind == "state":
            state = d["state"]
            if state == "listening" and self.settings.chat == "type":
                state = "typing"
            elif state == "listening" and self.muted:
                state = "muted"
            elif state in ("listening", "paused") and self.asleep:
                state = "asleep" if self.by_name else "asleep_button"
            bar.say(self.t(state, **({"name": self.settings.name} if state == "asleep" else {})))
        elif kind == "step":
            bar.say(self.t(d["key"], what=d["what"]))
        elif kind == "ran":
            if not d["ok"] and self.running:
                bar.say(caption=self.t("step_failed"))
        elif kind == "transcript":
            bar.say(caption=("" if d["role"] == "user" else "◂ ") + d["text"])
        elif kind == "note":
            self.note.write(d["ask"], d["text"])
        elif kind == "ear":
            self.asleep, self.by_name = d["asleep"], d["by_name"]
            bar.set_mic()
            bar.meter.set(0.0)
            bar.meter.setVisible(not self.asleep and self.settings.chat != "type")
        elif kind == "level":
            bar.meter.set(d["value"])
        elif kind == "muted":
            self.muted = d["on"]
            bar.set_mic()
            bar.say(self.t("muted" if self.muted else "listening"))
        elif kind == "confirm":
            bar.ask(d["id"], d["summary"], d["seconds"], d["voice"])
        elif kind == "confirm_done":
            bar.close_confirm(d["id"])
        elif kind == "target":
            self.marks(d).point(d["x"], d["y"], d["size"])
        elif kind == "draw":
            if "rect" not in d or d["verb"] in ("clear", "erase"):
                for overlay in self.overlays.values():
                    overlay.draw(d["verb"], d["args"], d.get("size", (1, 1)))
            else:
                self.marks(d).draw(d["verb"], d["args"], d["size"])
        elif kind == "ink":
            if d["shape"] == "rect":
                self.marks(d).draw("box", d["params"], d["size"], d["ttl_ms"] / 1000)
        elif kind == "notice":
            values = {k: v for k, v in d.items() if k in ("why", "n")}
            bar.say(caption=self.t(d["key"], **({"why": "", **values} if d["key"] in ("err_other", "tasks_left") else {})))
        elif kind == "cost":
            bar.state.setToolTip(f"≈ ${d['usd']:.3f}" if self.settings.brain == "api" else "")
        elif kind == "called":
            if not self.running:
                self.start(called=True)
        elif kind == "standby":
            if not self.running:
                bar.say(self.t("standby", name=self.settings.name))
        elif kind == "wake_failed":
            bar.say(self.t("idle"), self.t("err_wake"))
        elif kind == "ended":
            self.running = self.muted = self.asleep = False
            for overlay in self.overlays.values():
                overlay.end()
            bar.set_running(False)
            bar.set_mic()
            reason = d["reason"]
            message = self.t(reason, **({"why": d["why"]} if reason == "err_other" else {}))
            bar.say(self.t("idle"), message)
            self.arm()


def run() -> int:
    import sys

    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Freefall.Voice")
    mutex = win.kernel32.CreateMutexW(None, False, "Local\\FreefallVoice")
    if ctypes.get_last_error() == 183:  # already running
        return 0
    qt = QApplication(sys.argv)
    qt.setStyle("Fusion")
    qt.setQuitOnLastWindowClosed(False)
    app = App(qt)
    app.begin()
    code = qt.exec()
    win.kernel32.CloseHandle(mutex)
    return code
