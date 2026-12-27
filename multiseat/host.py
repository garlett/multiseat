"""Host probing: distribution, init system, audio stack, compositors and GPUs.

The goal is that everything the backend needs to know about the machine is
detected here, once, behind a small dataclass. Nothing in this module requires
root, so the unprivileged GUI can use it for diagnostics.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .model import Issue

DRM_ROOT = Path("/sys/class/drm")
OS_RELEASE = Path("/etc/os-release")

COMPOSITOR_ORDER = ("labwc", "sway", "weston", "cage")

#: Package names per package manager. Keys are logical names, values map a
#: package manager to the package(s) that provide the feature.
PACKAGES: dict[str, dict[str, list[str]]] = {
    "weston": {
        "pacman": ["weston"],
        "apt": ["weston"],
        "dnf": ["weston"],
        "zypper": ["weston"],
        "apk": ["weston"],
        "xbps": ["weston"],
        "emerge": ["dev-libs/weston"],
    },
    "labwc": {
        "pacman": ["labwc"],
        "apt": ["labwc"],
        "dnf": ["labwc"],
        "zypper": ["labwc"],
        "apk": ["labwc"],
        "xbps": ["labwc"],
        "emerge": ["gui-wm/labwc"],
    },
    "sway": {
        "pacman": ["sway"],
        "apt": ["sway"],
        "dnf": ["sway"],
        "zypper": ["sway"],
        "apk": ["sway"],
        "xbps": ["sway"],
        "emerge": ["gui-wm/sway"],
    },
    "cage": {
        "pacman": ["cage"],
        "apt": ["cage"],
        "dnf": ["cage"],
        "zypper": ["cage"],
        "apk": ["cage"],
        "xbps": ["cage"],
        "emerge": ["gui-wm/cage"],
    },
    "xwayland": {
        "pacman": ["xorg-xwayland"],
        "apt": ["xwayland"],
        "dnf": ["xorg-x11-server-Xwayland"],
        "zypper": ["xwayland"],
        "apk": ["xwayland"],
        "xbps": ["xwayland"],
        "emerge": ["x11-base/xwayland"],
    },
}

PACKAGE_MANAGERS = ("pacman", "apt", "dnf", "zypper", "apk", "xbps-install", "emerge")
PACKAGE_MANAGER_KEYS = {
    "pacman": "pacman",
    "apt": "apt",
    "dnf": "dnf",
    "zypper": "zypper",
    "apk": "apk",
    "xbps-install": "xbps",
    "emerge": "emerge",
}
INSTALL_COMMANDS = {
    "pacman": "pacman -S --needed {packages}",
    "apt": "apt install {packages}",
    "dnf": "dnf install {packages}",
    "zypper": "zypper install {packages}",
    "apk": "apk add {packages}",
    "xbps": "xbps-install -S {packages}",
    "emerge": "emerge --ask=n {packages}",
}

DRM_LEASE_BUILD_HINT = (
    "Build drm-lease-manager from source: "
    "git clone https://gerrit.automotivelinux.org/gerrit/src/drm-lease-manager && "
    "meson setup build && ninja -C build && ninja -C build install"
)
WLR_LEASE_BUILD_HINT = (
    "A lease-capable wlroots compositor is required. This repository ships a "
    "wlroots patch (multiseat.patch); ./multiseat.sh -b 2 builds it on Arch."
)

RUNNERS: dict[int, str] = {}

_PRIVILEGE = {"pkexec": "pkexec", "sudo": "sudo"}


@dataclass(frozen=True)
class Card:
    """One DRM card (`/dev/dri/cardN`) and its connectors."""

    node: str                 # card0
    devnode: str              # /dev/dri/card0
    driver: str
    sysfs: str                # /sys/devices/pci.../0000:01:00.0
    drm_sysfs: str            # /sys/class/drm/card0
    boot_vga: bool = False
    connectors: tuple[str, ...] = ()
    connected: tuple[str, ...] = ()

    @property
    def lease_names(self) -> tuple[str, ...]:
        return self.connected

    def has_connector(self, connector: str) -> bool:
        return connector in self.connected


@dataclass
class Host:
    distro_id: str = ""
    distro_like: tuple[str, ...] = ()
    pretty_name: str = ""
    package_manager: str | None = None
    has_systemd: bool = False
    has_logind: bool = False
    audio_server: str = "none"
    tools: dict[str, str | None] = field(default_factory=dict)
    lease_capable: dict[str, bool] = field(default_factory=dict)
    cards: list[Card] = field(default_factory=list)
    lease_manager: str | None = None
    lease_dir: Path = Path("/var/run/drm-lease-manager")
    is_root: bool = False
    is_linux: bool = True
    user: str = ""
    desktop: str = ""
    escalation: str | None = None

    # ------------------------------------------------------------- properties
    @property
    def compositors(self) -> list[str]:
        return [name for name in COMPOSITOR_ORDER if self.tools.get(name)]

    def lease_compositors(self) -> list[str]:
        return [name for name in COMPOSITOR_ORDER if self.lease_capable.get(name)]

    def lease_ready(self) -> bool:
        return bool(self.lease_manager) and bool(self.lease_compositors())

    def per_card_ready(self) -> bool:
        return bool(self.compositors)

    @property
    def family(self) -> str:
        """Coarse distribution family used for package hints."""
        candidates = (self.distro_id, *self.distro_like)
        for name in candidates:
            name = name.casefold()
            if name in {"arch", "manjaro", "endeavouros", "cachyos", "garuda"}:
                return "arch"
            if name in {"debian", "ubuntu", "linuxmint", "pop", "raspbian", "kali"}:
                return "debian"
            if name in {"fedora", "rhel", "centos", "rocky", "almalinux", "nobara"}:
                return "fedora"
            if name in {"opensuse", "opensuse-tumbleweed", "opensuse-leap", "sles"}:
                return "suse"
            if name in {"alpine"}:
                return "alpine"
            if name in {"void"}:
                return "void"
            if name in {"gentoo"}:
                return "gentoo"
        return "generic"

    def cards_with_outputs(self) -> list[Card]:
        return [card for card in self.cards if card.connected]

    def card(self, node: str) -> Card | None:
        for card in self.cards:
            if card.node == node:
                return card
        return None

    # --------------------------------------------------------------- packages
    def install_command(self, logical_names: Iterable[str]) -> str | None:
        if not self.package_manager:
            return None
        key = PACKAGE_MANAGER_KEYS.get(self.package_manager, self.package_manager)
        template = INSTALL_COMMANDS.get(key)
        if not template:
            return None
        packages: list[str] = []
        for name in logical_names:
            mapped = PACKAGES.get(name, {}).get(key)
            if mapped:
                packages.extend(mapped)
        if not packages:
            return None
        prefix = "" if self.is_root else f"{self.escalation or 'sudo'} "
        return f"{prefix}{template.format(packages=' '.join(dict.fromkeys(packages)))}"

    # ------------------------------------------------------------ diagnostics
    def checks(self, seats: int = 0) -> list[Issue]:
        issues: list[Issue] = []
        if not self.is_linux:
            issues.append(Issue("error", "Multiseat requires Linux: DRM leasing and logind seats are Linux-only."))
            return issues
        if not self.has_systemd:
            issues.append(Issue("error", "systemd was not detected; the backend starts seat sessions as transient units."))
        elif not self.has_logind:
            issues.append(Issue("error", "systemd-logind was not detected; seat device attachment needs it."))

        if self.cards:
            detail = ", ".join(
                f"{card.node} ({card.driver}, {len(card.connected)}/{len(card.connectors)} outputs connected)"
                for card in self.cards
            )
            issues.append(Issue("info", f"GPUs: {detail}."))
        else:
            issues.append(Issue("error", "No DRM cards found under /sys/class/drm."))

        if not self.compositors:
            hint = self.install_command(["weston"]) or "install weston"
            issues.append(Issue("error", f"No supported compositor found. Try: {hint}"))
        else:
            issues.append(Issue("info", f"Compositors: {', '.join(self.compositors)}."))

        if self.lease_manager:
            issues.append(Issue("info", f"drm-lease-manager: {self.lease_manager}."))
        else:
            issues.append(Issue("warning", f"drm-lease-manager not found. Single-GPU seats need it. {DRM_LEASE_BUILD_HINT}"))

        if self.lease_manager and not self.lease_compositors():
            issues.append(Issue(
                "warning",
                "drm-lease-manager is installed, but no compositor reports DRM-lease support. "
                f"{WLR_LEASE_BUILD_HINT}",
            ))

        if self.audio_server == "none":
            issues.append(Issue("warning", "No PipeWire/PulseAudio detected; per-seat audio will not work."))
        else:
            issues.append(Issue("info", f"Audio: {self.audio_server}."))

        free_cards = len(self.cards)
        if seats > free_cards and not self.lease_ready():
            issues.append(Issue(
                "warning",
                f"{seats} seats need {seats} GPUs, but only {free_cards} card(s) are available and "
                "DRM leasing is not ready. Add a GPU/USB display adapter, or set up DRM lease mode.",
            ))
        if self.escalation is None and not self.is_root:
            issues.append(Issue("error", "No pkexec or sudo found; the GUI cannot apply changes."))
        return issues


def parse_os_release(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _read_cards(drm_root: Path) -> list[Card]:
    cards: list[Card] = []
    if not drm_root.is_dir():
        return cards
    for node_dir in sorted(drm_root.glob("card[0-9]*")):
        if re.fullmatch(r"card[0-9]+", node_dir.name) is None:
            continue
        device_dir = node_dir / "device"
        try:
            sysfs = str(device_dir.resolve())
        except OSError:
            sysfs = str(device_dir)
        driver = ""
        try:
            driver = Path(os.readlink(device_dir / "driver")).name
        except OSError:
            driver = ""
        try:
            drm_sysfs = str(node_dir.resolve())
        except OSError:
            drm_sysfs = str(node_dir)
        connectors: list[str] = []
        connected: list[str] = []
        prefix = f"{node_dir.name}-"
        for connector in sorted(drm_root.glob(f"{node_dir.name}-*")):
            if not connector.is_dir() or "Writeback" in connector.name:
                continue
            output = connector.name[len(prefix):]
            if not output:
                continue
            connectors.append(connector.name)
            try:
                status = (connector / "status").read_text().strip()
            except OSError:
                status = ""
            if status == "connected":
                connected.append(connector.name)
        boot_vga = False
        try:
            boot_vga = (device_dir / "boot_vga").read_text().strip() == "1"
        except OSError:
            boot_vga = False
        cards.append(Card(
            node=node_dir.name,
            devnode=f"/dev/dri/{node_dir.name}",
            driver=driver,
            sysfs=sysfs,
            drm_sysfs=drm_sysfs,
            boot_vga=boot_vga,
            connectors=tuple(connectors),
            connected=tuple(connected),
        ))
    return cards


def _probe_lease(path: str, run: Callable[[list[str]], str]) -> bool:
    if not os.path.basename(path).startswith("weston"):
        try:  # patched wlroots builds link libdlmclient
            return "libdlmclient" in run(["ldd", path])
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        return "--drm-lease" in run([path, "--help"])
    except (OSError, subprocess.SubprocessError):
        return False


def detect(
    *,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[[list[str]], str] | None = None,
    os_release_text: str | None = None,
    drm_root: Path = DRM_ROOT,
    lease_capable: dict[str, bool] | None = None,
    lease_dir: Path | None = None,
) -> Host:
    """Probe the local machine. All side effects are injectable for tests."""
    is_linux = os.uname().sysname == "Linux" if hasattr(os, "uname") else True

    if os_release_text is None:
        try:
            os_release_text = OS_RELEASE.read_text()
        except OSError:
            os_release_text = ""
    osr = parse_os_release(os_release_text)

    if run is None:
        def run_text(argv: list[str]) -> str:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)
            return (result.stdout or "") + (result.stderr or "")
        run = run_text

    tools: dict[str, str | None] = {}
    for name in ("labwc", "sway", "weston", "cage", "loginctl", "systemctl", "udevadm",
                 "pactl", "wpctl", "drm-lease-manager", "pkexec", "sudo"):
        tools[name] = which(name)

    package_manager = None
    for candidate in PACKAGE_MANAGERS:
        if which(candidate):
            package_manager = candidate
            break

    lease_capable_map = dict(lease_capable or {})
    for name in COMPOSITOR_ORDER:
        if name not in lease_capable_map and tools.get(name):
            lease_capable_map[name] = _probe_lease(tools[name] or name, run)

    if tools.get("wpctl") or which("pipewire"):
        audio_server = "pipewire"
    elif tools.get("pactl"):
        audio_server = "pulseaudio"
    else:
        audio_server = "none"

    escalation = _PRIVILEGE["pkexec"] if tools.get("pkexec") else (
        _PRIVILEGE["sudo"] if tools.get("sudo") else None
    )

    host = Host(
        distro_id=osr.get("ID", ""),
        distro_like=tuple(osr.get("ID_LIKE", "").split()),
        pretty_name=osr.get("PRETTY_NAME", "") or osr.get("NAME", ""),
        package_manager=package_manager,
        has_systemd=bool(tools.get("systemctl")),
        has_logind=bool(tools.get("loginctl")),
        audio_server=audio_server,
        tools=tools,
        lease_capable=lease_capable_map,
        cards=_read_cards(drm_root),
        lease_manager=tools.get("drm-lease-manager"),
        lease_dir=lease_dir or Path(os.environ.get("DLM_RUNTIME_PATH", "/var/run/drm-lease-manager")),
        is_root=os.geteuid() == 0,
        is_linux=is_linux,
        user=os.environ.get("USER", ""),
        desktop=os.environ.get("XDG_CURRENT_DESKTOP", ""),
        escalation=escalation,
    )
    return host
