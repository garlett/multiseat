"""The graphical multiseat layout editor.

The window is a thin, friendly layer over :mod:`multiseat.planner` and
:mod:`multiseat.escalate`: it edits a :class:`~multiseat.model.Layout`, shows a
live preview of what applying it would do, and never runs anything privileged
without an explicit click.
"""

from __future__ import annotations

import argparse
import getpass
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterable

from PyQt6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QBrush, QColor, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..backend import AppliedState, render_commands
from ..discovery import discover_all, merge_devices
from ..escalate import AgentResult, manual_command, run_agent
from ..host import Host, detect
from ..hotplug import HotplugEvent, HotplugWatcher
from ..model import (
    Device,
    Issue,
    Layout,
    LayoutError,
    MODE_LABELS,
    MODES,
    Seat,
    default_layout_path,
    load_or_new,
)
from ..planner import Plan, build_plan, filter_plan
from .. import gpu
from . import gpus, safety, theme
from .widgets import Banner, DeviceTable, SeatCard

DISCOVERY_TIMEOUT_MS = 8000
UNIT_POLL_MS = 4000
AUTOSAVE_MS = 500
AUTO_APPLY_MS = 1800

LEVEL_COLORS = {"error": "error", "warning": "warn", "info": "info"}


# --------------------------------------------------------------------- threading
class _Signals(QObject):
    result = pyqtSignal(object)
    error = pyqtSignal(str)
    finished = pyqtSignal()


class _Worker(QRunnable):
    """Run a callable on the Qt thread pool and report back on the GUI thread."""

    def __init__(self, function: Callable[[], Any]) -> None:
        super().__init__()
        self.function = function
        self.signals = _Signals()

    def run(self) -> None:  # noqa: D401 - QRunnable API
        try:
            value = self.function()
        except Exception as error:  # noqa: BLE001 - reported to the UI
            self.signals.error.emit(f"{type(error).__name__}: {error}")
        else:
            self.signals.result.emit(value)
        finally:
            self.signals.finished.emit()


# ------------------------------------------------------------------------ dialogs
class IssuesDialog(QDialog):
    """Full list of problems and notes, grouped by severity."""

    def __init__(self, issues: Iterable[Issue], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Problems and notes")
        self.resize(820, 520)
        c = theme.colors(QApplication.instance())

        page = QVBoxLayout(self)
        page.setSpacing(10)

        tree = QTreeWidget()
        tree.setColumnCount(3)
        tree.setHeaderLabels(["Level", "Seat", "Message"])
        tree.setRootIsDecorated(False)
        tree.setAlternatingRowColors(True)
        tree.header().setStretchLastSection(True)
        tree.setColumnWidth(0, 90)
        tree.setColumnWidth(1, 80)
        issues = list(issues)
        for issue in issues:
            item = QTreeWidgetItem([
                issue.level,
                issue.seat_id or "",
                issue.message,
            ])
            color = c[LEVEL_COLORS.get(issue.level, "muted")]
            item.setForeground(0, QBrush(QColor(color)))
            item.setForeground(2, QBrush(QColor(c["text"])))
            item.setToolTip(2, issue.message)
            tree.addTopLevelItem(item)
        if not issues:
            tree.addTopLevelItem(QTreeWidgetItem(["", "", "Everything looks good."]))
        tree.expandAll()
        page.addWidget(tree, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        page.addWidget(buttons)


class LogDialog(QDialog):
    """Show the log of an applied plan."""

    def __init__(self, title: str, lines: Iterable[str], *, ok: bool = True,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(880, 560)
        page = QVBoxLayout(self)
        status = QLabel("Applied successfully." if ok else "Apply failed. See the errors below.")
        status.setObjectName("Title" if not ok else "Subtitle")
        page.addWidget(status)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        body = "\n".join(lines)
        text.setPlainText(body or "Nothing to report.")
        text.setStyleSheet("font-family: monospace;")
        page.addWidget(text, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        page.addWidget(buttons)


class PreviewDialog(QDialog):
    """Review the filtered plan: changes, issues and copy-pasteable commands."""

    def __init__(self, plan: Plan, host: Host, commands: list[str], *,
                 read_only: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Preview" if read_only else "Review changes")
        self.resize(920, 660)
        self._commands = commands

        page = QVBoxLayout(self)
        page.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("Commands preview" if read_only else "Ready to apply")
        title.setObjectName("Title")
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(QLabel(plan.mode.replace("_", " ") + " mode"))
        page.addLayout(header)

        summary = QLabel(plan.summary())
        summary.setObjectName("Subtitle")
        summary.setWordWrap(True)
        page.addWidget(summary)

        warning = safety.restart_warning(plan)
        if warning and not read_only:
            notice = QLabel("Warning: " + warning.replace("\n\nContinue?", ""))
            notice.setWordWrap(True)
            page.addWidget(notice)

        if plan.skipped_seats:
            skipped = QLabel(
                f"{len(plan.skipped_seats)} seat(s) unchanged — devices move live, "
                "no compositor restart needed."
            )
            skipped.setObjectName("Muted")
            skipped.setWordWrap(True)
            page.addWidget(skipped)

        tabs = QTabWidget()
        changes = QTreeWidget()
        changes.setColumnCount(2)
        changes.setHeaderLabels(["Applies to", "Change"])
        changes.setRootIsDecorated(False)
        changes.setAlternatingRowColors(True)
        changes.header().setStretchLastSection(True)
        changes.setColumnWidth(0, 130)
        c = theme.colors(QApplication.instance())
        for action in plan.actions:
            item = QTreeWidgetItem([action.scope, action.summary])
            item.setForeground(0, QBrush(QColor(c["muted"])))
            item.setToolTip(1, action.summary)
            changes.addTopLevelItem(item)
        if not plan.actions:
            changes.addTopLevelItem(QTreeWidgetItem(["", "Nothing to do — already up to date."]))
        tabs.addTab(changes, f"Changes ({len(plan.actions)})")

        command_box = QPlainTextEdit()
        command_box.setReadOnly(True)
        command_box.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        command_box.setPlainText("\n".join(commands) or "# nothing to run")
        command_box.setStyleSheet("font-family: monospace;")
        tabs.addTab(command_box, "Commands")

        if plan.issues:
            issues_box = QListWidget()
            for issue in plan.issues:
                item = QListWidgetItem(f"{issue.level.upper():<7} {issue}")
                item.setForeground(QBrush(QColor(c[LEVEL_COLORS.get(issue.level, "muted")])))
                issues_box.addItem(item)
            tabs.addTab(issues_box, f"Notices ({len(plan.issues)})")

        page.addWidget(tabs, 1)

        footer = QHBoxLayout()
        copy = QPushButton("Copy commands")
        copy.clicked.connect(self._copy)
        footer.addWidget(copy)
        footer.addStretch(1)
        buttons = QDialogButtonBox()
        close = buttons.addButton("Cancel" if not read_only else "Close",
                                  QDialogButtonBox.ButtonRole.RejectRole)
        close.clicked.connect(self.reject)
        if not read_only:
            apply_button = buttons.addButton("Apply now", QDialogButtonBox.ButtonRole.AcceptRole)
            apply_button.setObjectName("Primary")
            apply_button.setEnabled(plan.ok)
            if not plan.ok:
                apply_button.setToolTip("Fix the problems listed under Notices first.")
            apply_button.clicked.connect(self.accept)
        page.addLayout(footer)
        page.addWidget(buttons)

    def _copy(self) -> None:
        QApplication.clipboard().setText("\n".join(self._commands))
        sender = self.sender()
        if isinstance(sender, QPushButton):
            sender.setText("Copied")
            QTimer.singleShot(1500, lambda: sender.setText("Copy commands"))


class DoctorDialog(QDialog):
    """Machine diagnostics with install hints."""

    def __init__(self, host: Host, checks: list[Issue], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Diagnostics")
        self.resize(860, 600)
        c = theme.colors(QApplication.instance())
        page = QVBoxLayout(self)
        page.setSpacing(10)

        title = QLabel(host.pretty_name or "This machine")
        title.setObjectName("Title")
        page.addWidget(title)
        subtitle = QLabel(
            f"{host.family} · packages: {host.package_manager or 'unknown'} · "
            f"audio: {host.audio_server} · "
            f"root: {'yes' if host.is_root else 'no'}"
        )
        subtitle.setObjectName("Subtitle")
        page.addWidget(subtitle)

        tree = QTreeWidget()
        tree.setColumnCount(2)
        tree.setHeaderLabels(["Check", "Result"])
        tree.setRootIsDecorated(False)
        tree.setAlternatingRowColors(True)
        tree.header().setStretchLastSection(True)
        tree.setColumnWidth(0, 130)
        for issue in checks:
            item = QTreeWidgetItem([issue.level, str(issue)])
            item.setForeground(0, QBrush(QColor(c[LEVEL_COLORS.get(issue.level, "muted")])))
            item.setForeground(1, QBrush(QColor(c["text"])))
            tree.addTopLevelItem(item)

        for card in host.cards:
            detail = (
                f"{card.driver or 'unknown driver'} — "
                f"{len(card.connected)} of {len(card.connectors)} outputs connected"
                + (" (boot GPU)" if card.boot_vga else "")
            )
            item = QTreeWidgetItem([f"GPU {card.node}", detail])
            item.setForeground(0, QBrush(QColor(c["muted"])))
            tree.addTopLevelItem(item)

        for name in ("weston", "labwc", "sway", "cage"):
            path = host.tools.get(name)
            if not path:
                continue
            lease = "DRM lease ready" if host.lease_capable.get(name) else "no DRM lease support"
            item = QTreeWidgetItem([name, f"{path} — {lease}"])
            item.setForeground(0, QBrush(QColor(c["muted"])))
            tree.addTopLevelItem(item)

        tree.expandAll()
        page.addWidget(tree, 1)

        hint = host.install_command(["weston"])
        if hint:
            hint_label = QLabel(f"Missing a compositor? {hint}")
            hint_label.setObjectName("Muted")
            hint_label.setWordWrap(True)
            hint_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            page.addWidget(hint_label)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        page.addWidget(buttons)


class AppsDialog(QDialog):
    """Commands to launch inside a seat after its compositor starts."""

    def __init__(self, seat: Seat, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Extra apps — {seat.name}")
        self.resize(640, 420)
        page = QVBoxLayout(self)
        label = QLabel(
            "One shell command per line. Each runs inside the seat's Wayland "
            "session once its compositor is up."
        )
        label.setWordWrap(True)
        page.addWidget(label)
        self.editor = QPlainTextEdit()
        self.editor.setPlainText("\n".join(seat.apps))
        self.editor.setPlaceholderText("firefox\nxterm")
        self.editor.setStyleSheet("font-family: monospace;")
        page.addWidget(self.editor, 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        page.addWidget(buttons)

    def commands(self) -> list[str]:
        return [line.strip() for line in self.editor.toPlainText().splitlines() if line.strip()]


# --------------------------------------------------------------------- main window
class MainWindow(QMainWindow):
    def __init__(
        self,
        layout: Layout | None = None,
        host: Host | None = None,
        layout_path: str | Path | None = None,
        *,
        discover: Callable[[], list[Device]] = discover_all,
        agent: Callable[..., AgentResult] = run_agent,
        hotplug: bool = True,
    ) -> None:
        super().__init__()
        self.setWindowTitle("Multiseat")
        self.resize(1180, 820)

        self.layout_path = Path(layout_path) if layout_path else default_layout_path()
        system = Path("/etc/multiseat/layout.json")
        if layout is None and not layout_path and system.is_file():
            self.layout_path.parent.mkdir(parents=True, exist_ok=True)
            self.layout_path.write_text(system.read_text())  # shared by all seats
        self._discover = discover
        self._agent = agent
        self._error_text = ""

        if layout is None:
            try:
                layout = load_or_new(self.layout_path, getpass.getuser())
            except LayoutError as error:
                QMessageBox.warning(self, "Could not load layout", f"{error}\n\nStarting with a new layout.")
                layout = Layout.new(getpass.getuser())
        self.layout = layout
        self.host = host or detect()
        try:
            self.applied = AppliedState.load_cached()
        except Exception:  # noqa: BLE001 - state cache is best effort
            self.applied = AppliedState()
        self.plan: Plan = build_plan(self.layout, self.host)
        self.unit_states: dict[str, str] = {}

        self._pool = QThreadPool.globalInstance()
        self._workers: set[_Worker] = set()
        self._busy = 0
        self._pending_rescan = False
        self._cards: dict[str, SeatCard] = {}
        self._card_order: list[SeatCard] = []
        self._table_signature: tuple[Any, ...] = ()
        self._closing = False

        self._autosave = QTimer(self)
        self._autosave.setSingleShot(True)
        self._autosave.setInterval(AUTOSAVE_MS)
        self._autosave.timeout.connect(self._save_layout)

        self._auto_apply_timer = QTimer(self)
        self._auto_apply_timer.setSingleShot(True)
        self._auto_apply_timer.setInterval(AUTO_APPLY_MS)
        self._auto_apply_timer.timeout.connect(self._auto_apply)

        self._unit_timer = QTimer(self)
        self._unit_timer.setInterval(UNIT_POLL_MS)
        self._unit_timer.timeout.connect(self._poll_units)

        self._build_ui()
        self._build_actions()
        self._load_devices()
        self._rebuild_cards()
        self._refresh()

        self._watcher: HotplugWatcher | None = None
        if hotplug and not self._closing:
            self._start_watcher()

    # ------------------------------------------------------------------ ui setup
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        page = QVBoxLayout(central)
        page.setContentsMargins(16, 12, 16, 8)
        page.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(10)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        title = QLabel("Multiseat")
        title.setObjectName("Title")
        titles.addWidget(title)
        self.subtitle = QLabel()
        self.subtitle.setObjectName("Subtitle")
        self.subtitle.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        titles.addWidget(self.subtitle)
        head.addLayout(titles, 1)

        self.mode_select = QComboBox()
        for value in MODES:
            self.mode_select.addItem(MODE_LABELS[value], value)
        self.mode_select.setToolTip(
            "Default for seats using 'Same as default'. Automatic picks one GPU per "
            "seat when possible and falls back to DRM leases when a single GPU is shared."
        )
        self.mode_select.currentIndexChanged.connect(self._on_mode_changed)
        mode_label = QLabel("Default mode")
        mode_label.setObjectName("Muted")
        head.addWidget(mode_label, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.mode_select, 0, Qt.AlignmentFlag.AlignVCenter)

        self.mode_chip = QLabel()
        self.mode_chip.setObjectName("Chip")
        head.addWidget(self.mode_chip, 0, Qt.AlignmentFlag.AlignTop)
        page.addLayout(head)

        self.banner = Banner()
        self.banner.detailsRequested.connect(self._show_issues)
        page.addWidget(self.banner)

        self.seats_scroll = QScrollArea()
        self.seats_scroll.setWidgetResizable(True)
        self.seats_scroll.setMinimumHeight(240)
        self._seats_host = QWidget()
        self._seats_grid = QGridLayout(self._seats_host)
        self._seats_grid.setContentsMargins(2, 2, 2, 2)
        self._seats_grid.setSpacing(12)
        self.seats_scroll.setWidget(self._seats_host)
        page.addWidget(self.seats_scroll, 3)

        devices = QFrame()
        devices.setObjectName("Card")
        devices_page = QVBoxLayout(devices)
        devices_page.setContentsMargins(12, 10, 12, 10)
        devices_page.setSpacing(8)

        device_head = QHBoxLayout()
        device_head.setSpacing(8)
        device_title = QLabel("Devices")
        device_title.setStyleSheet("font-weight: 600;")
        device_head.addWidget(device_title)
        self.device_count = QLabel()
        self.device_count.setObjectName("Muted")
        device_head.addWidget(self.device_count)
        device_head.addStretch(1)
        self.device_filter = QLineEdit()
        self.device_filter.setPlaceholderText("Filter devices…")
        self.device_filter.setClearButtonEnabled(True)
        self.device_filter.setMaximumWidth(280)
        self.device_filter.textChanged.connect(self._populate_table)
        device_head.addWidget(self.device_filter)
        self.show_disconnected = QCheckBox("Show disconnected")
        self.show_disconnected.setChecked(True)
        self.show_disconnected.toggled.connect(self._populate_table)
        device_head.addWidget(self.show_disconnected)
        devices_page.addLayout(device_head)

        self.table = DeviceTable()
        self.table.assigned.connect(self._assign_device)
        self.table.setMinimumHeight(180)
        devices_page.addWidget(self.table, 1)
        page.addWidget(devices, 4)

        self.status = self.statusBar()
        self.watcher_label = QLabel()
        self.watcher_label.setObjectName("Muted")
        self.status.addPermanentWidget(self.watcher_label)
        self.status.showMessage("Ready")

    def _build_actions(self) -> None:
        menu = self.menuBar()

        file_menu = menu.addMenu("&File")
        self._add_action(file_menu, "&Open layout…", "Ctrl+O", self._open_layout)
        self._add_action(file_menu, "&Save layout", "Ctrl+S", self._save_layout)
        self._add_action(file_menu, "Save layout &as…", "Ctrl+Shift+S", self._save_layout_as)
        file_menu.addSeparator()
        self._add_action(file_menu, "Save for &boot (root)", None, self._save_system_layout)
        self._add_action(file_menu, "&Install boot service (root)", None, lambda: self._units("install-units"))
        self._add_action(file_menu, "&Remove boot service (root)", None, lambda: self._units("uninstall-units"))
        file_menu.addSeparator()
        self._add_action(file_menu, "&Quit", "Ctrl+Q", self.close)

        seat_menu = menu.addMenu("&Seats")
        self._add_action(seat_menu, "&Add seat", "Ctrl+N", self._add_seat)
        self._add_action(seat_menu, "&Rescan hardware", "F5", self._rescan)

        self._add_action(seat_menu, "&Keep this setup", None,
                         lambda: self._run_agent("confirm", {}, title="Keep setup"))

        help_menu = menu.addMenu("&Help")
        self._add_action(help_menu, "&Diagnostics…", "Ctrl+D", self._show_doctor)
        self._add_action(help_menu, "&About", None, self._about)

        toolbar = QToolBar("Main")
        toolbar.setMovable(False)
        toolbar.setIconSize(QSize(18, 18))
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.addToolBar(toolbar)

        self.action_add = QAction("＋ Add seat", self)
        self.action_add.triggered.connect(self._add_seat)
        toolbar.addAction(self.action_add)

        self.action_rescan = QAction("Rescan", self)
        self.action_rescan.triggered.connect(self._rescan)
        toolbar.addAction(self.action_rescan)

        toolbar.addSeparator()

        self.action_preview = QAction("Preview", self)
        self.action_preview.setToolTip("Show the exact privileged commands that would run")
        self.action_preview.triggered.connect(self._preview)
        toolbar.addAction(self.action_preview)

        self.action_apply = QAction("Apply", self)
        self.action_apply.setToolTip("Apply the layout now (asks for your password)")
        self.action_apply.triggered.connect(lambda: self._apply())
        toolbar.addAction(self.action_apply)

        self.action_teardown = QAction("Stop all seats", self)
        self.action_teardown.triggered.connect(self._teardown)
        toolbar.addAction(self.action_teardown)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(spacer)

        self.auto_apply = QCheckBox("Auto-apply on hot-plug")
        self.auto_apply.setToolTip(
            "When a device is plugged in, re-assign devices live and restart only "
            "the seats that actually changed."
        )
        self.auto_apply.setChecked(self.layout.auto_apply)
        self.auto_apply.toggled.connect(self._on_auto_apply_toggled)
        toolbar.addWidget(self.auto_apply)

        QShortcut(QKeySequence("Ctrl+Return"), self, activated=self._apply)
        QShortcut(QKeySequence("Ctrl+Enter"), self, activated=self._apply)

    def _add_action(self, menu, text: str, shortcut: str | None, slot) -> QAction:
        action = QAction(text, self)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        action.triggered.connect(slot)
        menu.addAction(action)
        return action

    # ------------------------------------------------------------------- helpers
    def _current_user(self) -> str:
        return self.host.user or getpass.getuser()

    def _valid_seat_name(self, name: str) -> str:
        cleaned = re.sub(r"\s+", " ", name).strip()
        return cleaned or "New seat"

    def _busy_begin(self, message: str) -> None:
        self._busy += 1
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self.status.showMessage(message)
        self._sync_buttons()

    def _busy_end(self) -> None:
        self._busy = max(0, self._busy - 1)
        if self._busy == 0:
            QApplication.restoreOverrideCursor()
            self.status.showMessage("Ready", 4000)
            self._sync_buttons()
            if self._pending_rescan:
                self._pending_rescan = False
                QTimer.singleShot(100, self._rescan)

    def _sync_buttons(self) -> None:
        busy = self._busy > 0
        self.action_apply.setEnabled(not busy and self.plan.ok)
        self.action_preview.setEnabled(not busy)
        self.action_rescan.setEnabled(not busy)
        self.action_teardown.setEnabled(not busy)

    def _submit(self, function: Callable[[], Any], on_result: Callable[[Any], None],
                on_error: Callable[[str], None] | None = None) -> None:
        worker = _Worker(function)
        self._workers.add(worker)
        worker.signals.result.connect(on_result)
        worker.signals.error.connect(on_error or self._task_error)
        worker.signals.finished.connect(lambda: self._workers.discard(worker))
        self._pool.start(worker)

    def _task_error(self, message: str) -> None:
        self.status.showMessage(f"Error: {message}", 8000)
        self._busy_end()

    # -------------------------------------------------------------- data loading
    def _load_devices(self) -> None:
        """Initial synchronous scan; later scans happen in the background."""
        try:
            discovered = self._discover()
        except Exception as error:  # noqa: BLE001 - keep the editor usable
            self._error_text = f"Device scan failed: {error}"
            return
        self.layout.replace_devices(merge_devices(self.layout.devices, discovered))

    def _rescan(self) -> None:
        if self._busy:
            return
        self._busy_begin("Scanning hardware…")

        def work() -> tuple[Host, list[Device]]:
            return detect(), self._discover()

        def done(result: tuple[Host, list[Device]]) -> None:
            host, discovered = result
            self.host = host
            self.layout.replace_devices(merge_devices(self.layout.devices, discovered))
            self._error_text = ""
            self._refresh()
            self._busy_end()
            self.status.showMessage(
                f"Found {len(discovered)} connected device(s) on {len(host.cards)} GPU(s).", 6000
            )

        self._submit(work, done)

    def _start_watcher(self) -> None:
        self._watcher = HotplugWatcher(self._on_hotplug)
        self._watcher.start()
        self.watcher_label.setText("Hardware watcher: on")

    def _on_hotplug(self, event: HotplugEvent) -> None:
        if self._closing:
            return
        if self._busy:
            self._pending_rescan = True
            return
        self.status.showMessage(f"Hardware change: {event.summary()} — rescanning…", 5000)
        self._busy_begin("Hardware changed…")

        def work() -> list[Device]:
            return self._discover()

        def done(discovered: list[Device]) -> None:
            self.layout.replace_devices(merge_devices(self.layout.devices, discovered))
            self._refresh()
            self._busy_end()
            if self.layout.auto_apply and self.plan.ok:
                self._auto_apply_timer.start()

        self._submit(work, done)

    def _auto_apply(self) -> None:
        if self._busy or not self.layout.auto_apply or not self.plan.ok:
            return
        warning = safety.restart_warning(filter_plan(self.plan, AppliedState.load().to_dict()))
        if warning and not self._confirm("Displays will restart", warning):
            return
        self.status.showMessage("Auto-applying the updated layout…", 4000)
        self._apply(silent=True)

    # ------------------------------------------------------------------- editing
    def _touch(self) -> None:
        gpu.configure(self.layout, self.host.cards)
        self._autosave.start()
        self._refresh()
        if self.layout.auto_apply and self.plan.ok:
            self._auto_apply_timer.start()

    def _add_seat(self) -> None:
        seat_id = self.layout.next_seat_id()
        index = len(self.layout.seats)
        seat = Seat(
            id=seat_id,
            name=self._valid_seat_name(f"Seat {index}"),
            account_mode="temporary_guest",
            account_name="",
            compositor="auto",
            shell="desktop",
            managed=True,
            enabled=True,
            audio=True,
        )
        self.layout.seats.append(seat)
        self._rebuild_cards()
        self._touch()
        self.status.showMessage(f"Added {seat_id}. Drag devices onto its card to set it up.", 6000)

    def _duplicate_seat(self, seat_id: str) -> None:
        source = self.layout.seat(seat_id)
        if source is None:
            return
        new_id = self.layout.next_seat_id()
        clone = Seat(
            id=new_id,
            name=f"{source.name} copy",
            account_mode="temporary_guest",
            account_name="",
            compositor=source.compositor,
            shell=source.shell,
            managed=source.managed,
            enabled=True,
            audio=source.audio,
            apps=list(source.apps),
        )
        self.layout.seats.append(clone)
        self._rebuild_cards()
        self._touch()
        self.status.showMessage(f"Duplicated {seat_id} as {new_id}.", 5000)

    def _remove_seat(self, seat_id: str) -> None:
        if seat_id == "seat0":
            return
        seat = self.layout.seat(seat_id)
        if seat is None:
            return
        if self._confirm(
            f"Remove {seat.name}?",
            f"Its devices will move back to seat0. The seat's session will be stopped the "
            f"next time you apply.",
        ):
            for device in self.layout.devices:
                if device.seat_id == seat_id:
                    device.seat_id = "seat0"
            self.layout.seats = [item for item in self.layout.seats if item.id != seat_id]
            self._rebuild_cards()
            self._touch()

    def _assign_device(self, device_id: str, seat_id: str) -> None:
        for device in self.layout.devices:
            if device.id == device_id:
                if device.seat_id == seat_id:
                    return
                device.seat_id = seat_id
                seat = self.layout.seat(seat_id)
                name = seat.name if seat else seat_id
                self.status.showMessage(f"Moved “{device.name}” to {name}.", 5000)
                break
        self._touch()

    def _edit_apps(self, seat_id: str) -> None:
        seat = self.layout.seat(seat_id)
        if seat is None:
            return
        dialog = AppsDialog(seat, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            seat.apps = dialog.commands()
            self._touch()

    def _on_auto_apply_toggled(self, value: bool) -> None:
        self.layout.auto_apply = bool(value)
        self._touch()

    def _on_mode_changed(self) -> None:
        mode = self.mode_select.currentData()
        if mode and mode != self.layout.mode:
            self.layout.mode = str(mode)
            self._touch()

    # ------------------------------------------------------------------- refresh
    def _refresh(self) -> None:
        self.plan = build_plan(self.layout, self.host)
        self._refresh_header()
        self._refresh_cards()
        self._sync_table()
        self._refresh_banner()
        self._sync_buttons()
        if self.applied.units and not self._unit_timer.isActive():
            self._unit_timer.start()

    def _refresh_header(self) -> None:
        cards = ", ".join(
            f"{card.node} ({card.driver or 'GPU'})" for card in self.host.cards
        ) or "no GPUs found"
        self.subtitle.setText(
            f"{self.layout_path}  ·  {cards}  ·  {self.host.audio_server} audio"
        )
        self.mode_select.blockSignals(True)
        index = self.mode_select.findData(self.layout.mode)
        self.mode_select.setCurrentIndex(max(0, index))
        self.mode_select.blockSignals(False)
        mode = self.plan.mode.replace("_", " ")
        seats = len(self.layout.enabled_seats())
        self.mode_chip.setText(f"{mode} · {seats} seat{'s' if seats != 1 else ''}")

    def _refresh_banner(self) -> None:
        issues = list(self.plan.issues)
        if self._error_text:
            issues.insert(0, Issue("warning", self._error_text))
        clean = [
            issue for issue in self.host.checks(len(self.layout.enabled_seats()))
            if issue.level == "error"
        ]
        known = {issue.message for issue in issues}
        for issue in clean:
            if issue.message not in known:
                issues.append(issue)
        managed = [seat for seat in self.layout.seats if seat.managed and seat.enabled]
        idles = (
            "Ready to apply — press Apply or Ctrl+Enter."
            if managed
            else "Ready — add a seat, then drag a monitor and input device onto it."
        )
        self.banner.set_issues(issues, idles=idles)

    def _refresh_cards(self) -> None:
        for seat_id, card in self._cards.items():
            seat = self.layout.seat(seat_id)
            if seat is None or card.seat is not seat:
                continue
            plan_seat = self.plan.seats.get(seat_id)
            devices = self.layout.devices_for(seat_id)
            state_entry = self.applied.seats.get(seat_id)
            unit = (state_entry or {}).get("unit", "")
            card.refresh(plan_seat, devices, state_entry, self.unit_states.get(unit, ""))

    def _rebuild_cards(self) -> None:
        for card in self._card_order:
            self._seats_grid.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
        self._cards.clear()
        self._card_order.clear()
        for seat in self.layout.seats:
            card = SeatCard(seat, self._seats_host)
            card.changed.connect(self._touch)
            card.removed.connect(self._remove_seat)
            card.duplicated.connect(self._duplicate_seat)
            card.appsRequested.connect(self._edit_apps)
            card.deviceDropped.connect(self._assign_device)
            self._cards[seat.id] = card
            self._card_order.append(card)
        self.table.set_seats(self.layout.seats)
        self._arrange_cards()

    def _arrange_cards(self) -> None:
        while self._seats_grid.count():
            self._seats_grid.takeAt(0)
        width = max(self.seats_scroll.viewport().width(), 1)
        columns = max(1, width // 430)
        for index, card in enumerate(self._card_order):
            self._seats_grid.addWidget(card, index // columns, index % columns)
        for column in range(columns):
            self._seats_grid.setColumnStretch(column, 1)
        for column in range(columns, columns + 3):
            self._seats_grid.setColumnStretch(column, 0)

    def _table_signature_value(self) -> tuple[Any, ...]:
        return (
            tuple((device.id, device.connected, device.seat_id) for device in self.layout.devices),
            tuple((seat.id, seat.name, seat.enabled) for seat in self.layout.seats),
            self.device_filter.text(),
            self.show_disconnected.isChecked(),
        )

    def _sync_table(self) -> None:
        signature = self._table_signature_value()
        if signature != self._table_signature:
            self._populate_table()
            return
        # Same rows: update the seat combo boxes in place so an ongoing edit is
        # not interrupted while the plan refreshes.
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 2)
            if item is None:
                continue
            device_id = item.data(Qt.ItemDataRole.UserRole)
            device = next((d for d in self.layout.devices if d.id == device_id), None)
            combo = self.table.cellWidget(row, 3)
            if device is None or combo is None:
                continue
            index = combo.findData(device.seat_id)
            if index >= 0 and combo.currentIndex() != index:
                combo.blockSignals(True)
                combo.setCurrentIndex(index)
                combo.blockSignals(False)

    def _populate_table(self) -> None:
        self.table.set_seats(self.layout.seats)
        self.table.populate(
            self.layout.devices,
            filter_text=self.device_filter.text(),
            show_disconnected=self.show_disconnected.isChecked(),
        )
        self._table_signature = self._table_signature_value()
        connected = sum(1 for device in self.layout.devices if device.connected)
        total = len(self.layout.devices)
        self.device_count.setText(f"{connected} connected · {total} known")

    # -------------------------------------------------------------------- persist
    def _save_layout(self) -> None:
        try:
            self.layout.save(self.layout_path)
        except OSError as error:
            self.status.showMessage(f"Could not save {self.layout_path}: {error}", 8000)

    def _open_layout(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Open layout", str(self.layout_path.parent), "Layout (*.json);;All files (*)"
        )
        if not path:
            return
        try:
            layout = Layout.load(path)
        except LayoutError as error:
            QMessageBox.warning(self, "Could not open layout", str(error))
            return
        self.layout = layout
        self.layout_path = Path(path)
        self.auto_apply.setChecked(layout.auto_apply)
        self._load_devices()
        self._rebuild_cards()
        self._refresh()
        self.status.showMessage(f"Loaded {path}", 6000)

    def _save_layout_as(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Save layout as", str(self.layout_path), "Layout (*.json);;All files (*)"
        )
        if not path:
            return
        self.layout_path = Path(path)
        self._save_layout()
        self._refresh_header()
        self.status.showMessage(f"Saved {path}", 6000)

    def _save_system_layout(self) -> None:
        self._save_layout()
        self._run_agent("save-layout", {"layout": self.layout.to_dict()},
                        title="Save layout for boot", silent=False)

    def _units(self, verb: str) -> None:
        if verb == "uninstall-units" and not self._confirm(
            "Remove the boot service?",
            "Seats will no longer start automatically at boot. Running seats are left alone.",
        ):
            return
        self._run_agent(verb, {}, title=verb.replace("-", " ").title())

    # -------------------------------------------------------------------- actions
    def _filtered_plan(self) -> Plan:
        return filter_plan(self.plan, self.applied.to_dict())

    def _show_issues(self) -> None:
        issues = list(self.plan.issues)
        issues.extend(issue for issue in self.host.checks(len(self.layout.enabled_seats()))
                      if issue.level == "error")
        IssuesDialog(issues, self).exec()

    def _show_doctor(self) -> None:
        self.host = detect()
        checks = self.host.checks(len(self.layout.enabled_seats()))
        DoctorDialog(self.host, checks, self).exec()

    def _preview(self) -> None:
        if not self._save_quietly():
            return
        plan = self._filtered_plan()
        commands = render_commands(plan, self.host)
        PreviewDialog(plan, self.host, commands, read_only=True, parent=self).exec()

    def _apply(self, *, silent: bool = False) -> None:
        if self._busy:
            return
        if not self._save_quietly():
            return
        plan = self._filtered_plan()
        if plan.errors:
            IssuesDialog(plan.issues, self).exec()
            return
        if not silent:
            commands = render_commands(plan, self.host)
            dialog = PreviewDialog(plan, self.host, commands, parent=self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
        payload = {"layout": self.layout.to_dict()}

        takeover = self.layout.seat("seat0").managed and not Path("/run/multiseat/takeover").exists()
        if takeover and not self._confirm(
            "Replace the current desktop?",
            "This closes your session (save your work). It reverts after 2 minutes unless you "
            "choose Seats > Keep this setup from a new seat. Needs the multiseat daemon.",
        ):
            return

        def work() -> AgentResult:
            return self._agent("takeover" if takeover else "apply", payload)

        self._run_worker_apply(work, "Applying the layout…", silent=silent)

    def _teardown(self) -> None:
        if self._busy:
            return
        if not self._confirm(
            "Stop every multiseat seat?",
            "This stops the seat sessions multiseat started. Your main desktop is not touched.",
        ):
            return
        payload = {"layout": self.layout.to_dict()}

        def work() -> AgentResult:
            return self._agent("teardown", payload)

        self._run_worker_apply(work, "Stopping seat sessions…", refresh_units=False)

    def _run_agent(self, verb: str, payload: dict[str, Any], *, title: str,
                   silent: bool = False) -> None:
        if self._busy:
            return

        def work() -> AgentResult:
            return self._agent(verb, payload)

        def done(result: AgentResult) -> None:
            self._busy_end()
            self._report(result, title, silent=silent)

        self._busy_begin(title + "…")
        self._submit(work, done, lambda message: self._agent_error(message, verb))

    def _run_worker_apply(self, work: Callable[[], AgentResult], message: str,
                          *, refresh_units: bool = True, silent: bool = False) -> None:
        self._busy_begin(message)

        def done(result: AgentResult) -> None:
            self._busy_end()
            if result.state:
                self.applied = AppliedState.from_dict(result.state)
            elif result.ok:
                self.applied = AppliedState.load_cached()
            self._report(result, "Apply" if refresh_units else "Stop seats", silent=silent)
            if result.ok and refresh_units:
                self._poll_units()

        self._submit(work, done, self._escalation_error)

    def _report(self, result: AgentResult, title: str, *, silent: bool = False) -> None:
        if result.ok:
            if not silent:
                LogDialog(f"{title} — done", result.log, ok=True, parent=self).exec()
            else:
                self.status.showMessage(f"{title}: done.", 5000)
            return
        lines = list(result.log)
        if result.stderr:
            lines.append(result.stderr)
        lines.extend(f"error: {line}" for line in result.errors)
        LogDialog(f"{title} — failed", lines, ok=False, parent=self).exec()

    def _escalation_error(self, message: str) -> None:
        self._busy_end()
        QMessageBox.warning(
            self,
            "Could not start the privileged helper",
            f"{message}\n\nYou can also run the helper yourself:\n\n"
            f"    {manual_command('apply')} < layout.json",
        )

    def _agent_error(self, message: str, verb: str) -> None:
        self._busy_end()
        QMessageBox.warning(
            self,
            "Privileged helper failed",
            f"{message}\n\nManual fallback:\n\n    {manual_command(verb)} < layout.json",
        )

    def _save_quietly(self) -> bool:
        try:
            self.layout.save(self.layout_path)
            return True
        except OSError as error:
            QMessageBox.warning(
                self, "Could not save the layout",
                f"{self.layout_path} could not be written:\n{error}",
            )
            return False

    def _confirm(self, title: str, text: str) -> bool:
        response = QMessageBox.question(
            self, title, text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return response == QMessageBox.StandardButton.Yes

    # ------------------------------------------------------------------ unit poll
    def _poll_units(self) -> None:
        if self._closing or self._busy:
            return
        units = sorted(set(self.applied.units))
        if not units:
            self._unit_timer.stop()
            return

        def work() -> dict[str, str]:
            return _unit_states(units)

        self._submit(work, self._units_updated, lambda message: None)

    def _units_updated(self, states: dict[str, str]) -> None:
        self.unit_states = states
        self._refresh_cards()

    # --------------------------------------------------------------------- misc
    def _about(self) -> None:
        from .. import __version__

        QMessageBox.about(
            self,
            "About Multiseat",
            f"<b>Multiseat {__version__}</b><br>"
            "Run several independent Wayland desktops on one Linux machine.<br><br>"
            "One GPU per seat works with stock weston; DRM lease mode shares a single GPU.<br>"
            "All system changes go through a small privileged helper.",
        )

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._arrange_cards()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._closing = True
        if self._watcher is not None:
            self._watcher.stop()
        self._unit_timer.stop()
        self._save_layout()
        super().closeEvent(event)


# ------------------------------------------------------------------------- helpers
def _unit_states(units: Iterable[str]) -> dict[str, str]:
    states: dict[str, str] = {}
    for unit in units:
        try:
            completed = subprocess.run(
                ["systemctl", "is-active", unit],
                capture_output=True, text=True, timeout=4, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            states[unit] = "unknown"
            continue
        states[unit] = (completed.stdout or completed.stderr or "unknown").strip().splitlines()[0]
    return states


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="multiseat-gui", description="Multiseat layout editor.")
    parser.add_argument("--layout", help="layout file to open")
    parser.add_argument("--no-hotplug", action="store_true", help="do not watch for hardware changes")
    parser.add_argument("--confirm-only", action="store_true")
    args, qt_args = parser.parse_known_args(argv)

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName("multiseat")
    app.setApplicationDisplayName("Multiseat")
    app.setOrganizationName("multiseat")
    app.setDesktopFileName("multiseat")
    theme.apply(app)
    if hasattr(app, "paletteChanged"):
        app.paletteChanged.connect(lambda _palette: theme.apply(app))

    if args.confirm_only:
        if safety.pending():
            safety.KeepDialog().exec()
        return 0

    window = MainWindow(layout_path=args.layout, hotplug=not args.no_hotplug)
    safety.attach(window)
    gpus.attach(window)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
