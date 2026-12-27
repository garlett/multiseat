"""Tests for the agent protocol and hot-plug event coalescing."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from multiseat import agent
from multiseat.hotplug import HotplugEvent
from multiseat.protocol import RESULT_MARKER, decode_result, encode_result


class ProtocolTests(unittest.TestCase):
    def test_result_roundtrip(self) -> None:
        payload = {"ok": True, "log": ["one", "two"], "errors": [], "state": None}
        text = f"some log output\n{encode_result(payload)}\n"
        self.assertEqual(decode_result(text), payload)

    def test_missing_marker_is_none(self) -> None:
        self.assertIsNone(decode_result("no result here"))
        self.assertIsNone(decode_result(""))

    def test_broken_json_is_none(self) -> None:
        self.assertIsNone(decode_result(RESULT_MARKER + "{oops"))

    def test_non_object_is_none(self) -> None:
        self.assertIsNone(decode_result(RESULT_MARKER + "[1, 2]"))

    def test_last_marker_wins(self) -> None:
        text = encode_result({"ok": False}) + "\n" + encode_result({"ok": True})
        self.assertEqual(decode_result(text), {"ok": True})


class AgentTests(unittest.TestCase):
    def test_systemd_unit_template_is_valid_and_complete(self) -> None:
        rendered = agent.UNIT_TEMPLATE.format(root="/usr/lib/multiseat", python="/usr/bin/python3")
        self.assertIn("[Unit]", rendered)
        self.assertIn("[Service]", rendered)
        self.assertIn("Environment=PYTHONPATH=/usr/lib/multiseat", rendered)
        self.assertIn("ExecStart=/usr/bin/python3 -m multiseat.agent boot", rendered)
        self.assertIn("ExecStop=/usr/bin/python3 -m multiseat.agent teardown", rendered)
        self.assertNotIn("](https://", rendered)

    def test_save_layout_ignores_payload_target(self) -> None:
        rendered = agent.UNIT_TEMPLATE.format(root="/usr/lib/multiseat", python="/usr/bin/python3")
        self.assertIn("Documentation=https://github.com/slinkybuky/multiseat", rendered)
        self.assertIn("https://github.com/slinkybuky/multiseat", rendered)
        self.assertIn("[Service]", rendered)
        self.assertIn("ExecStart=/usr/bin/python3 -m multiseat.agent boot", rendered)
        self.assertIn("ExecStop=/usr/bin/python3 -m multiseat.agent teardown", rendered)
        self.assertNotIn("](https://", rendered)

    def test_save_layout_ignores_payload_target(self) -> None:
        layout = agent.Layout.new("root")
        target = "/etc/multiseat/layout.json"
        with (
            patch.object(agent, "detect"),
            patch.object(agent.os, "geteuid", return_value=0),
            patch.object(agent, "system_layout_path", return_value=target),
            patch.object(agent.Layout, "save") as save,
        ):
            result = agent.execute("save-layout", {
                "layout": layout.to_dict(),
                "target": "/tmp/attacker-controlled-layout.json",
            })
        self.assertTrue(result["ok"], result["errors"])
        save.assert_called_once_with(target)


class HotplugEventTests(unittest.TestCase):
    def test_summary_deduplicates_and_truncates(self) -> None:
        event = HotplugEvent("change", ("add input", "add input", "remove usb"))
        self.assertEqual(event.summary(), "add input, remove usb")

    def test_summary_limits_long_lists(self) -> None:
        event = HotplugEvent("change", tuple(f"event {index}" for index in range(6)))
        summary = event.summary()
        self.assertTrue(summary.endswith("+2"))

    def test_empty_summary(self) -> None:
        self.assertEqual(HotplugEvent("poll", ()).summary(), "hardware changed")


if __name__ == "__main__":
    unittest.main()
