"""Command line interface: ``multiseat <command>``."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .backend import AppliedState, render_commands
from .discovery import discover_all
from .escalate import EscalationError, run_agent
from .host import Host, INSTALL_COMMANDS, PACKAGES, PACKAGE_MANAGER_KEYS, detect
from .model import Layout, LayoutError, default_layout_path
from .planner import Plan, build_plan, filter_plan, teardown_plan


# --------------------------------------------------------------------- helpers
def _layout(args: argparse.Namespace) -> Layout:
    path = Path(args.layout) if getattr(args, "layout", None) else default_layout_path()
    if not path.is_file():
        raise LayoutError(f"{path} does not exist; create a layout with the GUI first.")
    return Layout.load(path)


def _plan(layout: Layout, host: Host | None = None) -> Plan:
    return build_plan(layout, host or detect())


def _print_issues(issues) -> None:
    for issue in issues:
        marker = {"error": "error", "warning": "warn ", "info": "info "}.get(issue.level, "     ")
        print(f"  {marker}  {issue}")


def _confirm(question: str, *, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        print("Refusing to continue without --yes in a non-interactive session.")
        return False
    print(question)
    answer = input("Continue? [y/N] ").strip().casefold()
    return answer in ("y", "yes")


def _units_active(units: list[str]) -> dict[str, str]:
    states = {}
    for unit in units:
        try:
            completed = subprocess.run(
                ["systemctl", "is-active", unit], capture_output=True, text=True, timeout=5, check=False
            )
            states[unit] = (completed.stdout or "").strip() or "unknown"
        except (OSError, subprocess.SubprocessError):
            states[unit] = "unknown"
    return states


# -------------------------------------------------------------------- commands
def cmd_status(args: argparse.Namespace) -> int:
    host = detect()
    print(f"Host     : {host.pretty_name or 'unknown'} "
          f"(id={host.distro_id or '?'}, family={host.family}, packages={host.package_manager or 'none'})")
    print(f"System   : systemd={host.has_systemd} logind={host.has_logind} "
          f"audio={host.audio_server} root={host.is_root}")
    print(f"Mode     : per-GPU={'yes' if host.per_card_ready() else 'no'} "
          f"drm-lease={'yes' if host.lease_ready() else 'no'}")
    print(f"GPU(s)   : {len(host.cards)}")
    for card in host.cards:
        print(f"           {card.node} {card.driver or '?'} "
              f"connected={len(card.connected)}/{len(card.connectors)}"
              + (" [boot]" if card.boot_vga else ""))

    path = Path(args.layout) if getattr(args, "layout", None) else default_layout_path()
    print(f"Layout   : {path}", "exists" if path.is_file() else "missing")
    if path.is_file():
        try:
            layout = Layout.load(path)
        except LayoutError as error:
            print(f"           invalid: {error}")
            return 2
        plan = build_plan(layout, host)
        print(f"           mode={plan.mode} seats={len(layout.enabled_seats())} ok={plan.ok}")
        for seat in layout.seats:
            plan_seat = plan.seats.get(seat.id)
            detail = ""
            if plan_seat is not None:
                detail = f"{plan_seat.compositor} card={plan_seat.card or '-'} account={plan_seat.account or '-'}"
            print(f"           {seat.id:<8} {seat.name:<24} {detail}")
        state = AppliedState.load_cached()
        if state.seats:
            units = [entry.get("unit", "") for entry in state.seats.values() if entry.get("unit")]
            active = _units_active(units)
            for unit, status in active.items():
                print(f"           {unit:<28} {status}")
        if not plan.ok:
            print("Problems :")
            _print_issues(plan.errors)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    host = detect()
    layout = None
    path = Path(args.layout) if getattr(args, "layout", None) else default_layout_path()
    if path.is_file():
        try:
            layout = Layout.load(path)
        except LayoutError:
            layout = None
    seats = len(layout.enabled_seats()) if layout else 0
    checks = host.checks(seats)
    _print_issues(checks)
    for name in ("weston", "labwc", "sway", "cage"):
        if host.tools.get(name):
            lease = "lease-capable" if host.lease_capable.get(name) else "no DRM lease"
            print(f"  tool   {name}: {host.tools[name]} ({lease})")
    if host.install_command(["weston"]):
        print(f"  hint   install weston: {host.install_command(['weston'])}")
    return 0 if not any(issue.is_error for issue in checks) else 1


def cmd_discover(args: argparse.Namespace) -> int:
    devices = discover_all()
    if args.json:
        print(json.dumps([
            {
                "id": device.id, "kind": device.kind, "name": device.name,
                "path": device.path, "connected": device.connected, "attrs": device.attrs,
            }
            for device in devices
        ], indent=2, sort_keys=True))
        return 0
    for device in devices:
        print(f"{device.kind:<22} {device.name}")
        print(f"  id   : {device.id}")
        print(f"  path : {device.path}")
        for key, value in sorted(device.attrs.items()):
            if key in ("sysfs",):
                continue
            print(f"  {key:<5}: {value}")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    layout = _layout(args)
    plan = _plan(layout)
    if args.json:
        print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
        return 0 if plan.ok else 1
    print(f"Mode: {plan.mode}")
    print(f"{plan.summary()}")
    for action in plan.actions:
        print(f"  - [{action.scope}] {action.summary}")
    if plan.issues:
        print("Issues:")
        _print_issues(plan.issues)
    return 0 if plan.ok else 1


def cmd_preview(args: argparse.Namespace) -> int:
    layout = _layout(args)
    host = detect()
    plan = build_plan(layout, host)
    filtered = filter_plan(plan, AppliedState.load_cached().to_dict())
    for line in render_commands(filtered, host):
        print(line)
    if plan.issues:
        print("#")
        print("# issues:")
        for issue in plan.issues:
            print(f"#  {issue.level}: {issue}")
    return 0 if plan.ok else 1


def _apply_via_agent(verb: str, layout: Layout | None, *, yes: bool, dry_run: bool) -> int:
    payload: dict[str, Any] = {}
    if layout is not None:
        payload["layout"] = layout.to_dict()
    try:
        result = run_agent(verb, payload)
    except EscalationError as error:
        print(f"error: {error}", file=sys.stderr)
        return 3
    for line in result.log:
        print(line)
    for line in result.errors:
        print(f"error: {line}", file=sys.stderr)
    if result.used != "root":
        print(f"(applied through {result.used})")
    return 0 if result.ok else 1


def cmd_apply(args: argparse.Namespace) -> int:
    layout = _layout(args)
    host = detect()
    plan = build_plan(layout, host)
    if not plan.ok:
        print("The layout cannot be applied yet:")
        _print_issues(plan.errors)
        return 2
    if args.dry_run:
        return cmd_preview(args)
    print(f"{plan.mode}: {plan.summary()}")
    if plan.warnings:
        _print_issues(plan.warnings)
    affected = [seat for seat in plan.seats.values() if seat.managed]
    if not _confirm(
        f"This will start/restart {len(affected)} seat session(s) and attach devices with root privileges.",
        assume_yes=args.yes,
    ):
        return 1
    return _apply_via_agent("apply", layout, yes=args.yes, dry_run=False)


def cmd_teardown(args: argparse.Namespace) -> int:
    path = Path(args.layout) if getattr(args, "layout", None) else default_layout_path()
    layout = Layout.load(path) if path.is_file() else Layout.new(getpass.getuser())
    plan = teardown_plan(layout, detect())
    for action in plan.actions:
        print(f"  - {action.summary}")
    if not _confirm("Stop every multiseat seat session?", assume_yes=args.yes):
        return 1
    return _apply_via_agent("teardown", layout, yes=args.yes, dry_run=False)


def cmd_install_units(args: argparse.Namespace) -> int:
    return _apply_via_agent(args.command, None, yes=True, dry_run=False)


def cmd_install_deps(args: argparse.Namespace) -> int:
    host = detect()
    features = [args.compositor] + (["xwayland"] if args.xwayland else [])
    manager_key = PACKAGE_MANAGER_KEYS.get(host.package_manager or "")
    if manager_key is None:
        print("error: no supported package manager was detected.", file=sys.stderr)
        return 2
    missing = [name for name in features if manager_key not in PACKAGES[name]]
    if missing:
        print(
            f"error: no {host.package_manager} package mapping for: {', '.join(missing)}.",
            file=sys.stderr,
        )
        return 2
    package_names = list(dict.fromkeys(
        package for name in features for package in PACKAGES[name][manager_key]
    ))
    template = INSTALL_COMMANDS.get(manager_key)
    if not template:
        print(f"error: no install command is defined for {host.package_manager}.", file=sys.stderr)
        return 2
    package_command = template.format(packages=' '.join(dict.fromkeys(package_names)))
    command = host.install_command(features)
    if not args.dry_run and command is None:
        print("error: cannot construct an install command; check package manager and sudo/pkexec.", file=sys.stderr)
        return 2
    print(f"Distribution : {host.pretty_name or host.distro_id or 'unknown'}")
    print(f"Package tool : {host.package_manager}")
    print(f"Packages     : {' '.join(package_names)}")
    if args.dry_run:
        print(f"Command      : {package_command}")
        if not host.is_root:
            print("Privilege    : requires root (sudo/pkexec when executed)")
    else:
        try:
            result = run_agent("install-packages", {"packages": features})
        except EscalationError as error:
            print(f"error: {error}", file=sys.stderr)
            return 3
        for line in result.log:
            print(line)
        for line in result.errors:
            print(f"error: {line}", file=sys.stderr)
        if not result.ok:
            return 1
    if args.compositor in ("labwc", "sway", "cage"):
        print("Note: the distro package is not assumed to include the multiseat DRM-lease patch.")
    print("Note: drm-lease-manager and a lease-capable compositor still require separate setup.")
    return 0


def cmd_save_system_layout(args: argparse.Namespace) -> int:
    layout = _layout(args)
    try:
        result = run_agent("save-layout", {"layout": layout.to_dict()})
    except EscalationError as error:
        print(f"error: {error}", file=sys.stderr)
        return 3
    for line in result.log:
        print(line)
    for line in result.errors:
        print(f"error: {line}", file=sys.stderr)
    return 0 if result.ok else 1


def cmd_watch(args: argparse.Namespace) -> int:
    """Re-apply the layout whenever hardware changes (run as root)."""
    from .hotplug import HotplugWatcher

    layout = _layout(args)
    host = detect()
    if os.geteuid() != 0:
        print("Run this as root (sudo multiseat watch).", file=sys.stderr)
        return 3

    from .backend import Executor
    from .planner import filter_plan

    state = AppliedState.load()
    current = build_plan(layout, host)
    if not current.ok:
        _print_issues(current.errors)
        return 2
    result = Executor(host).apply(filter_plan(current, state.to_dict()))
    print(f"initial apply: {'ok' if result.ok else 'failed'} ({len(result.log)} steps)")
    for line in result.errors:
        print(f"error: {line}", file=sys.stderr)
    state = AppliedState.from_dict(result.state) if result.state else state

    def on_change(event) -> None:
        nonlocal state
        plan = build_plan(layout, host)
        if not plan.ok:
            print(f"[{event.summary()}] layout needs attention; skipping")
            return
        filtered = filter_plan(plan, state.to_dict())
        outcome = Executor(host).apply(filtered)
        print(f"[{event.summary()}] apply {'ok' if outcome.ok else 'failed'}")
        for line in outcome.errors:
            print(f"  error: {line}", file=sys.stderr)
        if outcome.state:
            state = AppliedState.from_dict(outcome.state)

    watcher = HotplugWatcher(on_change)
    watcher.start()
    print("watching for hardware changes; Ctrl-C to stop")
    try:
        while True:
            import time

            time.sleep(1.0)
    except KeyboardInterrupt:
        watcher.stop()
    return 0


def cmd_gui(args: argparse.Namespace) -> int:
    try:
        from .gui.app import main as gui_main
    except ImportError as error:
        print(f"error: the GUI needs PyQt6 ({error}).", file=sys.stderr)
        print("Install it with: pip install PyQt6", file=sys.stderr)
        return 3
    argv = []
    if getattr(args, "layout", None):
        argv += ["--layout", args.layout]
    return gui_main(argv)


# ----------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="multiseat",
        description="Cross-distribution multiseat manager (Wayland/KMS).",
    )
    parser.add_argument("--version", action="version", version=f"multiseat {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_layout_option(target: argparse.ArgumentParser) -> None:
        target.add_argument("--layout", help=f"layout file (default: {default_layout_path()})")

    status = sub.add_parser("status", help="show host, layout and seat status")
    add_layout_option(status)
    status.set_defaults(func=cmd_status)

    doctor = sub.add_parser("doctor", help="check that this machine can host seats")
    add_layout_option(doctor)
    doctor.set_defaults(func=cmd_doctor)

    discover = sub.add_parser("discover", help="list monitors, input and audio devices")
    discover.add_argument("--json", action="store_true")
    discover.set_defaults(func=cmd_discover)

    plan = sub.add_parser("plan", help="show what would be done, without doing it")
    add_layout_option(plan)
    plan.add_argument("--json", action="store_true")
    plan.set_defaults(func=cmd_plan)

    preview = sub.add_parser("preview", help="print the commands that apply would run")
    add_layout_option(preview)
    preview.set_defaults(func=cmd_preview)

    apply = sub.add_parser("apply", help="apply the layout (starts/restarts seats)")
    add_layout_option(apply)
    apply.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    apply.add_argument("--dry-run", action="store_true", help="same as preview")
    apply.set_defaults(func=cmd_apply)

    teardown = sub.add_parser("teardown", help="stop all seat sessions")
    add_layout_option(teardown)
    teardown.add_argument("--yes", action="store_true")
    teardown.set_defaults(func=cmd_teardown)

    save_system = sub.add_parser("save-system-layout", help="copy the layout to /etc/multiseat/layout.json")
    add_layout_option(save_system)
    save_system.set_defaults(func=cmd_save_system_layout)

    install_deps = sub.add_parser("install-deps", help="install a compositor and optional Xwayland")
    install_deps.add_argument("--compositor", choices=("weston", "labwc", "sway", "cage"), required=True)
    install_deps.add_argument("--xwayland", action="store_true", help="also install Xwayland")
    install_deps.add_argument("--dry-run", action="store_true", help="show the package command without running it")
    install_deps.set_defaults(func=cmd_install_deps)

    install = sub.add_parser("install-units", help="install the boot service")
    install.set_defaults(func=cmd_install_units, command="install-units")

    uninstall = sub.add_parser("uninstall-units", help="remove the boot service")
    uninstall.set_defaults(func=cmd_install_units, command="uninstall-units")

    watch = sub.add_parser("watch", help="run as root and re-apply on hardware changes")
    add_layout_option(watch)
    watch.set_defaults(func=cmd_watch)

    gui = sub.add_parser("gui", help="open the graphical layout editor")
    add_layout_option(gui)
    gui.set_defaults(func=cmd_gui)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except LayoutError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
