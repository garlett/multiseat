"""Hardware discovery: DRM outputs, input devices and audio devices.

Everything here is a pure function of the sysfs tree (plus an injectable
``pactl`` runner), which keeps it testable without real hardware.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from .model import Device, device_category, device_sort_key

DRM_ROOT = Path("/sys/class/drm")
INPUT_ROOT = Path("/sys/class/input")
USB_ROOT = Path("/sys/bus/usb/devices")

# Keys that reliably identify a typing keyboard (Linux KEY_* codes).
TYPING_KEYS = (
    2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20,
    21, 22, 23, 24, 25, 26, 27, 28, 30, 31, 32, 33, 34, 35, 36, 37, 38,
    39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 55, 57,
    70, 71, 72, 73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 83,
)
MOUSE_BUTTON_LEFT = 272  # BTN_LEFT
MIN_TYPING_KEYS = 8


def read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return default


# --------------------------------------------------------------------- EDID
@dataclass(frozen=True)
class EdidInfo:
    """Identity extracted from a monitor's EDID blob."""

    manufacturer: str = ""
    model: str = ""
    serial: str = ""
    product_code: int = 0
    serial_number: int = 0

    def display_name(self) -> str:
        name = f"{self.manufacturer} {self.model}".strip() if self.model else self.manufacturer
        serial = self.serial
        if serial and serial.casefold() not in name.casefold():
            return f"{name} ({serial})" if name else serial
        return name

    def identity(self) -> str:
        """Stable hardware identity, independent of which port is used."""
        parts = []
        if self.manufacturer:
            parts.append(self.manufacturer)
        if self.product_code:
            parts.append(f"{self.product_code:04X}")
        serial = self.serial or (str(self.serial_number) if self.serial_number else "")
        if serial:
            parts.append(serial)
        return "-".join(parts)


def parse_edid(blob: bytes) -> EdidInfo:
    if len(blob) < 128 or blob[:8] != b"\x00\xff\xff\xff\xff\xff\xff\x00":
        return EdidInfo()

    manufacturer = ""
    code = int.from_bytes(blob[8:10], "big")
    letters = [(code >> shift) & 0x1F for shift in (10, 5, 0)]
    if all(1 <= letter <= 26 for letter in letters):
        manufacturer = "".join(chr(letter + 64) for letter in letters)

    model = ""
    serial = ""
    for offset in range(54, 126, 18):
        block = blob[offset:offset + 18]
        if len(block) < 18 or block[:3] != b"\x00\x00\x00":
            continue
        text = block[5:18].decode("ascii", errors="ignore").replace("\n", " ").strip()
        if block[3] == 0xFC and not model:
            model = text
        elif block[3] == 0xFF and not serial:
            serial = text

    return EdidInfo(
        manufacturer=manufacturer,
        model=model,
        serial=serial,
        product_code=int.from_bytes(blob[10:12], "little"),
        serial_number=int.from_bytes(blob[12:16], "little"),
    )


def read_edid(path: Path) -> EdidInfo:
    try:
        return parse_edid(path.read_bytes())
    except OSError:
        return EdidInfo()


# ------------------------------------------------------------------ monitors
def discover_monitors(drm_root: Path = DRM_ROOT) -> list[Device]:
    """Return one device per connected DRM connector."""
    found: list[Device] = []
    if not drm_root.is_dir():
        return found
    used_ids: set[str] = set()
    for connector in sorted(drm_root.glob("card[0-9]*-*")):
        name = connector.name
        if not connector.is_dir() or "Writeback" in name:
            continue
        match = re.match(r"^(card[0-9]+)-(.+)$", name)
        if not match:
            continue
        card, output = match.group(1), match.group(2)
        if read_text(connector / "status") != "connected":
            continue
        edid = read_edid(connector / "edid")
        identity = edid.identity()
        device_id = f"monitor:{identity}" if identity else f"monitor:{name}"
        if device_id in used_ids:
            # Two physically identical monitors (no unique serial): keep them
            # apart by connector so both can be assigned independently.
            device_id = f"monitor:{name}"
        used_ids.add(device_id)
        found.append(Device(
            id=device_id,
            kind="Monitor",
            name=edid.display_name() or f"Display on {output}",
            path=str(connector.resolve()),
            seat_id="seat0",
            connected=True,
            attrs={
                "card": card,
                "connector": output,
                "lease": name,  # drm-lease-manager names leases cardN-CONNECTOR
                "sysfs": str(connector.resolve()),
                "identity": identity,
            },
        ))
    return found


# -------------------------------------------------------------------- input
def bitmap_has(value: str, bit: int) -> bool:
    """Check a Linux sysfs bitmap, whose 64-bit hexadecimal words are high first."""
    try:
        words = [int(word, 16) for word in value.split()]
        word_index, offset = divmod(bit, 64)
        return word_index < len(words) and bool(words[-1 - word_index] & (1 << offset))
    except ValueError:
        return False


def input_capabilities(device_dir: Path) -> tuple[bool, bool]:
    """Classify an input device as (keyboard, mouse/pointer) from its capability bits."""
    caps = device_dir / "capabilities"
    key_bits = read_text(caps / "key")
    rel_bits = read_text(caps / "rel")
    abs_bits = read_text(caps / "abs")
    typing = sum(bitmap_has(key_bits, key) for key in TYPING_KEYS)
    keyboard = typing >= MIN_TYPING_KEYS
    mouse = (
        bitmap_has(key_bits, MOUSE_BUTTON_LEFT)
        or bitmap_has(rel_bits, 0)  # REL_X
        or bitmap_has(rel_bits, 1)  # REL_Y
        or bitmap_has(abs_bits, 0)  # ABS_X (touchpad/touchscreen)
        or bitmap_has(abs_bits, 1)  # ABS_Y
    )
    return keyboard, mouse


def usb_parent(device_path: Path) -> Path | None:
    """Walk up from an input device to the owning USB device node."""
    for candidate in (device_path, *device_path.parents):
        if (candidate / "idVendor").is_file() and (candidate / "idProduct").is_file():
            return candidate
    return None


def discover_inputs(input_root: Path = INPUT_ROOT) -> list[Device]:
    """Group kernel input interfaces into physical keyboards and pointing devices.

    A single gaming mouse often exposes several ``eventN`` nodes; multiple
    interfaces of one USB device (or one kernel ``phys`` path) are merged so a
    seat assignment applies to the whole device.
    """
    groups: dict[str, dict[str, Any]] = {}
    events = [path for path in input_root.glob("event[0-9]*")]
    events.sort(key=lambda path: int(re.search(r"\d+$", path.name).group() or 0))

    for event_dir in events:
        device_dir = event_dir / "device"
        resolved = device_dir.resolve() if device_dir.exists() else device_dir
        keyboard, mouse = input_capabilities(device_dir)
        key_bits = read_text(device_dir / "capabilities" / "key")
        gamepad = bitmap_has(key_bits, 304) or bitmap_has(key_bits, 288)
        tablet = bitmap_has(key_bits, 320)
        touch = bitmap_has(key_bits, 330) and not tablet
        extra = "Gamepad" if gamepad else "Tablet" if tablet else "Touch" if touch else ""
        uniq = read_text(device_dir / "uniq")
        if extra:
            mouse = False
        if not (keyboard or mouse or extra):
            if not (key_bits.strip("0 ") and (uniq or usb_parent(resolved))):
                continue
            extra = "Other input"

        attrs: dict[str, str] = {}
        parent = usb_parent(resolved) if resolved.exists() else None
        bluetooth = read_text(device_dir / "id" / "bustype") == "0005" and uniq
        if bluetooth:
            # phys is the *adapter's* address, so group by the device's own
            group_id = f"input:bt:{uniq}"
            label = read_text(device_dir / "name", event_dir.name)
            path = str(resolved)
            attrs["uniq"] = uniq
        elif parent is not None:
            vendor = read_text(parent / "idVendor").lower()
            product_id = read_text(parent / "idProduct").lower()
            serial = read_text(parent / "serial")
            # Serial is the most portable identity; the topology path keeps
            # "the keyboard in this port" stable when a device has no serial.
            group_id = (
                f"input:usb:{vendor}:{product_id}:{serial}" if serial
                else f"input:usb-path:{parent}"
            )
            label = read_text(parent / "product") or read_text(parent / "name")
            if not label:
                label = read_text(device_dir / "name", event_dir.name)
            manufacturer = read_text(parent / "manufacturer")
            if manufacturer and manufacturer.casefold() not in label.casefold():
                label = f"{manufacturer} {label}"
            path = str(parent)
            attrs.update({
                "vid": vendor,
                "pid": product_id,
                "serial": serial,
                "usb": str(parent),
                "usb_devnode": str(parent / "dev"),
            })
        else:
            phys = read_text(device_dir / "phys")
            phys_base = phys.split("/input", 1)[0] if phys else ""
            group_id = f"input:phys:{phys_base}" if phys_base else f"input:event:{resolved}"
            label = read_text(device_dir / "name", event_dir.name)
            path = str(resolved)
            attrs["phys"] = phys

        entry = groups.setdefault(group_id, {
            "name": label,
            "path": path,
            "keyboard": False,
            "mouse": False,
            "extra": set(),
            "members": [],
            "attrs": {},
        })
        entry["keyboard"] |= keyboard
        entry["mouse"] |= mouse
        if extra:
            entry["extra"].add(extra)
        entry["members"].append(str(event_dir.resolve()))
        entry["attrs"].update({key: value for key, value in attrs.items() if value})

    found = []
    for group_id, entry in groups.items():
        kinds = [name for name, on in (("Keyboard", entry["keyboard"]), ("Mouse", entry["mouse"])) if on]
        kinds += sorted(entry["extra"] - ({"Other input"} if kinds else set()))
        attrs = dict(entry["attrs"])
        attrs["sysfs"] = entry["path"]
        if entry["members"]:
            attrs["events"] = " ".join(entry["members"])
        found.append(Device(
            id=group_id,
            kind=" + ".join(kinds),
            name=entry["name"],
            path=entry["path"],
            seat_id="seat0",
            connected=True,
            members=list(entry["members"]),
            attrs=attrs,
        ))
    return found


# -------------------------------------------------------------------- audio
PactlRunner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _default_runner(argv: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(argv, capture_output=True, text=True, timeout=8, check=False)


def discover_audio(
    runner: PactlRunner | None = None,
    pactl: str | None = None,
) -> list[Device]:
    """Discover speakers (sinks) and microphones (sources) via ``pactl``.

    A sound card's sink and non-monitor sources are grouped into one device so
    a headset can be assigned to a seat in a single step.
    """
    binary = pactl or shutil.which("pactl")
    if not binary:
        return []
    run = runner or _default_runner

    groups: dict[str, dict[str, Any]] = {}
    for object_type, kind in (("sinks", "Speaker"), ("sources", "Microphone")):
        try:
            result = run([binary, "--format=json", "list", object_type])
        except (OSError, subprocess.SubprocessError):
            continue
        if getattr(result, "returncode", 1) != 0:
            continue
        try:
            objects = json.loads(getattr(result, "stdout", "") or "[]")
        except (json.JSONDecodeError, TypeError):
            continue
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            props = obj.get("properties") or {}
            if props.get("device.class") == "monitor":
                continue
            if str(obj.get("name", "")).endswith(".monitor"):
                continue
            group_id = props.get("device.name") or props.get("device.bus-id") or obj.get("name")
            if not group_id:
                continue
            sysfs = str(props.get("sysfs.path") or "")
            if sysfs.startswith("/devices"):
                sysfs = f"/sys{sysfs}"
            entry = groups.setdefault(str(group_id), {
                "name": (
                    props.get("device.description")
                    or props.get("device.nick")
                    or obj.get("description")
                    or str(obj.get("name"))
                ),
                "sysfs": sysfs or str(props.get("device.bus_path") or ""),
                "kinds": [],
                "card": "",
            })
            if kind not in entry["kinds"]:
                entry["kinds"].append(kind)
            card = re.search(r"/sound/card[0-9]+", sysfs)
            if card and not entry["card"]:
                entry["card"] = card.group(0).rsplit("/", 1)[-1]
            device_name = str(props.get("device.name") or group_id)
            entry.setdefault("name", device_name)

    found = []
    for group_id, entry in groups.items():
        path = str(entry["sysfs"])
        attrs = {"device_name": str(group_id), "sysfs": path}
        if entry["card"]:
            attrs["card"] = entry["card"]
        found.append(Device(
            id=f"audio:{group_id}",
            kind=" + ".join(entry["kinds"]),
            name=str(entry["name"]),
            path=path,
            seat_id="seat0",
            connected=True,
            attrs=attrs,
        ))
    return found


def discover_cameras(root: Path = Path("/sys/class/video4linux")) -> list[Device]:
    found: dict[str, Device] = {}
    for node in sorted(root.glob("video[0-9]*")):
        parent = usb_parent((node / "device").resolve())
        if parent is None:
            continue
        found[str(parent)] = Device(
            id=f"camera:{parent}", kind="Camera", name=read_text(node / "name", node.name),
            path=str(parent), attrs={"sysfs": str(parent)},
        )
    return list(found.values())


def discover_sound(root: Path = Path("/sys/class/sound")) -> list[Device]:
    """Every sound card, including ones another seat currently owns."""
    found = []
    for card in sorted(root.glob("card[0-9]*")):
        real = card.resolve()
        parent = usb_parent(real)
        kinds = [kind for suffix, kind in (("p", "Speaker"), ("c", "Microphone"))
                 if any(card.glob(f"pcm*{suffix}"))]
        if not kinds:
            continue
        label = read_text(parent / "product") if parent else ""
        serial = read_text(parent / "serial") if parent else ""
        found.append(Device(
            id=f"audio:{serial or real.parent.parent}", kind=" + ".join(kinds),
            name=label or read_text(card / "id", card.name), path=str(real),
            attrs={"sysfs": str(real)},
        ))
    return found


def discover_bluetooth_audio(runner: PactlRunner | None = None) -> list[Device]:
    run = runner or _default_runner
    if not shutil.which("bluetoothctl"):
        return []
    found = []
    try:
        for line in run(["bluetoothctl", "devices", "Paired"]).stdout.splitlines():
            parts = line.split(maxsplit=2)
            if len(parts) < 3 or parts[0] != "Device":
                continue
            info = run(["bluetoothctl", "info", parts[1]]).stdout
            if "Audio Sink" in info or "Headset" in info:
                found.append(Device(id=f"bt:{parts[1]}", kind="Bluetooth Speaker", name=parts[2]))
    except (OSError, subprocess.SubprocessError):
        pass
    return found


# ------------------------------------------------------------------ combined
def discover_all(
    drm_root: Path = DRM_ROOT,
    input_root: Path = INPUT_ROOT,
    runner: PactlRunner | None = None,
) -> list[Device]:
    devices = discover_monitors(drm_root) + discover_inputs(input_root) + discover_sound() + discover_bluetooth_audio() + discover_cameras()
    return sorted(devices, key=device_sort_key)


# --------------------------------------------------------------------- merge
def same_physical(old: Device, candidates: Iterable[Device]) -> Device | None:
    """Return the discovered device that certainly matches ``old``, if any.

    Two entries belong to the same physical device when they share an event node
    or when one sysfs path contains the other. Only devices of the same category
    are compared, so different kinds of hardware are never collapsed together.
    """
    category = device_category(old.kind)
    old_members = {member for member in old.members if member}
    old_path = Path(old.path) if old.path else None
    for device in candidates:
        if device_category(device.kind) != category:
            continue
        if old_members and old_members & {member for member in device.members if member}:
            return device
        if old_path is not None and device.path:
            new_path = Path(device.path)
            if old_path == new_path or new_path in old_path.parents or old_path in new_path.parents:
                return device
    return None


def merge_devices(known: Iterable[Device], discovered: Iterable[Device]) -> list[Device]:
    """Combine previously known devices with a fresh scan.

    Discovered devices are marked connected and inherit any seat assignment from
    a known device with the same identity. Known entries that match a discovered
    device by physical identity are collapsed into it; the rest are kept as
    disconnected so they can be reassigned or removed later.
    """
    merged: dict[str, Device] = {}
    for device in discovered:
        merged[device.id] = Device(
            id=device.id,
            kind=device.kind,
            name=device.name,
            path=device.path,
            seat_id="seat0",
            connected=True,
            members=list(device.members),
            attrs=dict(device.attrs),
        )

    for old in known:
        current = merged.get(old.id)
        if current is not None:
            if old.seat_id and current.seat_id == "seat0":
                current.seat_id = old.seat_id
            continue
        match = same_physical(old, merged.values())
        if match is not None:
            if old.seat_id and match.seat_id == "seat0":
                match.seat_id = old.seat_id
            continue
        merged[old.id] = Device(
            id=old.id,
            kind=old.kind,
            name=old.name,
            path=old.path,
            seat_id=old.seat_id or "seat0",
            connected=False,
            members=list(old.members),
            attrs=dict(old.attrs),
        )

    return sorted(merged.values(), key=device_sort_key)
