"""Privileged helper: validate, plan and apply a multiseat layout.

This module is the only place that needs root. It is invoked as
``multiseat-agent <verb> --stdin`` by :mod:`multiseat.escalate`.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from .backend import AppliedState, Executor, render_commands
from .host import PACKAGES, PACKAGE_MANAGER_KEYS, detect
from .model import Layout, LayoutError, system_layout_path
from .planner import build_plan, filter_plan, state_from_plan, teardown_plan
from .protocol import encode_result

UNIT_PATH = Path("/etc/systemd/system/multiseat.service")
UNIT_TEMPLATE = """[Unit]
Description=Multiseat seats
After=systemd-user-sessions.service
Conflicts=getty@tty1.service

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=PYTHONPATH={root}
ExecStart={python} -m multiseat.agent boot
ExecStop={python} -m multiseat.agent teardown

[Install]
WantedBy=multi-user.target
"""


def load_payload_layout(payload: dict[str, Any]) -> Layout:
    data = payload.get("layout")
    if isinstance(data, dict):
        return Layout.from_dict(data)
    path = payload.get("layout_path")
    if path:
        return Layout.load(path)
    raise LayoutError("No layout was provided.")


def _result(ok: bool, log: list[str] | None = None, errors: list[str] | None = None,
            state: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": ok,
        "log": log or [],
        "errors": errors or [],
        "state": state,
    }
    payload.update(extra)
    return payload


def execute(verb: str, payload: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    """Run one agent verb and return a JSON-serialisable result."""
    host = detect()

    if verb in ("install-units", "uninstall-units"):
        return _install_units(verb)
    if verb == "install-packages":
        return _install_packages(payload, host)

    if verb == "save-layout":
        if os.geteuid() != 0:
            return _result(False, errors=["Must run as root."])
        try:
            layout = load_payload_layout(payload)
        except (LayoutError, ValueError) as error:
            return _result(False, errors=[str(error)])
        target = system_layout_path()
        try:
            layout.save(target)
        except OSError as error:
            return _result(False, errors=[f"could not write {target}: {error}"])
        return _result(True, log=[f"wrote {target}"])

    if verb == "boot":
        layout_path = system_layout_path()
        try:
            layout = Layout.load(layout_path)
        except LayoutError as error:
            return _result(False, errors=[f"{error} (save a layout to {layout_path} first)"])
        payload = {"layout": layout.to_dict()}
    else:
        try:
            layout = load_payload_layout(payload)
        except (LayoutError, ValueError) as error:
            # Teardown must still work when the layout file is gone.
            if verb != "teardown":
                return _result(False, errors=[str(error)])
            layout = Layout.new(os.environ.get("USER") or "root")

    if verb == "teardown":
        plan = teardown_plan(layout, host)
    else:
        plan = build_plan(layout, host)

    if verb == "preview" or dry_run:
        filtered = filter_plan(plan, AppliedState.load().to_dict())
        from . import seats
        filtered.actions = [x for x in filtered.actions if x.kind != "attach"]
        commands = render_commands(filtered, host)
        commands += ["# runtime udev rules:", seats.rules_text(seats.assignments(layout))]
        return _result(plan.ok, log=commands, errors=[str(issue) for issue in plan.errors],
                       mode=plan.mode, summary=plan.summary(), plan=filtered.to_dict())

    if os.geteuid() != 0:
        return _result(False, errors=["The agent must run as root to change the system."])

    filtered = plan if verb in ("boot", "teardown") else filter_plan(plan, AppliedState.load().to_dict())
    executor = Executor(host, dry_run=False)
    filtered.actions = [x for x in filtered.actions if x.kind != "attach"]
    from . import session
    if verb not in ("boot", "teardown"):
        filtered = session.keep_running(plan, filtered)
    moved = []
    if filtered.ok:  # assign devices before compositors start
        from . import seats
        if verb == "teardown":
            layout.devices = []
        moved = seats.sync(layout)
    result = executor.apply(filtered)
    if result.ok and verb == "teardown":
        moved += session.audio(layout) + session.remove_guests()
    elif result.ok:
        state = AppliedState.from_dict(state_from_plan(plan))  # all units, not just restarted ones
        state.save()
        result.state = state.to_dict()
        moved += session.audio(layout, plan)
        moved += session.remove_guests({p.account for p in plan.seats.values()})
    log = [f"[{plan.mode}] {plan.summary()}"] + moved + result.log
    return _result(result.ok, log=log, errors=result.errors, state=result.state,
                   mode=plan.mode, summary=plan.summary(), skipped=filtered.skipped_seats)


def _install_packages(payload: dict[str, Any], host) -> dict[str, Any]:
    logical_names = payload.get("packages")
    if not isinstance(logical_names, list) or not logical_names:
        return _result(False, errors=["No packages were requested."])
    if any(not isinstance(name, str) or name not in PACKAGES for name in logical_names):
        return _result(False, errors=["The package request contains an unsupported feature."])
    if len(set(logical_names)) != len(logical_names):
        return _result(False, errors=["The package request contains duplicate features."])
    manager_key = PACKAGE_MANAGER_KEYS.get(host.package_manager or "")
    if manager_key is None:
        return _result(False, errors=[
            f"No supported package manager was detected on {host.pretty_name or 'this system'}."
        ])
    missing = [name for name in logical_names if manager_key not in PACKAGES[name]]
    if missing:
        return _result(False, errors=[
            f"No {host.package_manager} package mapping for: {', '.join(missing)}."
        ])
    command = host.install_command(logical_names)
    if command is None:
        return _result(False, errors=[
            f"No package mapping is available for {host.package_manager or 'this system'}."
        ])
    if os.geteuid() != 0:
        return _result(False, errors=["The agent must run as root to install packages."])
    argv = shlex.split(command)
    if argv and argv[0] in ("pkexec", "sudo"):
        argv = argv[1:]
    try:
        completed = subprocess.run(argv, check=False)
    except OSError as error:
        return _result(False, errors=[f"could not run package manager: {error}"])
    if completed.returncode:
        return _result(False, errors=[f"package manager exited with status {completed.returncode}."])
    return _result(True, log=[f"installed: {', '.join(logical_names)}"])


def _install_units(verb: str) -> dict[str, Any]:
    if verb == "uninstall-units":
        if os.geteuid() != 0:
            return _result(False, errors=["Must run as root."])
        try:
            UNIT_PATH.unlink(missing_ok=True)
        except OSError as error:
            return _result(False, errors=[str(error)])
        return _result(True, log=[f"removed {UNIT_PATH}"])

    if os.geteuid() != 0:
        return _result(False, errors=["Must run as root."])
    root = Path(__file__).resolve().parent.parent
    content = UNIT_TEMPLATE.format(root=root, python=sys.executable or "/usr/bin/python3")
    if getattr(sys, "frozen", False):
        content = content.replace("-m multiseat.agent", "agent")
    try:
        UNIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        UNIT_PATH.write_text(content)
    except OSError as error:
        return _result(False, errors=[str(error)])
    return _result(True, log=[
        f"wrote {UNIT_PATH}",
        "next: systemctl daemon-reload && systemctl enable --now multiseat.service",
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="multiseat-agent",
                                     description="Privileged multiseat helper.")
    parser.add_argument("verb", choices=[
        "apply", "preview", "teardown", "boot", "save-layout",
        "install-units", "uninstall-units", "install-packages",
    ])
    parser.add_argument("--stdin", action="store_true", help="read a JSON payload from stdin")
    parser.add_argument("--layout", help="read the layout JSON from this path")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--quiet", action="store_true", help="do not mirror logs to stderr")
    args = parser.parse_args(argv)

    payload: dict[str, Any] = {}
    if args.stdin:
        raw = sys.stdin.read().strip()
        if raw:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as error:
                result = _result(False, errors=[f"invalid JSON payload: {error}"])
                print(encode_result(result))
                return 2
    if args.layout:
        payload["layout_path"] = args.layout

    try:
        result = execute(args.verb, payload, dry_run=args.dry_run)
    except Exception as error:  # never leave the caller without a parseable answer
        result = _result(False, errors=[f"{type(error).__name__}: {error}"])

    if not args.quiet:
        for line in result.get("log") or []:
            print(line, file=sys.stderr)
        for line in result.get("errors") or []:
            print(f"error: {line}", file=sys.stderr)
    print(encode_result(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
