"""Root service so the manager works from any seat. Members of group `multiseat`
(root-equivalent!) may control it over a unix socket."""
import grp
import json
import os
import pwd
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

from . import agent
from .selfexe import command
from .model import Layout, LayoutError, system_layout_path

SOCKET = Path("/run/multiseatd/agent.sock")
VERBS = {"apply", "preview", "teardown", "save-layout", "takeover", "confirm", "revert"}
DM = "display-manager.service"
MARKER = Path("/run/multiseat/takeover")
PENDING = Path("/run/multiseat/pending.json")
REVERT = ("systemctl stop 'multiseat-seat*' 'multiseat-dlm*'; "
          "rm -f /run/udev/rules.d/72-zz-multiseat.rules /run/multiseat/devices.json /run/multiseat/takeover /var/lib/multiseat/applied.json; "
          "udevadm control --reload-rules; udevadm trigger; "
          f"systemctl restart {DM}")


def takeover(payload):
    """Replace the desktop with managed seats."""
    check = agent.execute("preview", payload)
    if not check["ok"]:
        return check
    MARKER.parent.mkdir(parents=True, exist_ok=True)
    MARKER.touch()
    subprocess.run(["systemctl", "stop", DM], check=False)
    return agent.execute("apply", payload)


def restore(layout):
    layout.seat("seat0").managed = False
    layout.mode = "auto"
    data = {"layout": layout.to_dict()}
    result = agent.execute("teardown", data)
    agent.execute("save-layout", data)
    MARKER.unlink(missing_ok=True)
    subprocess.run(["systemctl", "restart", DM], check=False)
    return result


def _do(verb, payload):
    """Apply a layout, choosing between normal, takeover and back-to-desktop."""
    layout = Layout.from_dict(payload["layout"])
    extra = any(seat.id != "seat0" for seat in layout.enabled_seats())
    if verb == "teardown" or (MARKER.exists() and not extra):
        return restore(layout)
    if MARKER.exists() and not layout.seat("seat0").managed:
        # sharing moved off your GPU: bring the desktop back, then start the rest
        agent.execute("teardown", payload)
        MARKER.unlink(missing_ok=True)
        subprocess.run(["systemctl", "restart", DM], check=False)
    if layout.seat("seat0").managed and not MARKER.exists():
        result = takeover(payload)
    else:
        result = agent.execute("apply", payload)
    if result["ok"]:
        agent.execute("save-layout", payload)  # every seat sees the same layout
    return result


def _previous(new):
    try:
        return Layout.load(system_layout_path())
    except LayoutError:
        seat0 = Layout.from_dict(new).seat("seat0")
        layout = Layout.new(seat0.account_name)
        return layout


def _risky(check, old, new):
    """Would this restart a seat, or move a keyboard/mouse away from someone?"""
    units = any(a["kind"] in ("start_unit", "stop_unit")
                and str(a["data"].get("unit", "")).startswith("multiseat-seat")
                for a in check["plan"]["actions"])
    before = {d.id: d.seat_id for d in old.devices}
    moved = any(d.category == "input" and before.get(d.id, "seat0") != d.seat_id
                for d in Layout.from_dict(new).devices)
    return units or moved


def _arm(previous, seconds):
    PENDING.parent.mkdir(parents=True, exist_ok=True)
    PENDING.write_text(json.dumps({"deadline": time.time() + seconds, "previous": previous.to_dict()}))
    PENDING.chmod(0o644)
    _disarm()
    root = Path(__file__).resolve().parent.parent
    subprocess.run(["systemd-run", "--unit=multiseatd-revert", "--collect", f"--on-active={seconds}",
                    "/bin/sh", "-c", f"PYTHONPATH={root} {shlex.join(command('multiseat.daemon', 'revert'))} || ({REVERT})"],
                   check=True)


def _disarm():
    subprocess.run(["systemctl", "stop", "multiseatd-revert.timer"], check=False)


def _prompt(layout):
    """Open the keep/revert window on the replaced desktop."""
    subprocess.run(["systemd-run", "--collect", f"--setenv=PYTHONPATH={Path(__file__).resolve().parent.parent}", f"--uid={layout.seat('seat0').account_name}",
                    "--property=PAMName=login", "--property=Restart=on-failure", "--property=RestartSec=3",
                    "--setenv=XDG_SEAT=seat0", "--setenv=WAYLAND_DISPLAY=wayland-0",
                    *command("multiseat.gui.app", "--confirm-only")], check=False)


def revert():
    try:
        pending = json.loads(PENDING.read_text())
    except (OSError, ValueError):
        return agent._result(False, errors=["nothing to revert"])
    PENDING.unlink()
    return _do("apply", {"layout": pending["previous"]})


def handle(verb, payload):
    if verb not in VERBS:
        return agent._result(False, errors=["unsupported request"])
    if verb == "confirm":
        _disarm()
        PENDING.unlink(missing_ok=True)
        return agent._result(True, log=["changes kept"])
    if verb == "revert":
        _disarm()
        return revert()
    if verb not in ("apply", "takeover"):
        return _do(verb, payload) if verb == "teardown" else agent.execute(verb, payload)

    new = payload["layout"]
    layout = Layout.from_dict(new)
    if not any(seat.id != "seat0" for seat in layout.enabled_seats()):
        _disarm()  # going back to normal needs no confirmation
        PENDING.unlink(missing_ok=True)
        return _do("apply", payload)
    check = agent.execute("preview", payload)
    if not check["ok"]:
        return check
    previous = _previous(new)
    if PENDING.exists():  # keep the last layout the user actually confirmed
        previous = Layout.from_dict(json.loads(PENDING.read_text())["previous"])
    if not (PENDING.exists() or _risky(check, previous, new)):
        return _do("apply", payload)
    replacing = layout.seat("seat0").managed and not MARKER.exists()
    _arm(previous, 120 if replacing else 60)
    try:
        result = _do("apply", payload)
    except Exception:
        revert()
        raise
    if not result["ok"]:
        revert()
    elif replacing:
        _prompt(layout)
    return result


def allowed(uid):
    if uid == 0:
        return True
    user = pwd.getpwuid(uid)
    group = grp.getgrnam("multiseat")
    return group.gr_gid in os.getgrouplist(user.pw_name, user.pw_gid)


def serve():
    SOCKET.parent.mkdir(parents=True, exist_ok=True)
    SOCKET.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(SOCKET))
        shutil.chown(SOCKET, group="multiseat")
        SOCKET.chmod(0o660)
        server.listen()
        while True:
            conn, _ = server.accept()
            with conn:
                try:
                    conn.settimeout(10)
                    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                    if not allowed(struct.unpack("3i", creds)[1]):
                        raise PermissionError("not in group multiseat")
                    request = json.loads(conn.makefile().readline())
                    reply = handle(request["verb"], request.get("payload") or {})
                except Exception as error:
                    reply = agent._result(False, errors=[str(error)])
                try:
                    conn.sendall(json.dumps(reply).encode() + b"\n")
                except OSError:
                    pass  # the caller's desktop may have just been replaced


if __name__ == "__main__":
    if sys.argv[1:] == ["revert"]:
        sys.exit(0 if revert()["ok"] else 1)
    serve()
