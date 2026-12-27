"""Tests for planning, signatures and hot-plug diffing."""

from __future__ import annotations

import unittest

from dataclasses import replace

from multiseat.host import Card, Host
from multiseat.model import Device, Layout, Seat
from multiseat.planner import (
    Action,
    build_plan,
    choose_mode,
    filter_plan,
    state_from_plan,
    teardown_plan,
)


def card(node: str, driver: str, connector: str, boot_vga: bool = False) -> Card:
    return Card(
        node=node,
        devnode=f"/dev/dri/{node}",
        driver=driver,
        sysfs=f"/sys/devices/pci0000:00/0000:00:{node[-1]}.0",
        drm_sysfs=f"/sys/class/drm/{node}",
        boot_vga=boot_vga,
        connectors=(f"{node}-{connector}",),
        connected=(f"{node}-{connector}",),
    )


def make_host(*, lease_manager: str | None = None, lease_weston: bool = True,
              cards: list[Card] | None = None) -> Host:
    return Host(
        distro_id="arch",
        pretty_name="Test Linux",
        package_manager="pacman",
        has_systemd=True,
        has_logind=True,
        audio_server="pipewire",
        tools={
            "weston": "/usr/bin/weston",
            "loginctl": "/usr/bin/loginctl",
            "systemctl": "/usr/bin/systemctl",
            "pkexec": "/usr/bin/pkexec",
        },
        lease_capable={"weston": lease_weston, "labwc": True},
        cards=cards if cards is not None else [
            card("card0", "i915", "DP-1", boot_vga=True),
            card("card1", "nvidia", "HDMI-A-1"),
        ],
        lease_manager=lease_manager,
        escalation="pkexec",
        user="tester",
    )


def monitor(seat_id: str, card_node: str = "card1", connector: str = "HDMI-A-1",
            name: str = "Monitor") -> Device:
    return Device(
        id=f"monitor:{name}",
        kind="Monitor",
        name=name,
        path=f"/sys/class/drm/{card_node}-{connector}",
        seat_id=seat_id,
        connected=True,
        attrs={
            "card": card_node,
            "connector": connector,
            "lease": f"{card_node}-{connector}",
            "sysfs": f"/sys/class/drm/{card_node}-{connector}",
        },
    )


def input_device(seat_id: str, name: str = "Keyboard") -> Device:
    return Device(
        id=f"input:{name}",
        kind="Keyboard + Mouse",
        name=name,
        path=f"/sys/input/{name}",
        seat_id=seat_id,
        connected=True,
        attrs={"sysfs": f"/sys/input/{name}"},
    )


def make_layout(seats: int = 1, *, mode: str = "auto", managed_main: bool = False) -> Layout:
    layout = Layout.new("tester")
    layout.mode = mode
    layout.seats[0].managed = managed_main
    if managed_main:
        layout.devices.extend([
            monitor("seat0", "card0", "DP-1", "Main monitor"),
            input_device("seat0", "Main keyboard"),
        ])
    for index in range(1, seats + 1):
        seat_id = f"seat{index}"
        layout.seats.append(Seat(
            id=seat_id, name=f"Seat {index}", account_mode="temporary_guest",
            account_name="", compositor="weston", managed=True, enabled=True,
        ))
        layout.devices.extend([
            monitor(seat_id, f"card{index % 2}", "HDMI-A-1", f"Monitor {index}"),
            input_device(seat_id, f"Keyboard {index}"),
        ])
    return layout


class ModeTests(unittest.TestCase):
    def test_auto_uses_per_card_when_gpus_are_plentiful(self) -> None:
        self.assertEqual(choose_mode(make_layout(1), make_host()), "per_card")

    def test_auto_uses_lease_when_gpus_run_out(self) -> None:
        host = make_host(lease_manager="/usr/bin/drm-lease-manager")
        host.cards = [card("card0", "i915", "DP-1", boot_vga=True)]
        layout = make_layout(2)
        self.assertEqual(choose_mode(layout, host), "lease")

    def test_unmanaged_desktop_reserves_a_card(self) -> None:
        host = make_host()
        host.cards = [card("card0", "i915", "DP-1", boot_vga=True)]
        self.assertEqual(choose_mode(make_layout(0), host), "per_card")

    def test_explicit_mode_wins(self) -> None:
        self.assertEqual(choose_mode(make_layout(1, mode="lease"), make_host()), "lease")
        self.assertEqual(
            choose_mode(make_layout(1, mode="per_card"), make_host(lease_manager="/x")),
            "per_card",
        )


class PlanTests(unittest.TestCase):
    def test_per_card_plan_allocates_free_gpus(self) -> None:
        layout = make_layout(1)
        plan = build_plan(layout, make_host(), user_exists=lambda name: True)
        self.assertEqual(plan.mode, "per_card")
        self.assertEqual(plan.errors, [], [str(issue) for issue in plan.errors])
        seat = plan.seats["seat1"]
        self.assertEqual(seat.card, "card1")
        self.assertEqual(seat.compositor, "weston")
        self.assertIn("--drm-device=card1", seat.argv)
        self.assertIn("--seat=seat1", seat.argv)
        self.assertEqual(seat.env["XDG_SEAT"], "seat1")
        self.assertEqual(seat.unit, "multiseat-seat1")

    def test_reserved_card_is_never_reused(self) -> None:
        layout = make_layout(1)
        layout.devices = [
            monitor("seat1", "card0", "DP-1", "Main monitor"),
            input_device("seat1", "Keyboard"),
        ]
        plan = build_plan(layout, make_host(), user_exists=lambda name: True)
        self.assertTrue(any("already used" in str(issue) for issue in plan.errors))

    def test_missing_gpu_is_reported(self) -> None:
        layout = make_layout(1)
        layout.devices = [
            Device(id="monitor:mystery", kind="Monitor", name="Mystery",
                   seat_id="seat1", connected=True),
            input_device("seat1", "Keyboard"),
        ]
        host = make_host()
        host.cards = [card("card0", "i915", "DP-1", boot_vga=True)]
        plan = build_plan(layout, host, user_exists=lambda name: True)
        self.assertTrue(any("No free GPU" in str(issue) for issue in plan.errors))

    def test_monitors_on_two_gpus_are_rejected(self) -> None:
        layout = make_layout(1)
        layout.devices.append(monitor("seat1", "card0", "DP-1", "Second monitor"))
        plan = build_plan(layout, make_host(), user_exists=lambda name: True)
        self.assertTrue(any("different GPUs" in str(issue) for issue in plan.errors))

    def test_unmanaged_seat_is_only_recorded(self) -> None:
        layout = make_layout(1)
        plan = build_plan(layout, make_host(), user_exists=lambda name: True)
        main = plan.seats["seat0"]
        self.assertFalse(main.managed)
        self.assertEqual(main.argv, [])
        self.assertEqual(main.compositor, "existing session")

    def test_missing_existing_account_is_an_error(self) -> None:
        layout = make_layout(1)
        layout.seats[1].account_mode = "existing_account"
        layout.seats[1].account_name = "carol"
        plan = build_plan(layout, make_host(), user_exists=lambda name: False)
        self.assertTrue(any("does not exist" in str(issue) for issue in plan.errors))

    def test_temporary_guest_actions_are_planned(self) -> None:
        plan = build_plan(make_layout(1), make_host(), user_exists=lambda name: False)
        kinds = {action.kind for action in plan.actions}
        self.assertIn("ensure_user", kinds)
        self.assertIn("reset_home", kinds)
        account = plan.seats["seat1"].account
        self.assertEqual(account, "multiseat-seat1")
        self.assertEqual(plan.seats["seat1"].home, "/run/multiseat/guests/multiseat-seat1")

    def test_lease_plan_names_leases_and_writes_dlm_config(self) -> None:
        layout = make_layout(1, mode="lease")
        host = make_host(lease_manager="/usr/bin/drm-lease-manager")
        plan = build_plan(layout, host, user_exists=lambda name: True)
        self.assertEqual(plan.errors, [], [str(issue) for issue in plan.errors])
        seat = plan.seats["seat1"]
        self.assertEqual(seat.lease, "seat1-card1")
        self.assertIn("--drm-lease=seat1-card1", seat.argv)

        configs = [action for action in plan.actions
                   if action.kind == "write_file" and "dlm-card1" in action.data["path"]]
        self.assertEqual(len(configs), 1)
        self.assertIn('name = "seat1-card1"', configs[0].data["content"])
        self.assertIn('connectors = ["HDMI-A-1"]', configs[0].data["content"])

        waits = [action for action in plan.actions if action.kind == "wait_path"]
        self.assertEqual(waits[0].data["path"], "/var/run/drm-lease-manager/seat1-card1")

    def test_lease_mode_without_manager_is_an_error(self) -> None:
        plan = build_plan(make_layout(1, mode="lease"), make_host(), user_exists=lambda name: True)
        self.assertTrue(any("drm-lease-manager" in str(issue) for issue in plan.errors))

    def test_lease_mode_rejects_non_lease_compositor(self) -> None:
        layout = make_layout(1, mode="lease")
        layout.seats[1].compositor = "weston"
        host = make_host(lease_manager="/x", lease_weston=False)
        plan = build_plan(layout, host, user_exists=lambda name: True)
        self.assertTrue(any("does not support DRM leases" in str(issue) for issue in plan.errors))

    def test_kiosk_shell_is_weston_only(self) -> None:
        layout = make_layout(1)
        layout.seats[1].shell = "kiosk"
        layout.seats[1].compositor = "labwc"
        plan = build_plan(layout, make_host(), user_exists=lambda name: True)
        self.assertTrue(any("kiosk shell is a weston feature" in str(issue) for issue in plan.issues))

    def test_udev_master_of_seat_rule_is_written(self) -> None:
        plan = build_plan(make_layout(1), make_host(), user_exists=lambda name: True)
        files = [action for action in plan.actions
                 if action.kind == "write_file" and action.data["path"].endswith("71-multiseat-input-seat.rules")]
        self.assertEqual(len(files), 1)
        self.assertIn("master-of-seat", files[0].data["content"])

    def test_attach_actions_cover_card_inputs_and_audio(self) -> None:
        layout = make_layout(1)
        audio = Device(
            id="audio:card2", kind="Speaker + Microphone", name="Headset",
            path="/sys/devices/usb1/1-3/sound/card2", seat_id="seat1", connected=True,
            attrs={"sysfs": "/sys/devices/usb1/1-3/sound/card2", "card": "card2"},
        )
        layout.devices.append(audio)
        plan = build_plan(layout, make_host(), user_exists=lambda name: True)
        attached = {action.data["path"] for action in plan.actions if action.kind == "attach"}
        self.assertIn("/sys/devices/pci0000:00/0000:00:1.0", attached)
        self.assertIn("/sys/input/Keyboard 1", attached)
        self.assertIn("/sys/devices/usb1/1-3/sound/card2", attached)

    def test_extra_apps_become_part_of_units(self) -> None:
        layout = make_layout(1)
        layout.seats[1].apps = ["firefox"]
        plan = build_plan(layout, make_host(), user_exists=lambda name: True)
        units = {action.data.get("unit") for action in plan.actions if action.kind == "start_unit"}
        self.assertIn("multiseat-seat1-app1", units)

    def test_display_num_is_exported_for_extra_apps(self) -> None:
        layout = make_layout(1)
        layout.seats[1].apps = ["firefox"]
        plan = build_plan(layout, make_host(), user_exists=lambda name: True)
        app = next(action for action in plan.actions
                   if action.kind == "start_unit" and action.data["unit"].endswith("-app1"))
        self.assertEqual(app.data["env"]["WAYLAND_DISPLAY"], "wayland-0")


class SingleCardTests(unittest.TestCase):
    def make_two_output_host(self) -> Host:
        host = make_host(lease_manager="/usr/bin/drm-lease-manager")
        host.cards = [
            card("card0", "i915", "DP-1", boot_vga=True),
            replace(
                card("card1", "nvidia", "DP-1"),
                connectors=("card1-DP-1", "card1-HDMI-A-1"),
                connected=("card1-DP-1", "card1-HDMI-A-1"),
            ),
            card("card2", "nvidia", "HDMI-A-1"),
        ]
        return host

    def test_two_seats_share_one_card_with_leases(self) -> None:
        host = self.make_two_output_host()
        layout = make_layout(2, mode="lease")
        layout.devices = [
            monitor("seat1", "card1", "DP-1", "TV one"),
            input_device("seat1", "Keyboard 1"),
            monitor("seat2", "card1", "HDMI-A-1", "TV two"),
            input_device("seat2", "Keyboard 2"),
        ]
        plan = build_plan(layout, host, user_exists=lambda name: True)
        self.assertEqual(plan.errors, [], [str(issue) for issue in plan.errors])
        self.assertEqual(plan.mode, "lease")

        self.assertEqual(plan.seats["seat1"].lease, "seat1-card1")
        self.assertEqual(plan.seats["seat2"].lease, "seat2-card1")
        self.assertIn("--drm-lease=seat1-card1", plan.seats["seat1"].argv)

        configs = [action for action in plan.actions
                   if action.kind == "write_file" and "dlm-card1" in action.data["path"]]
        self.assertEqual(len(configs), 1)
        self.assertIn('name = "seat1-card1"', configs[0].data["content"])
        self.assertIn('name = "seat2-card1"', configs[0].data["content"])
        self.assertEqual(
            len([action for action in plan.actions if action.kind == "wait_path"]), 2,
        )

    def test_leases_and_per_card_seats_can_be_mixed(self) -> None:
        host = self.make_two_output_host()
        layout = make_layout(2)
        layout.seats[1].display_mode = "lease"
        layout.seats[2].display_mode = "per_card"
        layout.devices = [
            monitor("seat1", "card1", "DP-1", "Leased TV"),
            input_device("seat1", "Keyboard 1"),
            monitor("seat2", "card2", "HDMI-A-1", "Own GPU"),
            input_device("seat2", "Keyboard 2"),
        ]
        plan = build_plan(layout, host, user_exists=lambda name: True)
        self.assertEqual(plan.errors, [], [str(issue) for issue in plan.errors])
        self.assertEqual(plan.mode, "mixed")
        self.assertEqual(plan.seats["seat1"].mode, "lease")
        self.assertEqual(plan.seats["seat2"].mode, "per_card")
        self.assertIn("--drm-lease=seat1-card1", plan.seats["seat1"].argv)
        self.assertIn("--drm-device=card2", plan.seats["seat2"].argv)
        self.assertIn("multiseat-dlm-card1", plan.units())

        attached = {action.data["path"] for action in plan.actions if action.kind == "attach"}
        self.assertIn(host.card("card2").sysfs, attached)
        self.assertNotIn(host.card("card1").sysfs, attached)

    def test_lease_card_is_not_reused_by_a_per_card_seat(self) -> None:
        host = make_host(lease_manager="/usr/bin/drm-lease-manager")
        host.cards = [
            card("card0", "i915", "DP-1", boot_vga=True),
            card("card1", "nvidia", "HDMI-A-1"),
        ]
        layout = make_layout(2, mode="per_card")
        layout.seats[1].display_mode = "lease"
        layout.devices = [
            monitor("seat1", "card1", "HDMI-A-1", "Leased TV"),
            input_device("seat1", "Keyboard 1"),
            monitor("seat2", "card1", "DP-1", "Second TV"),
            input_device("seat2", "Keyboard 2"),
        ]
        plan = build_plan(layout, host, user_exists=lambda name: True)
        self.assertTrue(any("reserved for DRM leases" in str(issue) for issue in plan.errors))

    def test_lease_on_the_running_desktops_card_is_rejected(self) -> None:
        host = make_host(lease_manager="/usr/bin/drm-lease-manager")
        layout = make_layout(1, mode="lease")
        layout.devices = [
            monitor("seat1", "card0", "DP-1", "Desktop TV"),
            input_device("seat1", "Keyboard"),
        ]
        plan = build_plan(layout, host, user_exists=lambda name: True)
        self.assertTrue(any("only DRM master" in str(issue) for issue in plan.errors))

    def test_same_connector_cannot_be_leased_twice(self) -> None:
        host = self.make_two_output_host()
        layout = make_layout(2, mode="lease")
        layout.devices = [
            monitor("seat1", "card1", "DP-1", "First TV"),
            input_device("seat1", "Keyboard 1"),
            monitor("seat2", "card1", "DP-1", "Same connector"),
            input_device("seat2", "Keyboard 2"),
        ]
        plan = build_plan(layout, host, user_exists=lambda name: True)
        self.assertTrue(any("already leased" in str(issue) for issue in plan.errors))


class SignatureTests(unittest.TestCase):
    def test_signature_is_stable(self) -> None:
        layout = make_layout(1)
        host = make_host()
        first = build_plan(layout, host, user_exists=lambda name: True).seats["seat1"].signature
        second = build_plan(layout, host, user_exists=lambda name: True).seats["seat1"].signature
        self.assertEqual(first, second)

    def test_input_changes_do_not_change_the_signature(self) -> None:
        layout = make_layout(1)
        host = make_host()
        before = build_plan(layout, host, user_exists=lambda name: True).seats["seat1"].signature
        extra = input_device("seat1", "Extra mouse")
        layout.devices.append(extra)
        after = build_plan(layout, host, user_exists=lambda name: True).seats["seat1"].signature
        self.assertEqual(before, after)

    def test_monitor_changes_change_the_signature(self) -> None:
        layout = make_layout(1)
        host = make_host()
        before = build_plan(layout, host, user_exists=lambda name: True).seats["seat1"].signature
        layout.seats[1].shell = "kiosk"
        after = build_plan(layout, host, user_exists=lambda name: True).seats["seat1"].signature
        self.assertNotEqual(before, after)

    def test_state_roundtrip(self) -> None:
        plan = build_plan(make_layout(1), make_host(), user_exists=lambda name: True)
        state = state_from_plan(plan)
        self.assertEqual(state["mode"], "per_card")
        self.assertIn("seat1", state["seats"])
        self.assertEqual(state["units"], ["multiseat-seat1"])


class FilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.layout = make_layout(1)
        self.host = make_host()
        self.plan = build_plan(self.layout, self.host, user_exists=lambda name: True)
        self.state = state_from_plan(self.plan)

    def test_nothing_is_skipped_without_state(self) -> None:
        filtered = filter_plan(self.plan, None)
        self.assertEqual(len(filtered.actions), len(self.plan.actions))

    def test_unchanged_seat_is_not_restarted(self) -> None:
        filtered = filter_plan(self.plan, self.state)
        self.assertEqual(filtered.skipped_seats, ["seat1"])
        self.assertFalse(any(action.kind == "start_unit" for action in filtered.actions))
        self.assertFalse(any(action.kind == "ensure_user" for action in filtered.actions))

    def test_device_move_still_re_attaches_live(self) -> None:
        filtered = filter_plan(self.plan, self.state)
        self.assertTrue(any(action.kind == "attach" for action in filtered.actions))
        self.assertTrue(any(action.kind == "reload_udev" for action in filtered.actions))

    def test_changed_seat_is_restarted(self) -> None:
        self.layout.seats[1].shell = "kiosk"
        plan = build_plan(self.layout, self.host, user_exists=lambda name: True)
        filtered = filter_plan(plan, self.state)
        self.assertNotIn("seat1", filtered.skipped_seats)
        self.assertTrue(any(action.kind == "start_unit" and action.scope == "seat1"
                            for action in filtered.actions))

    def test_mode_change_restarts_everything(self) -> None:
        state = dict(self.state, mode="lease")
        filtered = filter_plan(self.plan, state)
        self.assertNotIn("seat1", filtered.skipped_seats)

    def test_stale_units_are_stopped(self) -> None:
        state = dict(self.state, units=self.state["units"] + ["multiseat-seat9"])
        self.layout.seats[1].enabled = False
        plan = build_plan(self.layout, self.host, user_exists=lambda name: True)
        filtered = filter_plan(plan, state)
        stops = [action for action in filtered.actions if action.kind == "stop_unit"]
        self.assertTrue(any(action.data["unit"] == "multiseat-seat9" for action in stops))


class TeardownTests(unittest.TestCase):
    def test_teardown_stops_layout_and_dlm_units(self) -> None:
        plan = teardown_plan(make_layout(1), make_host())
        stop = next(action for action in plan.actions if action.kind == "stop_units")
        units = stop.data["units"]
        self.assertIn("multiseat-seat0", units)
        self.assertIn("multiseat-seat1", units)
        self.assertIn("multiseat-dlm-card0", units)
        self.assertIn("multiseat-dlm-card1", units)


class ActionTests(unittest.TestCase):
    def test_action_serialisation(self) -> None:
        action = Action(key="k", kind="attach", scope="seat1", summary="Attach",
                        data={"seat": "seat1", "path": "/dev/input/event3"})
        payload = action.to_dict()
        self.assertEqual(payload["data"]["path"], "/dev/input/event3")
        self.assertTrue(payload["privileged"])


if __name__ == "__main__":
    unittest.main()
