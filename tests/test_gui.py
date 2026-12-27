"""Tests that drive the real Qt widgets offscreen."""

from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.*=false")

try:
    from PyQt6.QtWidgets import QApplication, QComboBox, QTabWidget
except ImportError:  # pragma: no cover - the GUI is optional
    QApplication = None
    QComboBox = None
    QTabWidget = None

from multiseat.backend import render_commands
from multiseat.escalate import AgentResult
from multiseat.host import Card, Host
from multiseat.model import Device, Layout, Seat


def card(node: str, connector: str, boot_vga: bool = False) -> Card:
    return Card(
        node=node,
        devnode=f"/dev/dri/{node}",
        driver="test",
        sysfs=f"/sys/devices/{node}",
        drm_sysfs=f"/sys/class/drm/{node}",
        boot_vga=boot_vga,
        connectors=(f"{node}-{connector}",),
        connected=(f"{node}-{connector}",),
    )


def make_host() -> Host:
    return Host(
        distro_id="arch",
        pretty_name="Test Linux",
        package_manager="pacman",
        has_systemd=True,
        has_logind=True,
        audio_server="pipewire",
        tools={
            "weston": "/usr/bin/weston",
            "systemctl": "/usr/bin/systemctl",
            "loginctl": "/usr/bin/loginctl",
            "pkexec": "/usr/bin/pkexec",
        },
        lease_capable={"weston": False},
        cards=[card("card0", "DP-1", boot_vga=True), card("card1", "HDMI-A-1")],
        escalation="pkexec",
        user="tester",
    )


def make_layout() -> Layout:
    layout = Layout.new("tester")
    layout.seats.append(Seat(
        id="seat1", name="Living room", account_mode="temporary_guest",
        account_name="", compositor="weston", managed=True, enabled=True,
    ))
    layout.devices = [
        Device(
            id="monitor:Living", kind="Monitor", name="Living TV",
            path="/sys/class/drm/card1-HDMI-A-1", seat_id="seat1", connected=True,
            attrs={"card": "card1", "lease": "card1-HDMI-A-1",
                   "sysfs": "/sys/class/drm/card1-HDMI-A-1"},
        ),
        Device(
            id="input:living", kind="Keyboard + Mouse", name="Living keyboard",
            path="/sys/input/living", seat_id="seat1", connected=True,
            attrs={"sysfs": "/sys/input/living"},
        ),
        Device(
            id="audio:living", kind="Speaker", name="Living speaker",
            path="/sys/sound/card3", seat_id="seat1", connected=True,
            attrs={"sysfs": "/sys/sound/card3"},
        ),
    ]
    return layout


@unittest.skipIf(QApplication is None, "PyQt6 is not installed")
class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        from multiseat.gui import theme

        theme.apply(cls.app)

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self._old_cache = os.environ.get("XDG_CACHE_HOME")
        os.environ["XDG_CACHE_HOME"] = str(self.root / "cache")
        from multiseat.gui.app import MainWindow

        self.layout = make_layout()
        self.layout_path = self.root / "layout.json"

        def scan() -> list[Device]:
            # Pretend every assigned device is still plugged in.
            return [replace(device) for device in self.layout.devices]

        self.window = MainWindow(
            layout=self.layout,
            host=make_host(),
            layout_path=self.layout_path,
            discover=scan,
            hotplug=False,
        )

    def tearDown(self) -> None:
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        if self._old_cache is None:
            os.environ.pop("XDG_CACHE_HOME", None)
        else:
            os.environ["XDG_CACHE_HOME"] = self._old_cache
        self.temporary.cleanup()

    def test_window_reflects_the_layout(self) -> None:
        self.assertEqual(len(self.window._cards), 2)
        self.assertEqual(self.window.table.rowCount(), len(self.layout.devices))
        self.assertIn("card0", self.window.subtitle.text())
        self.assertTrue(self.window.plan.ok, [str(i) for i in self.window.plan.errors])

    def test_adding_a_seat_rebuilds_the_cards(self) -> None:
        self.window._add_seat()
        self.assertEqual(len(self.layout.seats), 3)
        self.assertEqual(len(self.window._cards), 3)
        self.assertEqual(len(self.window._card_order), 3)

    def test_assigning_a_device_moves_it(self) -> None:
        self.window._assign_device("audio:living", "seat0")
        audio = next(device for device in self.layout.devices if device.id == "audio:living")
        self.assertEqual(audio.seat_id, "seat0")
        # Audio is optional, so removing it does not invalidate the seat.
        self.assertTrue(self.window.plan.ok)

    def test_removing_a_seat_returns_its_devices(self) -> None:
        self.window._confirm = lambda *_args, **_kwargs: True
        self.window._remove_seat("seat1")
        self.assertEqual([seat.id for seat in self.layout.seats], ["seat0"])
        self.assertTrue(all(device.seat_id == "seat0" for device in self.layout.devices))

    def test_main_seat_cannot_be_removed(self) -> None:
        self.window._confirm = lambda *_args, **_kwargs: True
        self.window._remove_seat("seat0")
        self.assertEqual(len(self.layout.seats), 2)

    def test_preview_dialog_shows_changes_and_commands(self) -> None:
        from multiseat.gui.app import PreviewDialog

        plan = self.window._filtered_plan()
        dialog = PreviewDialog(
            plan, self.window.host, render_commands(plan, self.window.host),
            read_only=True, parent=self.window,
        )
        tabs = dialog.findChild(QTabWidget)
        self.assertIsNotNone(tabs)
        assert tabs is not None
        self.assertGreaterEqual(tabs.count(), 2)
        self.assertEqual(tabs.tabText(0).split(" (")[0], "Changes")
        self.assertEqual(tabs.tabText(1), "Commands")
        dialog.reject()

    def test_apply_goes_through_the_agent(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_agent(verb: str, payload: dict) -> AgentResult:
            calls.append((verb, payload))
            return AgentResult(
                ok=True, log=["done"],
                state={"version": 1, "mode": "per_card", "seats": {}, "units": []},
                used="pkexec",
            )

        self.window._agent = fake_agent
        self.window._submit = lambda function, on_result, on_error=None: on_result(function())
        self.window._apply(silent=True)
        self.assertEqual(calls and calls[0][0], "apply")
        self.assertEqual(self.window.applied.mode, "per_card")
        self.assertTrue(self.layout_path.exists())

    def test_validation_blocks_apply(self) -> None:
        self.layout.devices = []
        self.window._refresh()
        self.assertFalse(self.window.plan.ok)
        self.assertFalse(self.window.action_apply.isEnabled())

    def test_filter_hides_disconnected_devices(self) -> None:
        self.layout.devices[0].connected = False
        self.window._refresh()
        self.window.show_disconnected.setChecked(False)
        self.assertEqual(self.window.table.rowCount(), len(self.layout.devices) - 1)
        self.window.device_filter.setText("keyboard")
        self.assertEqual(self.window.table.rowCount(), 1)

    def test_mode_selector_updates_the_layout(self) -> None:
        index = self.window.mode_select.findData("lease")
        self.assertGreaterEqual(index, 0)
        self.window.mode_select.setCurrentIndex(index)
        self.assertEqual(self.layout.mode, "lease")
        self.assertEqual(self.window.plan.mode, "lease")
        self.assertIn("lease", self.window.mode_chip.text())

    def test_seat_can_override_the_default_display_mode(self) -> None:
        combo = self.window._cards["seat1"].findChild(QComboBox, "displayMode")
        self.assertIsNotNone(combo)
        assert combo is not None
        index = combo.findData("lease")
        self.assertGreaterEqual(index, 0)
        combo.setCurrentIndex(index)
        self.assertEqual(self.layout.seats[1].display_mode, "lease")
        self.assertEqual(self.window.plan.seats["seat1"].mode, "lease")


if __name__ == "__main__":
    unittest.main()
