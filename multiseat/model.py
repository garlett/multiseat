"""Layout data model: seats, devices, validation and JSON persistence.

The model is intentionally free of any system access so it can be unit tested
and reused by the GUI, the CLI and the privileged agent.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 3
SUPPORTED_SCHEMA_VERSIONS = (1, 2, 3)

ACCOUNT_MODES = ("existing_account", "persistent_guest", "temporary_guest")
COMPOSITORS = ("auto", "weston", "labwc", "sway", "cage")
SHELLS = ("desktop", "kiosk")
MODES = ("auto", "per_card", "lease")
DISPLAY_MODES = ("inherit", "per_card", "lease")

SEAT_ID_RE = re.compile(r"^seat[0-9]+$")
UNIX_NAME_RE = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")

ACCOUNT_MODE_LABELS = {
    "existing_account": "Existing account",
    "persistent_guest": "Persistent guest",
    "temporary_guest": "Temporary guest (fresh each session)",
}

MODE_LABELS = {
    "auto": "Automatic",
    "per_card": "One GPU per seat",
    "lease": "DRM lease (shared GPU)",
}

DISPLAY_MODE_LABELS = {
    "inherit": "Same as default",
    "per_card": "One GPU per seat",
    "lease": "DRM lease (shared GPU)",
}


class LayoutError(ValueError):
    """Raised when a layout file cannot be parsed or validated."""


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def cache_home() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")


def default_layout_path() -> Path:
    return config_home() / "multiseat" / "layout.json"


def cached_state_path() -> Path:
    """Unprivileged copy of the last applied state, used for previews."""
    return cache_home() / "multiseat" / "applied.json"


def system_layout_path() -> Path:
    """Layout used by the boot service."""
    return Path("/etc/multiseat/layout.json")


def system_state_path() -> Path:
    return Path("/var/lib/multiseat/applied.json")


@dataclass(frozen=True)
class Issue:
    """A validation/diagnostic message tied to a layout or to the host."""

    level: str  # "error" | "warning" | "info"
    message: str
    seat_id: str | None = None

    @property
    def is_error(self) -> bool:
        return self.level == "error"

    def __str__(self) -> str:
        prefix = f"[{self.seat_id}] " if self.seat_id else ""
        return f"{prefix}{self.message}"


@dataclass
class Seat:
    id: str
    name: str
    account_mode: str = "temporary_guest"
    account_name: str = ""
    compositor: str = "auto"
    shell: str = "desktop"
    display_mode: str = "inherit"
    managed: bool = True
    enabled: bool = True
    audio: bool = True
    apps: list[str] = field(default_factory=list)

    def is_main(self) -> bool:
        return self.id == "seat0"


@dataclass
class Device:
    id: str
    kind: str
    name: str
    path: str = ""
    seat_id: str = "seat0"
    connected: bool = True
    members: list[str] = field(default_factory=list)
    attrs: dict[str, str] = field(default_factory=dict)

    @property
    def category(self) -> str:
        return device_category(self.kind)


def device_category(kind: str) -> str:
    if "Monitor" in kind:
        return "monitor"
    if "Speaker" in kind or "Microphone" in kind:
        return "audio"
    return "input"


def kind_rank(kind: str) -> int:
    """Order monitors, input devices, then audio devices."""
    if "Monitor" in kind:
        return 0
    if "Keyboard" in kind and "Mouse" in kind:
        return 1
    if "Keyboard" in kind:
        return 2
    if "Mouse" in kind:
        return 3
    if "Speaker" in kind:
        return 4
    if "Microphone" in kind:
        return 5
    return 6


def device_sort_key(device: Device):
    """Connected devices first, then grouped by kind, then by name."""
    return (not device.connected, kind_rank(device.kind), device.name.casefold())


@dataclass
class Layout:
    seats: list[Seat] = field(default_factory=list)
    devices: list[Device] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION
    mode: str = "auto"
    auto_apply: bool = False
    share_gpu: bool | None = None  # None: only when there is a single GPU

    # ------------------------------------------------------------------ basics
    @classmethod
    def new(cls, username: str) -> "Layout":
        seat = Seat(
            id="seat0",
            name="Main desktop",
            account_mode="existing_account",
            account_name=username,
            managed=False,
        )
        return cls(seats=[seat], devices=[], auto_apply=True)

    def seat(self, seat_id: str) -> Seat | None:
        for seat in self.seats:
            if seat.id == seat_id:
                return seat
        return None

    def enabled_seats(self) -> list[Seat]:
        return [seat for seat in self.seats if seat.enabled]

    def devices_for(self, seat_id: str) -> list[Device]:
        return [device for device in self.devices if device.seat_id == seat_id]

    def next_seat_id(self) -> str:
        used = {seat.id for seat in self.seats}
        index = 1
        while f"seat{index}" in used:
            index += 1
        return f"seat{index}"

    def accounts(self) -> list[str]:
        return [seat.account_name for seat in self.enabled_seats() if seat.account_name]

    # -------------------------------------------------------------- validation
    def validate(self) -> list[Issue]:
        issues: list[Issue] = []
        if not self.seats:
            issues.append(Issue("error", "The layout has no seats."))
            return issues

        if self.mode not in MODES:
            issues.append(Issue("error", f"Unknown mode {self.mode!r}."))

        seen: set[str] = set()
        for seat in self.seats:
            if not SEAT_ID_RE.match(seat.id):
                issues.append(Issue("error", f"Seat id {seat.id!r} must look like seat0, seat1, …", seat.id))
            if seat.id in seen:
                issues.append(Issue("error", f"Duplicate seat id {seat.id!r}.", seat.id))
            seen.add(seat.id)
            if not seat.name.strip():
                issues.append(Issue("warning", "Seat has no friendly name.", seat.id))
            if seat.account_mode not in ACCOUNT_MODES:
                issues.append(Issue("error", f"Unknown account policy {seat.account_mode!r}.", seat.id))
            if seat.compositor not in COMPOSITORS:
                issues.append(Issue("error", f"Unknown compositor {seat.compositor!r}.", seat.id))
            if seat.shell not in SHELLS:
                issues.append(Issue("error", f"Unknown shell {seat.shell!r}.", seat.id))
            if seat.display_mode not in DISPLAY_MODES:
                issues.append(Issue(
                    "error", f"Unknown display mode {seat.display_mode!r}.", seat.id,
                ))
            if seat.account_mode != "temporary_guest":
                if not seat.account_name:
                    issues.append(Issue("error", "This seat needs a Linux account name.", seat.id))
                elif not UNIX_NAME_RE.match(seat.account_name):
                    issues.append(Issue("error", f"{seat.account_name!r} is not a valid Linux account name.", seat.id))
            if seat.account_mode == "temporary_guest" and seat.account_name:
                issues.append(Issue("info", "Temporary guest accounts ignore the account name.", seat.id))

        if self.seat("seat0") is None:
            issues.append(Issue("error", "The layout must keep seat0 (it is the main seat)."))

        accounts: dict[str, str] = {}
        for seat in self.enabled_seats():
            name = seat.account_name
            if not name or seat.account_mode == "temporary_guest":
                continue
            if name in accounts:
                issues.append(Issue(
                    "error",
                    f"Account {name!r} is already used by {accounts[name]}. "
                    "Every running seat needs its own account.",
                    seat.id,
                ))
            else:
                accounts[name] = seat.id

        seat_ids = {seat.id for seat in self.seats}
        for device in self.devices:
            if device.seat_id not in seat_ids:
                issues.append(Issue(
                    "error",
                    f"Device {device.name!r} is assigned to unknown seat {device.seat_id!r}.",
                ))
                continue
            seat = self.seat(device.seat_id)
            if seat is not None and not seat.enabled:
                issues.append(Issue(
                    "warning",
                    f"Device {device.name!r} belongs to disabled seat {seat.name!r}.",
                    seat.id,
                ))

        issues.extend(self._device_coverage())
        return issues

    def _device_coverage(self) -> list[Issue]:
        issues: list[Issue] = []
        for seat in self.enabled_seats():
            if not seat.managed:
                # An existing desktop session already has its own hardware.
                continue
            devices = [device for device in self.devices_for(seat.id) if device.connected]
            monitors = [device for device in devices if device.category == "monitor"]
            inputs = [device for device in devices if device.category == "input"]
            if not monitors:
                issues.append(Issue("error", "This seat has no monitor assigned.", seat.id))
            elif len(monitors) > 1:
                issues.append(Issue(
                    "info",
                    f"{len(monitors)} monitors are assigned; they must be on the same GPU.",
                    seat.id,
                ))
            if not inputs:
                issues.append(Issue(
                    "warning",
                    "This seat has no keyboard or mouse assigned; you may not be able to use it.",
                    seat.id,
                ))
            if seat.is_main() and seat.enabled and seat.account_mode != "existing_account" and seat.managed:
                issues.append(Issue(
                    "info",
                    "seat0 is managed by multiseat, so you will log in through this seat instead of your desktop.",
                    seat.id,
                ))
        return issues

    # ------------------------------------------------------------ serialisation
    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": self.mode,
            "auto_apply": self.auto_apply,
            "share_gpu": self.share_gpu,
            "seats": [asdict(seat) for seat in self.seats],
            "devices": [asdict(device) for device in self.devices],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Layout":
        if not isinstance(data, dict):
            raise LayoutError("Layout must be a JSON object.")
        version = data.get("schema_version", 1)
        if not isinstance(version, int) or version not in SUPPORTED_SCHEMA_VERSIONS:
            raise LayoutError(f"Unsupported layout schema version: {version!r}")

        seats_data = data.get("seats")
        if not isinstance(seats_data, list) or not seats_data:
            raise LayoutError("The layout needs a non-empty 'seats' list.")

        seats: list[Seat] = []
        for item in seats_data:
            if not isinstance(item, dict) or "id" not in item:
                raise LayoutError("Every seat needs an 'id'.")
            seat_id = str(item["id"])
            default_mode = "existing_account" if seat_id == "seat0" else "temporary_guest"
            seats.append(Seat(
                id=seat_id,
                name=str(item.get("name") or seat_id),
                account_mode=str(item.get("account_mode", default_mode)),
                account_name=str(item.get("account_name", "")),
                compositor=str(item.get("compositor", "auto")),
                shell=str(item.get("shell", "desktop")),
                display_mode=str(item.get("display_mode", "inherit")),
                # v1/v2 layouts described a running desktop on seat0.
                managed=bool(item.get("managed", seat_id != "seat0")),
                enabled=bool(item.get("enabled", True)),
                audio=bool(item.get("audio", True)),
                apps=[str(app) for app in item.get("apps", [])],
            ))

        devices: list[Device] = []
        for item in data.get("devices", []) or []:
            if not isinstance(item, dict) or "id" not in item:
                continue
            devices.append(Device(
                id=str(item["id"]),
                kind=str(item.get("kind", "Device")),
                name=str(item.get("name", item["id"])),
                path=str(item.get("path", "")),
                seat_id=str(item.get("seat_id", "seat0")),
                connected=bool(item.get("connected", False)),
                members=[str(member) for member in item.get("members", [])],
                attrs={str(key): str(value) for key, value in (item.get("attrs") or {}).items()},
            ))

        mode = str(data.get("mode", "auto"))
        if mode not in MODES:
            mode = "auto"
        return cls(
            seats=seats,
            devices=sorted(devices, key=device_sort_key),
            schema_version=SCHEMA_VERSION,
            mode=mode,
            share_gpu=data.get("share_gpu") if isinstance(data.get("share_gpu"), bool) else None,
            auto_apply=bool(data.get("auto_apply", False)),
        )

    @classmethod
    def load(cls, path: str | Path) -> "Layout":
        path = Path(path)
        try:
            data = json.loads(path.read_text())
        except OSError as error:
            raise LayoutError(f"Cannot read {path}: {error}") from error
        except json.JSONDecodeError as error:
            raise LayoutError(f"{path} is not valid JSON: {error}") from error
        try:
            layout = cls.from_dict(data)
        except (TypeError, ValueError) as error:
            if isinstance(error, LayoutError):
                raise
            raise LayoutError(str(error)) from error
        return layout

    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(payload)
        temporary.replace(path)

    def copy(self) -> "Layout":
        return Layout.from_dict(json.loads(json.dumps(self.to_dict())))

    def replace_devices(self, devices: Iterable[Device]) -> None:
        self.devices = sorted(devices, key=device_sort_key)


def load_or_new(path: str | Path | None = None, username: str = "") -> Layout:
    """Load a layout, falling back to a fresh one when the file is missing."""
    path = Path(path) if path else default_layout_path()
    if path.is_file():
        return Layout.load(path)
    return Layout.new(username or os.environ.get("USER") or "user")
