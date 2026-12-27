"""Status panel, restart warnings and the keep-or-revert window."""
import json
import subprocess
import time

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QDialog, QDockWidget, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout

from ..daemon import MARKER, PENDING
from ..escalate import run_agent


def pending():
    try:
        return json.loads(PENDING.read_text())
    except (OSError, ValueError):
        return None


def _state(unit):
    try:
        return subprocess.run(["systemctl", "is-active", unit], capture_output=True,
                              text=True, timeout=3).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def report(layout):
    lines = [f"Control service: {_state('multiseatd')}",
             f"Login screen: {_state('display-manager')}",
             "Desktop: replaced by multiseat" if MARKER.exists() else "Desktop: normal"]
    wait = pending()
    if wait:
        lines.append(f"UNCONFIRMED CHANGE: reverts in {max(0, int(wait['deadline'] - time.time()))} s")
    for card in ("card0", "card1", "card2"):
        if _state(f"multiseat-dlm-{card}") == "active":
            lines.append(f"Lease manager ({card}): active")
    for seat in layout.seats:
        state = _state(f"multiseat-{seat.id}") if seat.managed else "normal desktop"
        lines.append(f"\n{seat.name} [{seat.id}]: {state}")
        lines.append(f"  account: {seat.account_name or 'throwaway'}")
        for device in layout.devices_for(seat.id):
            lines.append(f"  {device.kind}: {device.name}" + ("" if device.connected else " (unplugged)"))
    return "\n".join(lines)


def restart_warning(plan):
    units = sorted({a.data["unit"] for a in plan.actions if a.kind in ("start_unit", "stop_unit")
                    and str(a.data.get("unit", "")).startswith("multiseat-seat")})
    if not units:
        return ""
    return ("These seat displays will start, restart or stop, and open apps there will close:\n\n"
            + "\n".join(units) + "\n\nContinue?")


class KeepDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Is everything working?")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        page = QVBoxLayout(self)
        self.label = QLabel()
        page.addWidget(self.label)
        row = QHBoxLayout()
        for text, verb in (("Revert now", "revert"), ("Keep changes", "confirm")):
            button = QPushButton(text)
            button.setAutoDefault(verb == "revert")
            button.clicked.connect(lambda _=False, v=verb: self._send(v))
            row.addWidget(button)
        page.addLayout(row)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(500)
        self._tick()

    def _tick(self):
        wait = pending()
        if not wait:
            self.accept()
            return
        left = max(0, int(wait["deadline"] - time.time()))
        self.label.setText(f"Keep these changes? Reverting in {left} seconds.")

    def _send(self, verb):
        try:
            result = run_agent(verb, {})
            if result.ok:
                self.accept()
            else:
                self.label.setText("; ".join(result.errors))
        except Exception as error:
            self.label.setText(str(error))


def attach(window):
    """Add a live status dock and watch for unconfirmed changes."""
    dock = QDockWidget("Status", window)
    view = QPlainTextEdit(readOnly=True)
    dock.setWidget(view)
    window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    shown = []

    def tick():
        view.setPlainText(report(window.layout))
        if pending() and not shown:
            shown.append(KeepDialog(window))
            shown[0].finished.connect(shown.clear)
            shown[0].show()

    timer = QTimer(window)
    timer.timeout.connect(tick)
    timer.start(3000)
    tick()
