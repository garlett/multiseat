"""Tests for command rendering, the executor and applied state."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from multiseat.backend import (
    AppliedState,
    Executor,
    action_commands,
    render_commands,
)
from multiseat.host import Card, Host
from multiseat.model import Issue
from multiseat.planner import Action, Plan, SeatPlan


def make_host(*, escalation: str = "pkexec", is_root: bool = False) -> Host:
    return Host(
        distro_id="arch",
        package_manager="pacman",
        has_systemd=True,
        has_logind=True,
        tools={"pkexec": "/usr/bin/pkexec", "systemctl": "/usr/bin/systemctl"},
        cards=[Card(
            node="card0", devnode="/dev/dri/card0", driver="i915",
            sysfs="/sys/devices/pci0000:00/0000:00:02.0",
            drm_sysfs="/sys/class/drm/card0",
            connectors=("card0-DP-1",), connected=("card0-DP-1",),
        )],
        escalation=escalation,
        is_root=is_root,
    )


def start_action(unit: str = "multiseat-seat1") -> Action:
    return Action(
        key=f"unit:{unit}",
        kind="start_unit",
        scope="seat1",
        summary=f"Start weston for {unit}",
        data={
            "unit": unit,
            "argv": ["weston", "--seat=seat1", "--drm-device=card0"],
            "user": "guest",
            "env": {"XDG_SEAT": "seat1"},
            "restart": "always",
            "part_of": unit,
        },
    )


def seat_plan(unit: str = "multiseat-seat1", signature: str = "abc") -> SeatPlan:
    return SeatPlan(
        seat_id="seat1", name="Seat 1", account="guest", account_mode="temporary_guest",
        compositor="weston", shell="desktop", managed=True, card="card0",
        connectors=["card0-DP-1"], devices={"monitor": [], "input": [], "audio": []},
        argv=["weston"], env={"XDG_SEAT": "seat1"}, apps=[], unit=unit, home="/run/x",
        signature=signature,
    )


class CommandTests(unittest.TestCase):
    def test_systemd_run_builds_a_transient_unit(self) -> None:
        argv = action_commands(start_action(), make_host())[0]
        self.assertEqual(argv[0], "systemd-run")
        self.assertIn("--unit=multiseat-seat1", argv)
        self.assertIn("--uid=guest", argv)
        self.assertIn("--property=PAMName=login", argv)
        self.assertIn("--property=Restart=always", argv)
        self.assertIn("--property=PartOf=multiseat-seat1", argv)
        self.assertIn("--setenv=XDG_SEAT=seat1", argv)
        self.assertEqual(argv[-3:], ["weston", "--seat=seat1", "--drm-device=card0"])
        self.assertEqual(argv[-4], "--")

    def test_root_seat_does_not_use_uid(self) -> None:
        action = start_action()
        action.data["user"] = "root"
        argv = action_commands(action, make_host())[0]
        self.assertFalse(any(part.startswith("--uid=") for part in argv))
        self.assertFalse(any(part.startswith("--property=PAMName") for part in argv))

    def test_attach_uses_loginctl(self) -> None:
        action = Action("k", "attach", "seat1", "attach",
                        {"seat": "seat1", "path": "/sys/class/drm/card0"})
        self.assertEqual(
            action_commands(action, make_host()),
            [["loginctl", "attach", "seat1", "/sys/class/drm/card0"]],
        )

    def test_udev_reload_runs_two_commands(self) -> None:
        action = Action("k", "reload_udev", "host", "reload")
        commands = action_commands(action, make_host())
        self.assertEqual(commands[0], ["udevadm", "control", "--reload-rules"])
        self.assertIn("--subsystem-match=input", commands[1])

    def test_ensure_user_creates_home_without_group_assumption(self) -> None:
        action = Action("k", "ensure_user", "seat1", "user",
                        {"user": "guest", "home": "/run/guest", "temporary": True})
        commands = action_commands(action, make_host())
        self.assertIn("useradd", commands[0][0])
        self.assertNotIn("-g", commands[1])
        self.assertEqual(commands[1][:4], ["install", "-d", "-m", "0700"])
        self.assertEqual(commands[2][0], "chown")

    def test_stop_unit_is_idempotent(self) -> None:
        action = Action("k", "stop_unit", "seat1", "stop", {"unit": "multiseat-seat1"})
        self.assertEqual(action_commands(action, make_host()), [
            ["systemctl", "stop", "multiseat-seat1"],
            ["systemctl", "reset-failed", "multiseat-seat1"],
        ])

    def test_render_commands_are_quoted_and_prefixed(self) -> None:
        plan = Plan(mode="per_card", actions=[
            start_action(),
            Action("f", "write_file", "host", "write", {
                "path": "/etc/multiseat/x.rules", "content": "A=\"1\"\n", "mode": 0o644,
            }),
        ])
        lines = render_commands(plan, make_host())
        text = "\n".join(lines)
        self.assertIn("pkexec systemd-run", text)
        self.assertIn("tee /etc/multiseat/x.rules", text)
        self.assertIn("MULTISEAT_EOF", text)
        self.assertIn("chmod 0644", text)

    def test_render_commands_as_root_has_no_prefix(self) -> None:
        plan = Plan(mode="per_card", actions=[start_action()])
        lines = render_commands(plan, make_host(is_root=True, escalation=None))
        self.assertTrue(any(line.startswith("systemd-run") for line in lines))


class ExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.calls: list[list[str]] = []
        self._old_cache = os.environ.get("XDG_CACHE_HOME")
        os.environ["XDG_CACHE_HOME"] = str(self.root / "cache")

    def tearDown(self) -> None:
        if self._old_cache is None:
            os.environ.pop("XDG_CACHE_HOME", None)
        else:
            os.environ["XDG_CACHE_HOME"] = self._old_cache
        self.temporary.cleanup()

    def state_path(self) -> Path:
        return self.root / "state.json"

    def runner(self, returncode: int = 0):
        def run(argv: list[str]):
            self.calls.append(list(argv))
            return SimpleNamespace(returncode=returncode, stdout="", stderr="")

        return run

    def test_dry_run_writes_nothing(self) -> None:
        target = self.root / "rules"
        action = Action("f", "write_file", "host", "write",
                        {"path": str(target), "content": "x", "mode": 0o644})
        result = Executor(make_host(), dry_run=True).apply(Plan(mode="per_card", actions=[action]))
        self.assertTrue(result.ok)
        self.assertFalse(target.exists())
        self.assertTrue(any("[dry-run]" in line for line in result.log))
        self.assertEqual(self.calls, [])

    def test_write_file_is_idempotent(self) -> None:
        target = self.root / "nested" / "rules"
        action = Action("f", "write_file", "host", "write",
                        {"path": str(target), "content": "A=1\n", "mode": 0o640},
                        privileged=False)
        plan = Plan(mode="per_card", actions=[action])
        executor = Executor(make_host(), runner=self.runner(), state_path=self.state_path())
        result = executor.apply(plan)
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(target.read_text(), "A=1\n")
        self.assertEqual(oct(target.stat().st_mode & 0o777), "0o640")
        self.assertEqual(len(result.log), 1)

        second = Executor(make_host(), runner=self.runner(), state_path=self.state_path()).apply(plan)
        self.assertTrue(second.ok)
        self.assertEqual(second.log, [])

    def test_failed_command_is_reported_and_apply_continues(self) -> None:
        ok_action = Action("a", "reset_failed", "host", "reset", {"prefix": "multiseat"},
                           privileged=False)
        failing = Action("b", "ensure_user", "seat1", "user", {
            "user": "multiseat-test-user-that-does-not-exist",
            "home": str(self.root / "home"),
            "temporary": True,
        }, privileged=False)
        result = Executor(make_host(), runner=self.runner(returncode=2),
                          state_path=self.state_path()).apply(
            Plan(mode="teardown", actions=[ok_action, failing])
        )
        self.assertFalse(result.ok)
        self.assertTrue(any("exited 2" in error for error in result.errors))

    @unittest.skipIf(os.geteuid() == 0, "root can apply without escalation")
    def test_privileged_actions_need_root(self) -> None:
        executor = Executor(make_host(), runner=self.runner())
        with self.assertRaises(PermissionError):
            executor.apply(Plan(mode="per_card", actions=[start_action()]))

    def test_plan_errors_prevent_execution(self) -> None:
        plan = Plan(mode="per_card", actions=[start_action()])
        plan.issues = [Issue("error", "bad")]
        result = Executor(make_host(), dry_run=True).apply(plan)
        self.assertFalse(result.ok)
        self.assertIn("bad", result.errors[0])
        self.assertEqual(self.calls, [])

    def test_state_is_written_after_success(self) -> None:
        state_path = self.state_path()
        plan = Plan(mode="per_card", seats={"seat1": seat_plan()}, actions=[])
        executor = Executor(make_host(), runner=self.runner(), state_path=state_path)
        result = executor.apply(plan)
        self.assertTrue(result.ok)
        payload = json.loads(state_path.read_text())
        self.assertEqual(payload["mode"], "per_card")
        self.assertEqual(payload["units"], [])

    def test_wait_path_times_out(self) -> None:
        action = Action("w", "wait_path", "seat1", "wait",
                        {"path": str(self.root / "missing"), "timeout": 0.05},
                        privileged=False)
        result = Executor(make_host(), sleep=lambda _s: None,
                          state_path=self.state_path()).apply(
            Plan(mode="lease", actions=[action])
        )
        self.assertFalse(result.ok)
        self.assertTrue(any("timed out" in error for error in result.errors))

    def test_failed_lease_wait_blocks_only_its_seat_compositor(self) -> None:
        missing = Action(
            "wait:seat1", "wait_path", "seat1", "wait for seat1 lease",
            {"path": str(self.root / "missing"), "timeout": 0.01}, privileged=False,
        )
        seat1 = Action(
            "unit:multiseat-seat1", "start_unit", "seat1", "Start weston for multiseat-seat1",
            {"unit": "multiseat-seat1", "argv": ["weston", "--seat=seat1"],
             "user": "guest", "env": {"XDG_SEAT": "seat1"}, "restart": "always",
             "part_of": "multiseat-seat1"}, privileged=False,
        )
        seat2 = Action(
            "unit:multiseat-seat2", "start_unit", "seat2", "Start weston for multiseat-seat2",
            {"unit": "multiseat-seat2", "argv": ["weston", "--seat=seat2"],
             "user": "guest", "env": {"XDG_SEAT": "seat2"}, "restart": "always",
             "part_of": "multiseat-seat2"}, privileged=False,
        )
        executor = Executor(
            make_host(), runner=self.runner(), sleep=lambda _s: None,
            state_path=self.state_path(),
        )

        result = executor.apply(Plan(mode="lease", actions=[missing, seat1, seat2]))

        self.assertFalse(result.ok)
        starts = [call for call in self.calls if call[0] == "systemd-run"]
        self.assertEqual(len(starts), 1)
        self.assertIn("--unit=multiseat-seat2", starts[0])
        self.assertTrue(any("skipped Start weston for multiseat-seat1" in line for line in result.log))

    def test_tolerated_command_failure_is_skipped_not_successful(self) -> None:
        executor = Executor(make_host(), runner=self.runner(returncode=2))
        succeeded = executor._run(["systemctl", "reset-failed", "multiseat-*"], tolerate=True)
        self.assertFalse(succeeded)
        self.assertTrue(executor.result.ok)
        self.assertTrue(any("skipped" in line and "exited 2" in line
                            for line in executor.result.log))

    def test_stray_unit_cleanup_runner_exception_is_nonfatal(self) -> None:
        def fail(argv: list[str]):
            raise OSError("systemctl unavailable")

        executor = Executor(make_host(), runner=fail)
        executor._stop_stray_units("multiseat")
        self.assertTrue(executor.result.ok)
        self.assertTrue(any("skipped stray-unit cleanup" in line and "systemctl unavailable" in line
                            for line in executor.result.log))

    def test_stray_unit_cleanup_nonzero_exit_is_nonfatal(self) -> None:
        executor = Executor(make_host(), runner=lambda argv: SimpleNamespace(
            returncode=1, stdout="", stderr="permission denied"))
        executor._stop_stray_units("multiseat")
        self.assertTrue(executor.result.ok)
        self.assertTrue(any("exited 1" in line and "permission denied" in line
                            for line in executor.result.log))

    def test_stray_unit_cleanup_only_stops_matching_units(self) -> None:
        stopped: list[list[str]] = []

        def run(argv: list[str]):
            if argv[1:2] == ["list-units"]:
                return SimpleNamespace(returncode=0,
                                       stdout="multiseat-seat1.service loaded active running x\\n"
                                              "multiseat.service loaded active running x\\n"
                                              "other-seat.service loaded active running x\\n",
                                       stderr="")
            stopped.append(argv)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        executor = Executor(make_host(), runner=run)
        executor._stop_stray_units("multiseat")
        self.assertEqual(stopped, [["systemctl", "stop", "multiseat-seat1.service"]])

    def test_unknown_action_is_skipped_with_a_note(self) -> None:
        result = Executor(make_host(), dry_run=True).apply(
            Plan(mode="x", actions=[Action("u", "mystery", "host", "?", {}, privileged=False)])
        )
        self.assertTrue(result.ok)
        self.assertTrue(any("unknown action" in line for line in result.log))


class AppliedStateTests(unittest.TestCase):
    def test_load_handles_missing_or_broken_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            self.assertEqual(AppliedState.load(path).seats, {})
            path.write_text("not json")
            self.assertEqual(AppliedState.load(path).seats, {})
            path.write_text(json.dumps({"mode": "lease", "seats": {"seat1": {"unit": "x"}},
                                        "units": ["x"]}))
            state = AppliedState.load(path)
            self.assertEqual(state.mode, "lease")
            self.assertEqual(state.units, ["x"])

    def test_roundtrip(self) -> None:
        state = AppliedState(mode="per_card", seats={"seat1": {"unit": "u"}}, units=["u"])
        self.assertEqual(AppliedState.from_dict(state.to_dict()).to_dict(), state.to_dict())


if __name__ == "__main__":
    unittest.main()
