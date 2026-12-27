"""Palette-aware styling.

The editor follows the desktop colour scheme instead of shipping its own
palette, so it looks native on KDE, GNOME, Hyprland and plain weston alike.
"""

from __future__ import annotations

from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QApplication, QWidget


def is_dark(app: QApplication | None = None) -> bool:
    app = app or QApplication.instance()
    if app is None:
        return True
    window = app.palette().color(QPalette.ColorRole.Window)
    return window.lightness() < 128


def colors(app: QApplication | None = None) -> dict[str, str]:
    app = app or QApplication.instance()
    palette = app.palette()
    dark = is_dark(app)

    def color(role: QPalette.ColorRole) -> QColor:
        return palette.color(role)

    window = color(QPalette.ColorRole.Window)
    base = color(QPalette.ColorRole.Base)
    accent = color(QPalette.ColorRole.Highlight)
    text = color(QPalette.ColorRole.WindowText)
    return {
        "window": window.name(),
        "base": base.name(),
        "card": base.name() if dark else "#ffffff",
        "text": text.name(),
        "muted": "#a6a6a6" if dark else "#5b5b5b",
        "border": "#3a3a3a" if dark else "#d7d7d7",
        "border_strong": "#4d4d4d" if dark else "#bdbdbd",
        "accent": accent.name(),
        "accent_hover": _shift(accent, 12 if dark else -12).name(),
        "accent_text": color(QPalette.ColorRole.HighlightedText).name(),
        "hover": "#2c2c2c" if dark else "#f2f2f2",
        "pressed": "#202020" if dark else "#e8e8e8",
        "ok": "#4caf72" if dark else "#1d7f43",
        "warn": "#e0a341" if dark else "#8a5a00",
        "error": "#e06c75" if dark else "#b3261e",
        "info": "#6aa9e0" if dark else "#1a5f9e",
        "chip": "rgba(128, 128, 128, 0.18)",
        "drop": "#4c9bea" if dark else "#2b7cd3",
    }


def _shift(color: QColor, delta: int) -> QColor:
    """Lighten (positive delta) or darken (negative delta) a colour."""
    result = QColor(color)
    result = result.lighter(100 + delta) if delta >= 0 else result.darker(100 - delta)
    return result


def repolish(widget: QWidget) -> None:
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def stylesheet(app: QApplication | None = None) -> str:
    c = colors(app)
    return f"""
    QWidget {{
        color: {c['text']};
    }}
    QMainWindow, QDialog {{
        background: {c['window']};
    }}
    QLabel#Title {{
        font-size: 22px;
        font-weight: 600;
    }}
    QLabel#Subtitle, QLabel#Muted {{
        color: {c['muted']};
    }}
    QLabel#Chip {{
        background: {c['chip']};
        border-radius: 7px;
        padding: 2px 8px;
        font-size: 11px;
        color: {c['muted']};
    }}
    QFrame#Card {{
        background: {c['card']};
        border: 1px solid {c['border']};
        border-radius: 12px;
    }}
    QFrame#Card[dropActive="true"] {{
        border: 2px dashed {c['drop']};
        background: {c['hover']};
    }}
    QFrame#Card[disabledSeat="true"] {{
        border-style: dotted;
    }}
    QFrame#Banner {{
        border-radius: 10px;
        padding: 8px 12px;
        background: {c['hover']};
        border: 1px solid {c['border']};
    }}
    QFrame#Banner[level="error"] {{
        border: 1px solid {c['error']};
    }}
    QFrame#Banner[level="warning"] {{
        border: 1px solid {c['warn']};
    }}
    QFrame#Banner[level="ok"] {{
        border: 1px solid {c['border']};
    }}
    QPushButton {{
        padding: 6px 12px;
        border-radius: 8px;
        border: 1px solid {c['border_strong']};
        background: {c['card']};
    }}
    QPushButton:hover {{
        background: {c['hover']};
    }}
    QPushButton:disabled {{
        color: {c['muted']};
        border-color: {c['border']};
    }}
    QPushButton#Primary {{
        background: {c['accent']};
        color: {c['accent_text']};
        border: 1px solid {c['accent']};
        font-weight: 600;
    }}
    QPushButton#Primary:hover {{
        background: {c['accent_hover']};
        border-color: {c['accent_hover']};
    }}
    QPushButton#Primary:pressed {{
        background: {c['accent']};
    }}
    QPushButton:pressed {{
        background: {c['pressed']};
    }}
    QPushButton#Danger {{
        border: 1px solid {c['error']};
        color: {c['error']};
    }}
    QPushButton#Danger:hover {{
        background: {c['hover']};
    }}
    QMenuBar {{
        background: {c['window']};
        border-bottom: 1px solid {c['border']};
    }}
    QMenuBar::item {{
        padding: 4px 10px;
        background: transparent;
    }}
    QMenuBar::item:selected, QMenuBar::item:pressed {{
        background: {c['hover']};
        border-radius: 6px;
    }}
    QMenu {{
        background: {c['card']};
        border: 1px solid {c['border']};
        padding: 4px;
    }}
    QMenu::item {{
        padding: 6px 24px 6px 12px;
        border-radius: 6px;
    }}
    QMenu::item:selected {{
        background: {c['accent']};
        color: {c['accent_text']};
    }}
    QMenu::separator {{
        height: 1px;
        background: {c['border']};
        margin: 4px 6px;
    }}
    QStatusBar {{
        background: {c['window']};
        color: {c['muted']};
        border-top: 1px solid {c['border']};
    }}
    QStatusBar::item {{
        border: none;
    }}
    QToolBar {{
        background: {c['window']};
        border: none;
        spacing: 6px;
        padding: 4px;
    }}
    QToolBar::separator {{
        width: 1px;
        background: {c['border']};
        margin: 4px 6px;
    }}
    QTabWidget::pane {{
        border: 1px solid {c['border']};
        border-radius: 8px;
        top: -1px;
    }}
    QTabBar::tab {{
        background: transparent;
        color: {c['muted']};
        padding: 6px 14px;
        border: 1px solid transparent;
        border-top-left-radius: 7px;
        border-top-right-radius: 7px;
    }}
    QTabBar::tab:selected {{
        background: {c['card']};
        color: {c['text']};
        border-color: {c['border']};
        border-bottom-color: {c['card']};
    }}
    QTabBar::tab:hover:!selected {{
        color: {c['text']};
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 12px;
        margin: 2px;
    }}
    QScrollBar::handle:vertical {{
        background: {c['border_strong']};
        border-radius: 5px;
        min-height: 28px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {c['muted']};
    }}
    QScrollBar:horizontal {{
        background: transparent;
        height: 12px;
        margin: 2px;
    }}
    QScrollBar::handle:horizontal {{
        background: {c['border_strong']};
        border-radius: 5px;
        min-width: 28px;
    }}
    QScrollBar::handle:horizontal:hover {{
        background: {c['muted']};
    }}
    QScrollBar::add-line, QScrollBar::sub-line {{
        width: 0;
        height: 0;
    }}
    QScrollBar::add-page, QScrollBar::sub-page {{
        background: transparent;
    }}
    QGroupBox {{
        border: 1px solid {c['border']};
        border-radius: 9px;
        margin-top: 10px;
        padding-top: 6px;
    }}
    QGroupBox::title {{
        subcontrol-origin: margin;
        left: 10px;
        padding: 0 4px;
        color: {c['muted']};
    }}
    QLineEdit, QComboBox, QPlainTextEdit, QTextBrowser {{
        background: {c['base']};
        border: 1px solid {c['border']};
        border-radius: 7px;
        padding: 4px 6px;
        selection-background-color: {c['accent']};
        selection-color: {c['accent_text']};
    }}
    QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus {{
        border: 1px solid {c['accent']};
    }}
    QComboBox::drop-down {{
        border: none;
        width: 18px;
    }}
    QTableWidget {{
        background: {c['base']};
        border: 1px solid {c['border']};
        border-radius: 10px;
        gridline-color: {c['border']};
        selection-background-color: {c['accent']};
        selection-color: {c['accent_text']};
    }}
    QHeaderView::section {{
        background: {c['window']};
        border: none;
        border-bottom: 1px solid {c['border']};
        padding: 6px;
        font-weight: 600;
    }}
    QScrollArea {{
        border: none;
        background: transparent;
    }}
    QToolTip {{
        background: {c['card']};
        color: {c['text']};
        border: 1px solid {c['border_strong']};
        padding: 4px;
    }}
    """


def apply(app: QApplication | None = None) -> None:
    app = app or QApplication.instance()
    if app is not None:
        app.setStyleSheet(stylesheet(app))
