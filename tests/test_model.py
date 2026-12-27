"""Tests for the layout model: validation, migration and persistence."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from multiseat.model import (
    Device,
    Layout,
    LayoutError,
    Seat,
    device_sort_key,
    load_or_new,
)


def seat(seat_id: str, **kwargs) -> Seat:
    defaults = dict(id=seat_id, name=seat_id.upper(), enabled=True, managed=True)
    defaults.update(kwargs)
    return Seat(**defaults)


def monitor(seat_id: str = "seat1", name: str = "Monitor", **attrs) -> Device:
    return Device(
        id=f"monitor:{name}",
        kind="Monitor",
        name=name,
        path=f"/sys/class/drm/card0-DP-1-{name}",
        seat_id=seat_id,
        connected=True,
        attrs={"card": "card0", "lease": "card0-DP-1", **attrs},
    )


def keyboard(seat_id: str = "seat1", name: str = "Keyboard") -> Device:
    return Device(
        id=f"input:{name}",
        kind="Keyboard + Mouse",
        name=name,
        path=f"/sys/input/{name}",
        seat_id=seat_id,
        connected=True,
    )


class NewLayoutTests(unittest.TestCase):
    def test_new_layout_has_unmanaged_main_seat(self) -> None:
        layout = Layout.new("alice")
        self.assertEqual(len(layout.seats), 1)
        main = layout.seats[0]
        self.assertEqual(main.id, "seat0")
        self.assertEqual(main.account_name, "alice")
        self.assertEqual(main.account_mode, "existing_account")
        self.assertFalse(main.managed)

    def test_next_seat_id_skips_used_ids(self) -> None:
        layout = Layout.new("alice")
        layout.seats.append(seat("seat1", account_mode="temporary_guest"))
        layout.seats.append(seat("seat3", account_mode="temporary_guest"))
        self.assertEqual(layout.next_seat_id(), "seat2")


class ValidationTests(unittest.TestCase):
    def base(self) -> Layout:
        layout = Layout.new("alice")
        layout.seats.append(seat(
            "seat1",
            name="Living room",
            account_mode="temporary_guest",
            account_name="",
            compositor="weston",
        ))
        layout.devices = [monitor(), keyboard()]
        return layout

    def test_ready_layout_has_no_errors(self) -> None:
        issues = self.base().validate()
        errors = [issue for issue in issues if issue.is_error]
        self.assertEqual(errors, [], [str(issue) for issue in issues])

    def test_unmanaged_seat_does_not_need_devices(self) -> None:
        layout = self.base()
        layout.seats[1].enabled = False
        layout.devices = []
        errors = [issue for issue in layout.validate() if issue.is_error]
        self.assertEqual(errors, [])

    def test_managed_seat_needs_a_monitor(self) -> None:
        layout = self.base()
        layout.devices = [keyboard()]
        errors = [issue for issue in layout.validate() if issue.is_error]
        self.assertTrue(any("no monitor" in issue.message for issue in errors))

    def test_managed_seat_without_input_is_a_warning(self) -> None:
        layout = self.base()
        layout.devices = [monitor()]
        issues = layout.validate()
        self.assertFalse(any(issue.is_error for issue in issues))
        self.assertTrue(any("no keyboard or mouse" in issue.message for issue in issues))

    def test_two_seats_cannot_share_an_account(self) -> None:
        layout = self.base()
        layout.seats[1].account_mode = "existing_account"
        layout.seats[1].account_name = "alice"
        layout.seats[0].managed = True
        layout.devices.append(monitor(seat_id="seat0", name="Main monitor"))
        layout.devices.append(keyboard(seat_id="seat0", name="Main keyboard"))
        errors = [issue for issue in layout.validate() if issue.is_error]
        self.assertTrue(any("already used by seat0" in issue.message for issue in errors))

    def test_temporary_guests_do_not_collide(self) -> None:
        layout = self.base()
        layout.seats.append(seat("seat2", account_mode="temporary_guest", account_name=""))
        layout.devices.extend([
            monitor(seat_id="seat2", name="Second monitor"),
            keyboard(seat_id="seat2", name="Second keyboard"),
        ])
        errors = [issue for issue in layout.validate() if issue.is_error]
        self.assertEqual(errors, [])

    def test_invalid_account_name_is_rejected(self) -> None:
        layout = self.base()
        layout.seats[1].account_mode = "persistent_guest"
        layout.seats[1].account_name = "Not A Name"
        errors = [issue for issue in layout.validate() if issue.is_error]
        self.assertTrue(any("not a valid Linux account" in issue.message for issue in errors))

    def test_unknown_seat_assignment_is_rejected(self) -> None:
        layout = self.base()
        layout.devices[0].seat_id = "seat9"
        errors = [issue for issue in layout.validate() if issue.is_error]
        self.assertTrue(any("unknown seat" in issue.message for issue in errors))

    def test_seat0_must_exist(self) -> None:
        layout = self.base()
        layout.seats = [s for s in layout.seats if s.id != "seat0"]
        errors = [issue for issue in layout.validate() if issue.is_error]
        self.assertTrue(any("must keep seat0" in issue.message for issue in errors))


class SerialisationTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        layout = Layout.new("alice")
        layout.mode = "lease"
        layout.auto_apply = True
        layout.seats.append(seat("seat1", account_mode="temporary_guest", account_name=""))
        layout.seats[1].display_mode = "lease"
        layout.devices = [monitor(), keyboard()]

        restored = Layout.from_dict(json.loads(json.dumps(layout.to_dict())))
        self.assertEqual(restored.mode, "lease")
        self.assertTrue(restored.auto_apply)
        self.assertEqual(restored.seats[1].display_mode, "lease")
        self.assertEqual([s.id for s in restored.seats], ["seat0", "seat1"])
        self.assertEqual(len(restored.devices), 2)
        self.assertEqual(restored.devices[0].attrs["lease"], "card0-DP-1")

    def test_v1_layout_is_migrated(self) -> None:
        restored = Layout.from_dict({
            "schema_version": 1,
            "seats": [
                {"id": "seat0", "name": "Desktop"},
                {"id": "seat1", "name": "Guest", "account_mode": "temporary_guest"},
            ],
            "devices": [{"id": "input:kbd", "kind": "Keyboard", "name": "KBD", "seat_id": "seat1"}],
        })
        self.assertEqual(restored.schema_version, 3)
        self.assertFalse(restored.seats[0].managed)
        self.assertTrue(restored.seats[1].managed)
        self.assertEqual(restored.seats[1].display_mode, "inherit")
        self.assertFalse(restored.devices[0].connected)

    def test_unsupported_schema_is_rejected(self) -> None:
        with self.assertRaises(LayoutError):
            Layout.from_dict({"schema_version": 99, "seats": [{"id": "seat0"}]})

    def test_empty_seats_are_rejected(self) -> None:
        with self.assertRaises(LayoutError):
            Layout.from_dict({"schema_version": 3, "seats": []})

    def test_save_is_atomic_and_reloadable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "layout.json"
            layout = Layout.new("alice")
            layout.save(path)
            self.assertTrue(path.is_file())
            self.assertFalse(path.with_name(path.name + ".tmp").exists())
            self.assertEqual(Layout.load(path).seats[0].account_name, "alice")

    def test_load_or_new_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            layout = load_or_new(Path(tmp) / "missing.json", "alice")
            self.assertEqual(layout.seats[0].account_name, "alice")

    def test_bad_json_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.json"
            path.write_text("{not json")
            with self.assertRaises(LayoutError):
                Layout.load(path)


class DeviceOrderTests(unittest.TestCase):
    def test_monitors_first_then_inputs_then_audio(self) -> None:
        devices = [
            Device(id="a", kind="Speaker", name="Z", seat_id="seat0"),
            Device(id="b", kind="Mouse", name="M", seat_id="seat0"),
            Device(id="c", kind="Monitor", name="B", seat_id="seat0"),
            Device(id="d", kind="Monitor", name="A", seat_id="seat0"),
            Device(id="e", kind="Keyboard + Mouse", name="K", seat_id="seat0"),
        ]
        ordered = sorted(devices, key=device_sort_key)
        self.assertEqual([device.id for device in ordered], ["d", "c", "e", "b", "a"])

    def test_disconnected_devices_sort_last(self) -> None:
        devices = [
            Device(id="a", kind="Monitor", name="A", seat_id="seat0", connected=False),
            Device(id="b", kind="Speaker", name="B", seat_id="seat0", connected=True),
        ]
        self.assertEqual(sorted(devices, key=device_sort_key)[0].id, "b")


if __name__ == "__main__":
    unittest.main()
