"""Reusable widgets for the layout editor."""

from __future__ import annotations

from PyQt6.QtCore import QMimeData, QPoint, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QDrag
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..model import (
    ACCOUNT_MODE_LABELS,
    ACCOUNT_MODES,
    COMPOSITORS,
    DISPLAY_MODE_LABELS,
    DISPLAY_MODES,
    Device,
    Issue,
    Seat,
)
from . import theme

MIME_DEVICE = "application/x-multiseat-device"

COMPOSITOR_LABELS = {
    "auto": "Automatic",
    "weston": "weston",
    "labwc": "labwc",
    "sway": "sway",
    "cage": "cage",
}
SHELL_LABELS = {"desktop": "Desktop", "kiosk": "Kiosk (single app)"}


def _colors() -> dict[str, str]:
    return theme.colors(QApplication.instance())


def chip(text: str, parent: QWidget | None = None) -> QLabel:
    label = QLabel(text, parent)
    label.setObjectName("Chip")
    return label


def short_path(path: str, limit: int = 52) -> str:
    if len(path) <= limit:
        return path
    head = 16
    tail = limit - head - 1
    return f"{path[:head]}…{path[-tail:]}"


class Banner(QFrame):
    """Validation summary with a details action."""

    detailsRequested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Banner")
        self.setVisible(False)
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 6, 10, 6)
        row.setSpacing(8)
        self.icon = QLabel("●")
        row.addWidget(self.icon)
        self.text = QLabel()
        self.text.setWordWrap(True)
        row.addWidget(self.text, 1)
        self.button = QPushButton("Details…")
        self.button.clicked.connect(self.detailsRequested)
        row.addWidget(self.button)

    def set_issues(self, issues: list[Issue], *, idles: str = "") -> None:
        c = _colors()
        errors = [issue for issue in issues if issue.level == "error"]
        warnings = [issue for issue in issues if issue.level == "warning"]
        if errors:
            level, color, text = "error", c["error"], f"{len(errors)} problem(s) block applying"
            if warnings:
                text += f", {len(warnings)} warning(s)"
        elif warnings:
            level, color, text = "warning", c["warn"], f"{len(warnings)} warning(s)"
        elif issues:
            level, color, text = "ok", c["ok"], f"Ready — {len(issues)} note(s)"
        elif idles:
            level, color, text = "ok", c["ok"], idles
        else:
            level, color, text = "ok", c["ok"], "Ready"
        self.icon.setStyleSheet(f"color: {color};")
        self.text.setText(text)
        self.button.setVisible(bool(issues))
        self.setProperty("level", level)
        theme.repolish(self)
        self.setVisible(True)


class SeatCard(QFrame):
    """One seat: account policy, compositor and the devices assigned to it."""

    changed = pyqtSignal()
    removed = pyqtSignal(str)
    duplicated = pyqtSignal(str)
    appsRequested = pyqtSignal(str)
    deviceDropped = pyqtSignal(str, str)  # seat id, device id

    def __init__(
        self,
        seat: Seat,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.seat = seat
        self._loading = True
        self.setObjectName("Card")
        self.setAcceptDrops(True)
        self.setMinimumWidth(360)
        self.setSizePolicy(self.sizePolicy().horizontalPolicy(), self.sizePolicy().verticalPolicy())

        page = QVBoxLayout(self)
        page.setContentsMargins(14, 12, 14, 12)
        page.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.dot = QLabel("●")
        top.addWidget(self.dot)
        self.name = QLineEdit(seat.name)
        self.name.setStyleSheet("QLineEdit { background: transparent; border: none; font-weight: 600; font-size: 14px; }")
        self.name.editingFinished.connect(self._on_name)
        top.addWidget(self.name, 1)
        top.addWidget(chip(seat.id))
        self.enabled = QCheckBox("Enabled")
        self.enabled.toggled.connect(self._on_enabled)
        top.addWidget(self.enabled)
        page.addLayout(top)

        self.status = QLabel()
        self.status.setObjectName("Muted")
        page.addWidget(self.status)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.addWidget(QLabel("Account"), 0, 0)
        self.account = QComboBox()
        for mode in ACCOUNT_MODES:
            self.account.addItem(ACCOUNT_MODE_LABELS[mode], mode)
        self.account.currentIndexChanged.connect(self._on_account_mode)
        grid.addWidget(self.account, 0, 1, 1, 2)

        grid.addWidget(QLabel("User"), 1, 0)
        self.user = QLineEdit()
        self.user.editingFinished.connect(self._on_user)
        grid.addWidget(self.user, 1, 1, 1, 2)

        grid.addWidget(QLabel("Compositor"), 2, 0)
        self.compositor = QComboBox()
        for name in COMPOSITORS:
            self.compositor.addItem(COMPOSITOR_LABELS.get(name, name), name)
        self.compositor.currentIndexChanged.connect(self._on_compositor)
        grid.addWidget(self.compositor, 2, 1)

        self.shell = QComboBox()
        for name, label in SHELL_LABELS.items():
            self.shell.addItem(label, name)
        self.shell.currentIndexChanged.connect(self._on_shell)
        grid.addWidget(self.shell, 2, 2)

        display_label = QLabel("Display")
        display_label.setToolTip(
            "Per-seat override. Use DRM lease to put several seats on one GPU "
            "(needs drm-lease-manager and a lease-capable compositor)."
        )
        grid.addWidget(display_label, 3, 0)
        self.display_mode = QComboBox()
        self.display_mode.setObjectName("displayMode")
        for value in DISPLAY_MODES:
            self.display_mode.addItem(DISPLAY_MODE_LABELS[value], value)
        self.display_mode.setToolTip(display_label.toolTip())
        self.display_mode.currentIndexChanged.connect(self._on_display_mode)
        grid.addWidget(self.display_mode, 3, 1, 1, 2)
        page.addLayout(grid)

        toggles = QHBoxLayout()
        toggles.setSpacing(12)
        self.managed = QCheckBox("Start this session")
        self.managed.setToolTip(
            "multiseat starts and restarts a compositor for this seat.\n"
            "Turn off when the seat is already driven by a running desktop session."
        )
        self.managed.toggled.connect(self._on_managed)
        toggles.addWidget(self.managed)
        self.audio = QCheckBox("Attach audio")
        self.audio.setToolTip("Move this seat's speakers/microphone to the seat so its user gets access.")
        self.audio.toggled.connect(self._on_audio)
        toggles.addWidget(self.audio)
        toggles.addStretch(1)
        page.addLayout(toggles)

        self.monitors = QLabel()
        self.monitors.setObjectName("Muted")
        self.monitors.setWordWrap(True)
        page.addWidget(self.monitors)

        footer = QHBoxLayout()
        footer.setSpacing(6)
        apps = QToolButton()
        apps.setText("Extra apps…")
        apps.setToolTip("Commands to run inside this seat after its compositor starts")
        apps.clicked.connect(lambda: self.appsRequested.emit(self.seat.id))
        footer.addWidget(apps)
        footer.addStretch(1)
        duplicate = QToolButton()
        duplicate.setText("Duplicate")
        duplicate.clicked.connect(lambda: self.duplicated.emit(self.seat.id))
        footer.addWidget(duplicate)
        remove = QPushButton("Remove")
        remove.setObjectName("Danger")
        remove.setEnabled(not seat.is_main())
        remove.clicked.connect(lambda: self.removed.emit(self.seat.id))
        footer.addWidget(remove)
        page.addLayout(footer)

        self._reload()
        self._loading = False

    # ------------------------------------------------------------------ state
    def _reload(self) -> None:
        seat = self.seat
        self._loading = True
        self.name.setText(seat.name)
        self.enabled.setChecked(seat.enabled)
        self.account.setCurrentIndex(max(0, self.account.findData(seat.account_mode)))
        self.user.setText(seat.account_name)
        self.user.setEnabled(seat.account_mode != "temporary_guest")
        self.user.setPlaceholderText(
            "Generated for each session"
            if seat.account_mode == "temporary_guest"
            else "Linux username"
        )
        self.compositor.setCurrentIndex(max(0, self.compositor.findData(seat.compositor)))
        self.display_mode.setCurrentIndex(max(0, self.display_mode.findData(seat.display_mode)))
        self.shell.setCurrentIndex(max(0, self.shell.findData(seat.shell)))
        self.shell.setEnabled(seat.compositor in ("auto", "weston"))
        self.managed.setChecked(seat.managed)
        self.audio.setChecked(seat.audio)
        self.setProperty("disabledSeat", not seat.enabled)
        theme.repolish(self)
        self._loading = False

    def refresh(self, plan_seat, devices: list[Device], state_entry: dict | None, active: str) -> None:
        """Update labels/status without rebuilding (keeps focus while editing)."""
        c = _colors()
        if not self.seat.enabled:
            color, status = c["muted"], "disabled"
        elif not self.seat.managed:
            color, status = c["info"], "existing desktop session"
        elif active == "active":
            color, status = c["ok"], "running"
        elif active in ("activating", "reloading"):
            color, status = c["warn"], "starting…"
        elif active == "failed":
            color, status = c["error"], "failed"
        elif state_entry:
            color, status = c["warn"], "stopped"
        else:
            color, status = c["muted"], "not applied yet"
        self.dot.setStyleSheet(f"color: {color};")
        self.status.setText(status)

        monitors = [device for device in devices if device.category == "monitor"]
        inputs = [device for device in devices if device.category == "input"]
        audio = [device for device in devices if device.category == "audio"]
        extra = ""
        if plan_seat is not None and plan_seat.compositor not in ("", "none", "existing session"):
            target = plan_seat.card or plan_seat.lease or ""
            extra = f" · {plan_seat.compositor} on {target}" if target else f" · {plan_seat.compositor}"
        self.status.setToolTip(
            f"{len(monitors)} monitor(s), {len(inputs)} input device(s), {len(audio)} audio device(s)"
        )
        summary = (
            f"{len(monitors)} monitor{'s' if len(monitors) != 1 else ''} · "
            f"{len(inputs)} input{'s' if len(inputs) != 1 else ''} · "
            f"{len(audio)} audio{extra}"
        )
        self.monitors.setText("Displays: " + ", ".join(monitor.name for monitor in monitors)
                              if monitors else "No monitor assigned")
        self.monitors.setToolTip(", ".join(monitor.name for monitor in monitors))
        self.status.setText(f"{status} — {summary}" if status else summary)

    # ---------------------------------------------------------------- handlers
    def _on_name(self) -> None:
        if self._loading:
            return
        self.seat.name = self.name.text().strip() or self.seat.id
        self.changed.emit()

    def _on_account_mode(self) -> None:
        if self._loading:
            return
        mode = self.account.currentData()
        self.seat.account_mode = str(mode)
        if mode == "existing_account" and not self.seat.account_name:
            import getpass

            self.seat.account_name = getpass.getuser()
        elif mode == "persistent_guest" and not self.seat.account_name:
            self.seat.account_name = f"guest-{self.seat.id}"
        elif mode == "temporary_guest":
            self.seat.account_name = ""
        self._reload()
        self.changed.emit()

    def _on_user(self) -> None:
        if self._loading:
            return
        self.seat.account_name = self.user.text().strip()
        self.changed.emit()

    def _on_compositor(self) -> None:
        if self._loading:
            return
        self.seat.compositor = str(self.compositor.currentData())
        self._reload()
        self.changed.emit()

    def _on_shell(self) -> None:
        if self._loading:
            return
        self.seat.shell = str(self.shell.currentData())
        self.changed.emit()

    def _on_display_mode(self) -> None:
        if self._loading:
            return
        self.seat.display_mode = str(self.display_mode.currentData())
        self.changed.emit()

    def _on_managed(self, value: bool) -> None:
        if self._loading:
            return
        self.seat.managed = bool(value)
        self.changed.emit()

    def _on_enabled(self, value: bool) -> None:
        if self._loading:
            return
        self.seat.enabled = bool(value)
        self.setProperty("disabledSeat", not value)
        theme.repolish(self)
        self.changed.emit()

    def _on_audio(self, value: bool) -> None:
        if self._loading:
            return
        self.seat.audio = bool(value)
        self.changed.emit()

    # ------------------------------------------------------------- drag & drop
    def dragEnterEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.mimeData().hasFormat(MIME_DEVICE):
            event.acceptProposedAction()
            self.setProperty("dropActive", True)
            theme.repolish(self)

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self.setProperty("dropActive", False)
        theme.repolish(self)

    def dropEvent(self, event) -> None:  # noqa: N802
        self.setProperty("dropActive", False)
        theme.repolish(self)
        if event.mimeData().hasFormat(MIME_DEVICE):
            device_id = bytes(event.mimeData().data(MIME_DEVICE)).decode()
            event.acceptProposedAction()
            self.deviceDropped.emit(self.seat.id, device_id)


class DeviceTable(QTableWidget):
    """Device list with per-row seat assignment and drag-to-seat support."""

    assigned = pyqtSignal(str, str)  # device id, seat id

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(0, 5, parent)
        self.setHorizontalHeaderLabels(["", "Type", "Device", "Assigned seat", "Port / path"])
        self.verticalHeader().setVisible(False)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        self._press = QPoint()
        self._seats: list[Seat] = []
        header = self.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        self.setColumnWidth(0, 26)
        self.setColumnWidth(4, 330)

    def set_seats(self, seats: list[Seat]) -> None:
        self._seats = list(seats)

    def populate(self, devices: list[Device], filter_text: str = "", show_disconnected: bool = True) -> None:
        c = _colors()
        needle = filter_text.strip().casefold()
        self.setRowCount(0)
        for device in devices:
            if not show_disconnected and not device.connected:
                continue
            haystack = " ".join([device.name, device.kind, device.path, device.id]).casefold()
            if needle and needle not in haystack:
                continue
            row = self.rowCount()
            self.insertRow(row)
            self.setRowHeight(row, 34)

            status = QTableWidgetItem("●")
            status.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            status.setToolTip("Connected" if device.connected else "Disconnected — kept so it keeps its seat")
            status.setForeground(QColor(c["ok"] if device.connected else c["muted"]))
            self.setItem(row, 0, status)

            kind = QTableWidgetItem(device.kind)
            if not device.connected:
                kind.setForeground(QColor(c["muted"]))
            self.setItem(row, 1, kind)

            name = QTableWidgetItem(device.name)
            name.setData(Qt.ItemDataRole.UserRole, device.id)
            name.setToolTip(f"{device.name}\n{device.id}")
            if not device.connected:
                name.setForeground(QColor(c["muted"]))
            self.setItem(row, 2, name)

            combo = QComboBox()
            for seat in self._seats:
                label = seat.name if seat.enabled else f"{seat.name} (disabled)"
                combo.addItem(label, seat.id)
            index = combo.findData(device.seat_id)
            combo.setCurrentIndex(max(index, 0))
            combo.currentIndexChanged.connect(
                lambda _index, combo=combo, device_id=device.id: self.assigned.emit(
                    device_id, str(combo.currentData())
                )
            )
            self.setCellWidget(row, 3, combo)

            path = QTableWidgetItem(short_path(device.path))
            path.setToolTip(device.path)
            path.setForeground(QColor(c["muted"]))
            self.setItem(row, 4, path)

    # ------------------------------------------------------------- drag source
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._press = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            return super().mouseMoveEvent(event)
        distance = (event.position().toPoint() - self._press).manhattanLength()
        if distance < QApplication.startDragDistance():
            return super().mouseMoveEvent(event)
        item = self.itemAt(self._press)
        if item is None:
            return
        device_id = self.item(item.row(), 2).data(Qt.ItemDataRole.UserRole)
        if not device_id:
            return
        mime = QMimeData()
        mime.setData(MIME_DEVICE, str(device_id).encode())
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction)
