"""Tests for host probing and package hints."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from multiseat.host import Card, Host, _probe_lease, detect, parse_os_release


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def make_drm_root(root: Path) -> Path:
    drm = root / "drm"
    for node, driver, boot in (("card0", "i915", "1"), ("card1", "nvidia", "0")):
        device = drm / node / "device"
        write(device / "boot_vga", boot)
        driver_dir = drm / driver
        driver_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(f"../../{driver}", device / "driver")
    write(drm / "card0-DP-1" / "status", "connected\n")
    write(drm / "card0-HDMI-A-1" / "status", "disconnected\n")
    write(drm / "card0-Writeback-1" / "status", "connected\n")
    write(drm / "card1-HDMI-A-1" / "status", "connected\n")
    return drm


class OsReleaseTests(unittest.TestCase):
    def test_values_are_parsed_and_unquoted(self) -> None:
        values = parse_os_release(
            'NAME="CachyOS Linux"\n'
            "ID=cachyos\n"
            'ID_LIKE="arch"\n'
            "# a comment\n"
            "PRETTY_NAME='CachyOS'\n"
            "BROKEN_LINE\n"
        )
        self.assertEqual(values["NAME"], "CachyOS Linux")
        self.assertEqual(values["ID_LIKE"], "arch")
        self.assertEqual(values["PRETTY_NAME"], "CachyOS")
        self.assertNotIn("BROKEN_LINE", values)

    def test_missing_values_are_empty(self) -> None:
        self.assertEqual(parse_os_release(""), {})


class DetectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.drm = make_drm_root(self.root)

        self.paths = {
            "weston": "/usr/bin/weston",
            "pacman": "/usr/bin/pacman",
            "systemctl": "/usr/bin/systemctl",
            "loginctl": "/usr/bin/loginctl",
            "pactl": "/usr/bin/pactl",
            "wpctl": "/usr/bin/wpctl",
            "pkexec": "/usr/bin/pkexec",
            "udevadm": "/usr/bin/udevadm",
        }

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def host(self, **overrides) -> Host:
        def which(name: str) -> str | None:
            return self.paths.get(name)

        return detect(
            which=which,
            run=lambda argv: "",
            os_release_text=(
                'NAME="CachyOS"\nID=cachyos\nID_LIKE=arch\nPRETTY_NAME="CachyOS Linux"\n'
            ),
            drm_root=self.drm,
            **overrides,
        )

    def test_detects_distro_tools_and_gpus(self) -> None:
        host = self.host()
        self.assertEqual(host.distro_id, "cachyos")
        self.assertEqual(host.distro_like, ("arch",))
        self.assertEqual(host.family, "arch")
        self.assertEqual(host.package_manager, "pacman")
        self.assertTrue(host.has_systemd)
        self.assertTrue(host.has_logind)
        self.assertEqual(host.audio_server, "pipewire")
        self.assertEqual(host.escalation, "pkexec")
        self.assertEqual([card.node for card in host.cards], ["card0", "card1"])
        self.assertTrue(host.per_card_ready())
        self.assertFalse(host.lease_ready())

    def test_cards_include_driver_and_connectors(self) -> None:
        host = self.host()
        card0 = host.card("card0")
        self.assertIsNotNone(card0)
        assert card0 is not None
        self.assertEqual(card0.driver, "i915")
        self.assertTrue(card0.boot_vga)
        self.assertEqual(card0.connected, ("card0-DP-1",))
        self.assertEqual(card0.connectors, ("card0-DP-1", "card0-HDMI-A-1"))
        self.assertEqual(host.cards_with_outputs(), host.cards)

    def test_audio_falls_back_to_pulseaudio(self) -> None:
        self.paths.pop("wpctl")
        self.assertEqual(self.host().audio_server, "pulseaudio")
        self.paths.pop("pactl")
        self.assertEqual(self.host().audio_server, "none")

    def test_escalation_prefers_pkexec_then_sudo(self) -> None:
        self.paths.pop("pkexec")
        self.paths["sudo"] = "/usr/bin/sudo"
        self.assertEqual(self.host().escalation, "sudo")
        self.paths.pop("sudo")
        self.assertIsNone(self.host().escalation)

    def test_install_command_per_package_manager(self) -> None:
        host = self.host()
        self.assertEqual(host.install_command(["weston"]), "pkexec pacman -S --needed weston")
        self.assertEqual(
            host.install_command(["weston", "xwayland"]),
            "pkexec pacman -S --needed weston xorg-xwayland",
        )
        self.assertIsNone(host.install_command(["does-not-exist"]))

        host.package_manager = "apt"
        self.assertEqual(host.install_command(["weston", "labwc"]), "pkexec apt install weston labwc")

        host.package_manager = "emerge"
        self.assertEqual(host.install_command(["weston"]), "pkexec emerge --ask=n dev-libs/weston")

        host.is_root = True
        self.assertEqual(host.install_command(["weston"]), "emerge --ask=n dev-libs/weston")

    def test_install_command_without_package_manager(self) -> None:
        host = self.host()
        host.package_manager = None
        self.assertIsNone(host.install_command(["weston"]))

    def test_weston_lease_probe_requires_explicit_help_flag(self) -> None:
        self.assertTrue(_probe_lease("/usr/bin/weston", lambda argv: "usage: weston --drm-lease"))
        self.assertFalse(_probe_lease("/usr/bin/weston", lambda argv: "usage: weston --backend"))

    def test_patched_wlroots_is_detected_by_linkage(self) -> None:
        calls: list[list[str]] = []

        def run(argv: list[str]) -> str:
            calls.append(argv)
            return "libdlmclient.so => /usr/lib/libdlmclient.so"

        self.assertTrue(_probe_lease("/usr/bin/labwc", run))
        self.assertEqual(calls, [["ldd", "/usr/bin/labwc"]])

    def test_lease_capability_can_be_injected(self) -> None:
        host = self.host(
            lease_capable={"weston": True, "labwc": False},
            lease_dir=self.root / "dlm",
        )
        self.assertEqual(host.lease_dir, self.root / "dlm")
        self.assertEqual(host.lease_compositors(), ["weston"])
        host.lease_manager = "/usr/bin/drm-lease-manager"
        self.assertTrue(host.lease_ready())

    def test_family_mapping(self) -> None:
        def family(distro_id: str, like: tuple[str, ...] = ()) -> str:
            return Host(distro_id=distro_id, distro_like=like).family

        self.assertEqual(family("cachyos"), "arch")
        self.assertEqual(family("ubuntu", ("debian",)), "debian")
        self.assertEqual(family("nobara"), "fedora")
        self.assertEqual(family("opensuse-tumbleweed"), "suse")
        self.assertEqual(family("alpine"), "alpine")
        self.assertEqual(family("void"), "void")
        self.assertEqual(family("gentoo"), "gentoo")
        self.assertEqual(family("plan9"), "generic")

    def test_checks_report_missing_compositor(self) -> None:
        self.paths.pop("weston")
        host = self.host()
        messages = [issue.message for issue in host.checks(1)]
        self.assertTrue(any("No supported compositor" in message for message in messages))
        self.assertTrue(any("drm-lease-manager not found" in message for message in messages))

    def test_checks_warn_when_not_enough_gpus(self) -> None:
        host = self.host(lease_capable={"weston": False})
        messages = [issue.message for issue in host.checks(4)]
        self.assertTrue(any("need 4 GPUs" in message for message in messages))

    def test_checks_reject_missing_escalation(self) -> None:
        self.paths.pop("pkexec")
        host = self.host()
        self.assertTrue(any("cannot apply changes" in issue.message for issue in host.checks(1)))

    def test_linux_is_required(self) -> None:
        host = Host(is_linux=False)
        self.assertTrue(host.checks(1)[0].is_error)
        self.assertIn("Linux", host.checks(1)[0].message)


class CardTests(unittest.TestCase):
    def test_lease_names_follow_connected_connectors(self) -> None:
        card = Card(
            node="card0",
            devnode="/dev/dri/card0",
            driver="amdgpu",
            sysfs="/sys/devices/pci0000:00/0000:00:02.0",
            drm_sysfs="/sys/class/drm/card0",
            connectors=("card0-DP-1", "card0-DP-2"),
            connected=("card0-DP-1", "card0-DP-2"),
        )
        self.assertEqual(card.lease_names, ("card0-DP-1", "card0-DP-2"))
        self.assertTrue(card.has_connector("card0-DP-2"))
        self.assertFalse(card.has_connector("card1-DP-1"))


if __name__ == "__main__":
    unittest.main()
