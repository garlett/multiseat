"""Tests for hardware discovery against a synthetic sysfs tree."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from multiseat.discovery import (
    bitmap_has,
    discover_audio,
    discover_inputs,
    discover_monitors,
    merge_devices,
    parse_edid,
    usb_parent,
)
from multiseat.model import Device


def make_edid(manufacturer: str = "AOC", model: str = "24G2W1G4",
              serial: str = "ABC123", product: int = 0x1234,
              serial_number: int = 0) -> bytes:
    blob = bytearray(128)
    blob[0:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"

    code = 0
    for letter in manufacturer[:3].ljust(3, "A"):
        code = (code << 5) | (ord(letter) - 64)
    blob[8:10] = code.to_bytes(2, "big")
    blob[10:12] = product.to_bytes(2, "little")
    blob[12:16] = serial_number.to_bytes(4, "little")

    def descriptor(kind: int, text: str) -> bytearray:
        block = bytearray(18)
        block[0:3] = b"\x00\x00\x00"
        block[3] = kind
        block[5:18] = text.encode("ascii")[:13].ljust(13, b"\n")
        return block

    blob[54:72] = descriptor(0xFC, model)
    blob[72:90] = descriptor(0xFF, serial)
    return bytes(blob)


def bitmap(bits: list[int], words: int = 5) -> str:
    values = [0] * words
    for bit in bits:
        values[len(values) - 1 - bit // 64] |= 1 << (bit % 64)
    return " ".join(f"{value:016x}" for value in values)


class EdidTests(unittest.TestCase):
    def test_parse_edid_identity(self) -> None:
        info = parse_edid(make_edid())
        self.assertEqual(info.manufacturer, "AOC")
        self.assertEqual(info.model, "24G2W1G4")
        self.assertEqual(info.serial, "ABC123")
        self.assertEqual(info.product_code, 0x1234)
        self.assertIn("AOC 24G2W1G4", info.display_name())
        self.assertIn("ABC123", info.display_name())
        self.assertEqual(info.identity(), "AOC-1234-ABC123")

    def test_invalid_edid_is_ignored(self) -> None:
        info = parse_edid(b"\x00" * 128)
        self.assertEqual(info.display_name(), "")
        self.assertEqual(info.identity(), "")

    def test_serial_number_is_used_when_no_text_serial(self) -> None:
        info = parse_edid(make_edid(serial="", serial_number=98765))
        self.assertEqual(info.identity(), "AOC-1234-98765")


class BitmapTests(unittest.TestCase):
    def test_high_word_first_layout(self) -> None:
        # Two words: the first one describes bits 64..127.
        value = f"{1 << 4:016x} {1 << 2:016x}"
        self.assertTrue(bitmap_has(value, 64 + 4))
        self.assertTrue(bitmap_has(value, 2))
        self.assertFalse(bitmap_has(value, 0))
        self.assertFalse(bitmap_has(value, 300))
        self.assertFalse(bitmap_has("", 0))
        self.assertFalse(bitmap_has("not-a-bitmap", 1))


class MonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "drm"
        connected = self.root / "card0-DP-1"
        connected.mkdir(parents=True)
        (connected / "status").write_text("connected\n")
        (connected / "edid").write_bytes(make_edid())

        disconnected = self.root / "card0-HDMI-A-1"
        disconnected.mkdir()
        (disconnected / "status").write_text("disconnected\n")

        writeback = self.root / "card0-Writeback-1"
        writeback.mkdir()
        (writeback / "status").write_text("connected\n")

        duplicate = self.root / "card0-DP-2"
        duplicate.mkdir()
        (duplicate / "status").write_text("connected\n")
        (duplicate / "edid").write_bytes(make_edid())

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_only_connected_connectors_are_listed(self) -> None:
        devices = discover_monitors(self.root)
        self.assertEqual(len(devices), 2)
        self.assertEqual(devices[0].kind, "Monitor")
        self.assertEqual(devices[0].attrs["card"], "card0")
        self.assertEqual(devices[0].attrs["lease"], "card0-DP-1")
        self.assertTrue(devices[0].connected)

    def test_two_identical_monitors_stay_separate(self) -> None:
        devices = discover_monitors(self.root)
        ids = [device.id for device in devices]
        self.assertEqual(len(set(ids)), len(ids))

    def test_missing_root_is_empty(self) -> None:
        self.assertEqual(discover_monitors(Path("/nonexistent/drm")), [])


class InputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.input_root = self.root / "input"
        self.event = self.input_root / "event3"
        device = self.event / "device"
        (device / "capabilities").mkdir(parents=True)
        (device / "capabilities" / "key").write_text(bitmap(list(range(2, 30)) + [272]))
        (device / "capabilities" / "rel").write_text(bitmap([0, 1], words=1))
        (device / "capabilities" / "abs").write_text("")
        (device / "name").write_text("Logitech K400\n")
        (device / "phys").write_text("usb-0000:00:14.0-1/input0\n")

        # The USB device node that owns the receiver, found by walking upwards.
        (self.root / "idVendor").write_text("046d\n")
        (self.root / "idProduct").write_text("c52b\n")
        (self.root / "serial").write_text("RECEIVER-1\n")
        (self.root / "product").write_text("Logitech USB Receiver\n")
        (self.root / "manufacturer").write_text("Logitech\n")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_keyboard_and_mouse_are_grouped_by_usb_serial(self) -> None:
        devices = discover_inputs(self.input_root)
        self.assertEqual(len(devices), 1)
        device = devices[0]
        self.assertEqual(device.kind, "Keyboard + Mouse")
        self.assertIn("Logitech", device.name)
        self.assertEqual(device.id, "input:usb:046d:c52b:RECEIVER-1")
        self.assertIn(str(self.event.resolve()), device.members)

    def test_usb_parent_is_detected(self) -> None:
        parent = usb_parent((self.event / "device").resolve())
        self.assertEqual(parent, self.root.resolve())

    def test_unclassified_usb_devices_are_listed(self) -> None:
        (self.event / "device" / "capabilities" / "key").write_text(bitmap([200, 201]))
        (self.event / "device" / "capabilities" / "rel").write_text("")
        self.assertEqual([d.kind for d in discover_inputs(self.input_root)], ["Other input"])


class AudioTests(unittest.TestCase):
    def _runner(self, sinks: list[dict], sources: list[dict]):
        def run(argv: list[str]):
            class Completed:
                returncode = 0
                stderr = ""
                stdout = json.dumps(sinks if argv[-1] == "sinks" else sources)

            return Completed()

        return run

    def test_sink_and_source_are_grouped(self) -> None:
        sinks = [{
            "name": "alsa_output.usb-headset.analog-stereo",
            "description": "Headset",
            "properties": {
                "device.class": "sound",
                "device.name": "alsa_card.usb-headset",
                "device.description": "Beyerdynamic Headset",
                "sysfs.path": "/devices/pci0000:00/usb1/1-3/sound/card2",
            },
        }]
        sources = [
            {
                "name": "alsa_output.usb-headset.analog-stereo.monitor",
                "properties": {"device.class": "monitor", "device.name": "alsa_card.usb-headset"},
            },
            {
                "name": "alsa_input.usb-headset.analog-mono",
                "properties": {
                    "device.class": "sound",
                    "device.name": "alsa_card.usb-headset",
                    "device.description": "Beyerdynamic Headset",
                    "sysfs.path": "/devices/pci0000:00/usb1/1-3/sound/card2",
                },
            },
        ]
        devices = discover_audio(self._runner(sinks, sources), pactl="/usr/bin/pactl")
        self.assertEqual(len(devices), 1)
        self.assertIn("Speaker", devices[0].kind)
        self.assertIn("Microphone", devices[0].kind)
        self.assertEqual(devices[0].attrs["card"], "card2")
        self.assertTrue(devices[0].attrs["sysfs"].startswith("/sys/devices"))

    def test_audio_is_optional(self) -> None:
        with mock.patch("multiseat.discovery.shutil.which", return_value=None):
            self.assertEqual(discover_audio(), [])

        def broken(argv: list[str]):
            return type("Completed", (), {"returncode": 1, "stdout": "", "stderr": ""})()

        self.assertEqual(discover_audio(broken, pactl="/usr/bin/pactl"), [])


class MergeTests(unittest.TestCase):
    def test_known_device_keeps_its_seat(self) -> None:
        known = [Device(id="input:1", kind="Keyboard", name="KBD", seat_id="seat2")]
        discovered = [Device(id="input:1", kind="Keyboard", name="KBD", seat_id="seat0")]
        merged = merge_devices(known, discovered)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].seat_id, "seat2")
        self.assertTrue(merged[0].connected)

    def test_disconnected_device_is_kept(self) -> None:
        known = [Device(id="input:2", kind="Mouse", name="Mouse", seat_id="seat1")]
        merged = merge_devices(known, [])
        self.assertEqual(len(merged), 1)
        self.assertFalse(merged[0].connected)
        self.assertEqual(merged[0].seat_id, "seat1")

    def test_same_physical_device_with_new_id_is_collapsed(self) -> None:
        known = [Device(
            id="input:usb:1:2:SN", kind="Keyboard", name="KBD", seat_id="seat1",
            members=["/sys/input/event7"],
        )]
        discovered = [Device(
            id="input:usb-path:/sys/usb", kind="Keyboard", name="KBD", seat_id="seat0",
            members=["/sys/input/event7"],
        )]
        merged = merge_devices(known, discovered)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].id, "input:usb-path:/sys/usb")
        self.assertEqual(merged[0].seat_id, "seat1")

    def test_different_categories_are_never_merged(self) -> None:
        known = [Device(
            id="monitor:1", kind="Monitor", name="Monitor", seat_id="seat1",
            path="/sys/class/drm/card0-DP-1",
        )]
        discovered = [Device(
            id="input:1", kind="Keyboard", name="KBD", seat_id="seat0",
            path="/sys/class/drm/card0-DP-1",
        )]
        merged = merge_devices(known, discovered)
        self.assertEqual(len(merged), 2)


if __name__ == "__main__":
    unittest.main()
