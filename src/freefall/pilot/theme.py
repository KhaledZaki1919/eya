"""Material 3 roles, type and shape for the desktop windows. Widgets use the
role names; the two tables below are the only place colors are written."""

from __future__ import annotations

import unicodedata

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QPalette

LIGHT = dict(
    primary="#006a6a",
    on_primary="#ffffff",
    primary_container="#9cf1f0",
    on_primary_container="#002020",
    secondary_container="#cce8e7",
    on_secondary_container="#051f1f",
    tertiary="#4b607c",
    error="#ba1a1a",
    on_error="#ffffff",
    error_container="#ffdad6",
    on_error_container="#410002",
    surface="#f4fbfa",
    surface_container="#e9efee",
    surface_container_high="#e3e9e9",
    on_surface="#161d1d",
    on_surface_variant="#3f4948",
    outline="#6f7979",
    outline_variant="#bec9c8",
)
DARK = dict(
    primary="#80d5d4",
    on_primary="#003737",
    primary_container="#004f4f",
    on_primary_container="#9cf1f0",
    secondary_container="#324b4b",
    on_secondary_container="#cce8e7",
    tertiary="#b3c8e8",
    error="#ffb4ab",
    on_error="#690005",
    error_container="#93000a",
    on_error_container="#ffdad6",
    surface="#0e1514",
    surface_container="#1a2121",
    surface_container_high="#252b2b",
    on_surface="#dde4e3",
    on_surface_variant="#bec9c8",
    outline="#889392",
    outline_variant="#3f4948",
)
# Segoe Fluent Icons / MDL2 code points.
ICONS = dict(
    mic="\ue720",
    mic_off="\uf781",
    stop="\ue71a",
    settings="\ue713",
    keyboard="\ue765",
    close="\ue8bb",
    send="\ue724",
    copy="\ue8c8",
    check="\ue73e",
    start="\ue768",
)


def roles() -> dict[str, str]:
    dark = QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    return DARK if dark else LIGHT


def color(role: str, alpha: int = 255) -> QColor:
    c = QColor(roles()[role])
    c.setAlpha(alpha)
    return c


def icon_font(px: int = 20) -> QFont:
    families = QFontDatabase.families()
    f = QFont("Segoe Fluent Icons" if "Segoe Fluent Icons" in families else "Segoe MDL2 Assets")
    f.setPixelSize(px)
    return f


def text_font(px: int = 14, weight: int = 400) -> QFont:
    f = QFont("Segoe UI")
    f.setPixelSize(px)
    f.setWeight(QFont.Weight(weight))
    return f


def palette() -> QPalette:
    """For what the style sheet leaves to the style: check marks, the slider."""
    p, r = QPalette(), roles()
    for part, role in (
        (QPalette.ColorRole.Window, "surface_container_high"),
        (QPalette.ColorRole.Base, "surface"),
        (QPalette.ColorRole.Button, "surface_container_high"),
        (QPalette.ColorRole.Text, "on_surface"),
        (QPalette.ColorRole.WindowText, "on_surface"),
        (QPalette.ColorRole.ButtonText, "on_surface"),
        (QPalette.ColorRole.PlaceholderText, "on_surface_variant"),
        (QPalette.ColorRole.Highlight, "primary"),
        (QPalette.ColorRole.HighlightedText, "on_primary"),
        (QPalette.ColorRole.Accent, "primary"),
    ):
        p.setColor(part, QColor(r[role]))
    return p


def rtl(text: str) -> bool:
    """The first letter with a direction is Arabic or Hebrew."""
    return next((unicodedata.bidirectional(c) in ("R", "AL") for c in text if c.isalpha()), False)


def directed(text: str) -> str:
    """Text that keeps its own direction, so its full stop lands at its end."""
    return ("\u200f" if rtl(text) else "\u200e") + text


def sheet() -> str:
    r = roles()
    return """
* {{ font-family: "Segoe UI"; font-size: 14px; color: {on_surface}; }}
#settings, #page {{ background: {surface}; }}
#bar {{ background: {surface_container_high}; border: 1px solid {outline_variant}; border-radius: 28px; }}
#card {{ background: {surface_container_high}; border: 1px solid {outline_variant}; border-radius: 16px; }}
#note {{ background: {surface_container_high}; border: 1px solid {outline_variant}; border-radius: 16px; }}
#note QScrollArea, #note #note_page {{ background: transparent; }}
QLabel#answer {{ font-size: 16px; selection-background-color: {primary}; selection-color: {on_primary}; }}
QLabel#state {{ font-size: 14px; font-weight: 600; }}
QLabel#caption, QLabel#help {{ color: {on_surface_variant}; font-size: 13px; }}
QLabel#headline {{ font-size: 24px; }}
QLabel#section {{ font-size: 16px; font-weight: 600; color: {primary}; }}
QLabel#title {{ font-size: 16px; font-weight: 600; }}
QLabel#error {{ color: {error}; }}
QLabel#good {{ color: {primary}; }}
QPushButton {{ min-height: 40px; padding: 0 20px; border-radius: 20px; border: 2px solid transparent; font-weight: 600; }}
QPushButton[kind="filled"] {{ background: {primary}; color: {on_primary}; }}
QPushButton[kind="filled"]:hover {{ background: {on_primary_container}; color: {primary_container}; }}
QPushButton[kind="outlined"] {{ background: transparent; color: {primary}; border: 1px solid {outline}; }}
QPushButton[kind="outlined"]:hover, QPushButton[kind="text"]:hover {{ background: {secondary_container}; }}
QPushButton[kind="text"] {{ background: transparent; color: {primary}; padding: 0 12px; }}
QPushButton[kind="danger"] {{ background: {error}; color: {on_error}; }}
QPushButton[kind="danger"]:hover {{ background: {on_error_container}; color: {error_container}; }}
QPushButton:pressed {{ background: {secondary_container}; color: {on_secondary_container}; }}
QPushButton:focus {{ border: 2px solid {on_surface}; }}
QPushButton:disabled {{ background: {surface_container}; color: {outline}; }}
QToolButton {{ min-width: 40px; min-height: 40px; border-radius: 20px; border: 2px solid transparent; background: transparent; color: {on_surface_variant}; }}
QToolButton:hover, QToolButton:checked {{ background: {secondary_container}; color: {on_secondary_container}; }}
QToolButton:focus {{ border: 2px solid {primary}; }}
QToolButton#main {{ background: {primary}; color: {on_primary}; }}
QToolButton#main:hover {{ background: {on_primary_container}; color: {primary_container}; }}
QToolButton#stop {{ background: {error_container}; color: {on_error_container}; }}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{ min-height: 40px; padding: 0 12px; background: {surface}; border: 1px solid {outline}; border-radius: 8px; selection-background-color: {primary}; selection-color: {on_primary}; }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{ border: 2px solid {primary}; }}
QComboBox:disabled {{ border-color: {outline_variant}; }}
QComboBox::drop-down {{ border: 0; width: 28px; }}
QComboBox QAbstractItemView {{ background: {surface_container}; selection-background-color: {secondary_container}; selection-color: {on_secondary_container}; }}
QCheckBox {{ min-height: 40px; spacing: 12px; }}
QCheckBox:disabled {{ color: {outline}; }}
QCheckBox::indicator {{ width: 18px; height: 18px; border: 2px solid {on_surface_variant}; border-radius: 4px; }}
QCheckBox::indicator:checked {{ background: {primary}; border-color: {primary}; }}
QCheckBox::indicator:disabled {{ border-color: {outline_variant}; }}
QCheckBox::indicator:focus {{ border-color: {on_surface}; }}
QCheckBox:focus {{ color: {primary}; }}
QSlider {{ min-height: 40px; }}
QSlider::groove:horizontal {{ height: 6px; border-radius: 3px; background: {outline_variant}; }}
QSlider::sub-page:horizontal {{ height: 6px; border-radius: 3px; background: {primary}; }}
QSlider::handle:horizontal {{ width: 20px; margin: -7px 0; border-radius: 10px; background: {primary}; }}
QSlider::handle:horizontal:focus {{ background: {on_surface}; }}
QScrollArea {{ border: 0; }}
QToolTip {{ background: {on_surface}; color: {surface}; border: 0; padding: 4px 8px; }}
""".format(**r)
