"""Per-seat runtime upkeep: throwaway accounts, audio, live restarts."""
import pwd
import shutil
import subprocess
from pathlib import Path

GUESTS = "/run/multiseat/guests/"
CONF = ".config/wireplumber/wireplumber.conf.d/90-multiseat.conf"


def _run(*argv, **kw):
    return subprocess.run(argv, check=False, capture_output=True, text=True, **kw)


def remove_guests(keep=()):
    """Delete throwaway accounts no seat uses. Only homes under GUESTS qualify."""
    log = []
    for user in pwd.getpwall():
        if user.pw_uid == 0 or not user.pw_dir.startswith(GUESTS) or user.pw_name in keep:
            continue
        _run("loginctl", "terminate-user", user.pw_name)
        if _run("userdel", "-f", user.pw_name).returncode == 0:
            shutil.rmtree(user.pw_dir, ignore_errors=True)
            log.append(f"deleted throwaway account {user.pw_name}")
    return log


def audio(layout, plan=None):
    """BlueZ audio can only have one owning user reliably, so only that seat's
    WirePlumber runs the Bluetooth monitor. With everything on seat0: no files."""
    owner = next((d.seat_id for d in layout.devices
                  if d.id.startswith("bt:") and d.seat_id != "seat0"), "seat0") if plan else "seat0"
    seats = plan.seats if plan else {}
    users = {p.account: sid for sid, p in seats.items() if p.account}
    seat0 = layout.seat("seat0")
    if seat0 and seat0.account_name:
        users.setdefault(seat0.account_name, "seat0")
    log = []
    for name, seat_id in users.items():
        try:
            pwd.getpwnam(name)
        except KeyError:
            continue
        if owner == "seat0":
            text = ""
        else:
            value = ("monitor.bluez = required\n    monitor.bluez.seat-monitoring = disabled"
                     if seat_id == owner else "monitor.bluez = disabled")
            text = f"wireplumber.profiles = {{\n  main = {{\n    {value}\n  }}\n}}\n"
        # written as the user, so a symlink in their home cannot trick root
        script = (f'f="$HOME/{CONF}"; new=$(cat); old=$(cat "$f" 2>/dev/null); '
                  '[ "$new" = "$old" ] && exit 3; '
                  'if [ -z "$new" ]; then rm -f "$f"; else mkdir -p "${f%/*}" && printf "%s\\n" "$new" >"$f"; fi')
        changed = _run("runuser", "-u", name, "--", "sh", "-c", script, input=text).returncode == 0
        unit = ("systemctl", "--user", "-M", f"{name}@")
        if seat_id != "seat0":
            _run(*unit, "start", "pipewire.socket", "pipewire-pulse.socket", "wireplumber.service")
        if changed:
            _run(*unit, "restart", "wireplumber.service")
            log.append(f"updated audio for {name}")
    return log


def keep_running(plan, filtered):
    """Restart drm-lease-manager (and so its seats) only if its leases changed."""
    configs = {a.data["path"]: a.data["content"] for a in plan.actions if a.kind == "write_file"}
    for action in plan.actions:
        if action.kind != "start_unit" or not action.data["unit"].startswith("multiseat-dlm-"):
            continue
        path = Path(action.data["argv"][2])
        same = (path.is_file() and path.read_text() == configs.get(str(path))
                and _run("systemctl", "is-active", "--quiet", action.data["unit"]).returncode == 0)
        if not same:  # leases changed: everything on the card must reconnect
            filtered.actions = plan.actions + [
                a for a in filtered.actions if a.kind == "stop_unit" and not a.data.get("restart")]
            return filtered
        filtered.actions = [a for a in filtered.actions if a.data.get("unit") != action.data["unit"]]
    return filtered
