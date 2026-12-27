"""Live device-to-seat assignment through runtime udev rules."""
import json
import subprocess
from pathlib import Path

from .discovery import usb_parent

RULES = Path("/run/udev/rules.d/72-zz-multiseat.rules")
STATE = Path("/run/multiseat/devices.json")
SUBSYSTEMS = ("input", "sound", "video4linux", "hidraw")


def _q(value):
    return "".join(c for c in str(value) if c not in '"*?[]|\\\n')


def match_for(device):
    a = device.attrs
    if a.get("uniq"):  # Bluetooth: stable across reconnects
        return f'ATTRS{{uniq}}=="{_q(a["uniq"])}"'
    if a.get("vid") and a.get("serial"):
        return (f'ATTRS{{idVendor}}=="{_q(a["vid"])}", ATTRS{{idProduct}}=="{_q(a["pid"])}", '
                f'ATTRS{{serial}}=="{_q(a["serial"])}"')
    path = a.get("sysfs") or device.path
    if device.category == "audio" and path:
        parent = usb_parent(Path(path))
        if parent and (parent / "serial").is_file():  # survives replugging elsewhere
            return f'ATTRS{{serial}}=="{_q((parent / "serial").read_text().strip())}"'
    if not path.startswith("/sys/devices/"):
        return None
    return f'DEVPATH=="{_q(path[4:])}*"'


def assignments(layout):
    """{rule match: seat} for every device that belongs outside seat0."""
    active = {s.id for s in layout.enabled_seats()}
    found = {}
    for d in layout.devices:
        if d.category == "monitor" or d.seat_id == "seat0" or d.seat_id not in active:
            continue
        match = match_for(d)
        if match:
            found[match] = (d.seat_id, d.attrs.get("sysfs") or d.path)
    return found


def rules_text(found):
    lines = []
    for match, (seat, _) in sorted(found.items()):
        lines.append(f'SUBSYSTEM=="{"|".join(SUBSYSTEMS)}", {match}, TAG+="seat", ENV{{ID_SEAT}}="{seat}"')
        lines.append(f'SUBSYSTEM=="input", KERNEL=="input*", {match}, TAG+="master-of-seat"')
    return "\n".join(lines) + "\n"


def sync(layout, run=subprocess.run):
    """Write the rules, then unplug/replug (in software) only devices that moved."""
    new = assignments(layout)
    try:
        old = {k: tuple(v) for k, v in json.loads(STATE.read_text()).items()}
    except (OSError, ValueError):
        old = {}
    RULES.parent.mkdir(parents=True, exist_ok=True)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    if new:
        RULES.write_text(rules_text(new))
    else:
        RULES.unlink(missing_ok=True)
    run(["udevadm", "control", "--reload-rules"], check=False)
    moved = sorted({(new.get(k) or old[k])[1] for k in set(new) | set(old)
                    if (new.get(k) or ("seat0",))[0] != (old.get(k) or ("seat0",))[0]})
    moved = [p for p in moved if p and Path(p).exists()]
    # remove+add, because compositors ignore a mere "change" of ID_SEAT
    for action in ("remove", "add"):
        for path in moved:
            run(["udevadm", "trigger", f"--parent-match={path}", f"--action={action}",
                 *[f"--subsystem-match={s}" for s in SUBSYSTEMS]], check=False)
        run(["udevadm", "settle"], check=False)
    STATE.write_text(json.dumps(new))
    return [f"moved {p}" for p in moved]
