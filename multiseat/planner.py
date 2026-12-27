"""Turn a :class:`~multiseat.model.Layout` plus a :class:`~multiseat.host.Host`
into an ordered list of typed actions.

The planner never touches the system: it emits :class:`Action` objects that the
executor runs and the preview dialog renders. That makes the interesting logic
(driver selection, GPU allocation, lease naming, hotplug diffing) unit-testable.
"""

from __future__ import annotations

import hashlib
import json
import pwd
import shlex
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .host import Card, Host
from .model import Device, Issue, Layout, Seat

UDEV_RULE_PATH = "/etc/multiseat/71-multiseat-input-seat.rules"
UDEV_RULE_CONTENT = (
    "# Written by multiseat. Every input device may form its own seat, so\n"
    "# systemd-logind does not merge independent USB keyboards/mice together.\n"
    'SUBSYSTEM=="input", KERNEL=="input*", TAG+="seat", TAG+="master-of-seat"\n'
)

#: Preference order when a seat does not pin a compositor.
COMPOSITOR_PREFERENCE = ("weston", "labwc", "sway", "cage")

UNIT_PREFIX = "multiseat"
DLM_UNIT_PREFIX = "multiseat-dlm"


@dataclass(frozen=True)
class Action:
    key: str
    kind: str
    scope: str  # "host" or a seat id
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    privileged: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "scope": self.scope,
            "summary": self.summary,
            "data": self.data,
            "privileged": self.privileged,
        }


@dataclass
class SeatPlan:
    seat_id: str
    name: str
    account: str
    account_mode: str
    compositor: str
    shell: str
    managed: bool
    card: str
    connectors: list[str]
    devices: dict[str, list[Device]]
    argv: list[str]
    env: dict[str, str]
    apps: list[list[str]]
    unit: str
    home: str
    mode: str = ""
    signature: str = ""

    @property
    def lease(self) -> str:
        return self.env.get("DRM_LEASE", "")

    @property
    def monitor_names(self) -> list[str]:
        return [device.name for device in self.devices.get("monitor", [])]

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "name": self.name,
            "account": self.account,
            "account_mode": self.account_mode,
            "compositor": self.compositor,
            "shell": self.shell,
            "managed": self.managed,
            "card": self.card,
            "connectors": list(self.connectors),
            "argv": list(self.argv),
            "env": dict(self.env),
            "apps": [list(app) for app in self.apps],
            "unit": self.unit,
            "home": self.home,
            "mode": self.mode,
            "signature": self.signature,
            "monitors": self.monitor_names,
        }


@dataclass
class Plan:
    mode: str
    seats: dict[str, SeatPlan] = field(default_factory=dict)
    actions: list[Action] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    skipped_seats: list[str] = field(default_factory=list)

    @property
    def errors(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.level == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.level == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def units(self) -> list[str]:
        return [action.data["unit"] for action in self.actions if action.kind == "start_unit"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "ok": self.ok,
            "seats": {seat_id: plan.to_dict() for seat_id, plan in self.seats.items()},
            "actions": [action.to_dict() for action in self.actions],
            "issues": [
                {"level": issue.level, "message": issue.message, "seat_id": issue.seat_id}
                for issue in self.issues
            ],
            "skipped_seats": list(self.skipped_seats),
        }

    def summary(self) -> str:
        parts = []
        for plan in self.seats.values():
            target = plan.lease or plan.card or "no GPU"
            detail = f" ({', '.join(plan.monitor_names)})" if plan.monitor_names else ""
            mode = f" [{plan.mode.replace('_', ' ')}]" if self.mode == "mixed" and plan.mode else ""
            parts.append(f"{plan.name}: {plan.compositor}{mode} on {target}{detail}")
        label = "mixed modes" if self.mode == "mixed" else f"{self.mode} mode"
        return label + " — " + ("; ".join(parts) if parts else "no seats")


# --------------------------------------------------------------------- helpers
def _signature(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def _default_user_exists(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def seat_units(layout: Layout) -> list[str]:
    """Units that belong to this layout, used for teardown and stale cleanup."""
    units = [f"{UNIT_PREFIX}-{seat.id}" for seat in layout.seats]
    for seat in layout.seats:
        units.extend(f"{UNIT_PREFIX}-{seat.id}-app{index + 1}" for index in range(len(seat.apps)))
    return units


def choose_mode(layout: Layout, host: Host) -> str:
    if layout.mode in {"per_card", "lease"}:
        return layout.mode
    managed = [seat for seat in layout.enabled_seats() if seat.managed]
    unmanaged = [seat for seat in layout.enabled_seats() if not seat.managed]
    cards = list(host.cards)
    if unmanaged and cards:
        cards = cards[1:]  # the unmanaged desktop keeps its own card
    if len(managed) <= len(cards) and host.per_card_ready():
        return "per_card"
    if host.lease_ready():
        return "lease"
    return "per_card"


def primary_card(host: Host) -> Card | None:
    """Best guess at the card currently driving an existing desktop session."""
    with_outputs = host.cards_with_outputs()
    if with_outputs:
        # The desktop normally follows the firmware's boot VGA, even if a
        # secondary card happens to have more connectors wired up.
        return max(with_outputs, key=lambda card: (card.boot_vga, len(card.connected), card.node))
    for card in host.cards:
        if card.boot_vga:
            return card
    return host.cards[0] if host.cards else None


def effective_mode(seat: Seat, default_mode: str) -> str:
    """Resolve a seat's display mode, honouring its per-seat override."""
    if seat.display_mode in ("per_card", "lease"):
        return seat.display_mode
    return default_mode


def choose_compositor(seat: Seat, host: Host, mode: str) -> str | None:
    if seat.compositor != "auto":
        name = seat.compositor
        if not host.tools.get(name):
            return None
        if mode == "lease" and not host.lease_capable.get(name):
            return None
        return name
    for name in COMPOSITOR_PREFERENCE:
        if not host.tools.get(name):
            continue
        if mode == "lease" and not host.lease_capable.get(name):
            continue
        return name
    return None


def compositor_argv(
    compositor: str,
    mode: str,
    seat: Seat,
    card: str,
    lease: str,
) -> list[str]:
    argv = [compositor]
    if mode == "lease":
        if compositor == "weston":
            argv += [f"--drm-lease={lease}"]
        # wlroots compositors read DRM_LEASE from the environment (patch).
    else:
        if compositor == "weston":
            argv += [f"--seat={seat.id}", f"--drm-device={card}"]
    if compositor == "weston":
        argv += ["--idle-time=0"]
        if seat.shell == "kiosk":
            argv += ["--shell=kiosk"]
    return argv


def parse_apps(seat: Seat) -> list[list[str]]:
    apps = []
    for line in seat.apps:
        line = line.strip()
        if line:
            apps.append(["/bin/sh", "-c", line])
    return apps


def _seat_home(seat: Seat, account: str) -> str:
    if seat.account_mode == "temporary_guest":
        return f"/run/multiseat/guests/{account}"
    if seat.account_mode == "persistent_guest":
        return f"/var/lib/multiseat/guests/{account}"
    return ""


def _seat_account(seat: Seat) -> str:
    if seat.account_mode == "temporary_guest":
        return seat.account_name or f"{UNIT_PREFIX}-{seat.id}"
    return seat.account_name or f"guest-{seat.id}"


# ------------------------------------------------------------------ main entry
def build_plan(
    layout: Layout,
    host: Host,
    user_exists: Callable[[str], bool] | None = None,
    mode: str | None = None,
) -> Plan:
    exists = user_exists or _default_user_exists
    issues = list(layout.validate())
    plan = Plan(mode=mode or choose_mode(layout, host), issues=issues, actions=[])

    enabled = sorted(layout.enabled_seats(), key=lambda seat: seat.id)
    if not enabled:
        issues.append(Issue("error", "No enabled seats in the layout."))
        return plan

    default_mode = plan.mode
    seat_modes = {seat.id: effective_mode(seat, default_mode) for seat in enabled}
    managed_modes = {seat_modes[seat.id] for seat in enabled if seat.managed}
    if len(managed_modes) > 1:
        plan.mode = "mixed"

    if any(seat_modes[seat.id] == "lease" for seat in enabled if seat.managed) and not host.lease_manager:
        issues.append(Issue(
            "error",
            "DRM lease seats need drm-lease-manager, which was not found. "
            "Install it, or use one GPU per seat instead.",
        ))
    if not host.compositors:
        issues.append(Issue("error", "No supported compositor is installed (weston, labwc, sway or cage)."))

    # ------------------------------------------------------- device inventory
    by_seat: dict[str, list[Device]] = {seat.id: [] for seat in layout.seats}
    for device in layout.devices:
        if device.seat_id in by_seat:
            by_seat[device.seat_id].append(device)

    # ------------------------------------------------------------ allocation
    reserved = primary_card(host) if any(not seat.managed for seat in enabled) else None
    used_cards: set[str] = set()  # desktop + one-GPU-per-seat seats
    if reserved is not None:
        used_cards.add(reserved.node)
    lease_cards: set[str] = set()  # drm-lease-manager must be the sole DRM master here
    lease_connectors: dict[str, set[str]] = {}
    lease_groups: dict[str, dict[str, list[str]]] = {}  # card -> lease name -> connectors

    for seat in enabled:
        devices = by_seat.get(seat.id, [])
        monitors = [device for device in devices if device.connected and device.category == "monitor"]
        inputs = [device for device in devices if device.connected and device.category == "input"]
        audio = [device for device in devices if device.connected and device.category == "audio"]

        account = _seat_account(seat)
        home = _seat_home(seat, account)

        if not seat.managed:
            # Seat is driven by an existing desktop session; we only record it.
            connectors = [monitor.attrs.get("lease", "") for monitor in monitors]
            plan.seats[seat.id] = SeatPlan(
                seat_id=seat.id, name=seat.name, account=account, account_mode=seat.account_mode,
                compositor="existing session", shell=seat.shell, managed=False,
                card=reserved.node if reserved else "", connectors=[c for c in connectors if c],
                devices={"monitor": monitors, "input": inputs, "audio": audio},
                argv=[], env={}, apps=[], unit="", home=home, mode="",
            )
            plan.seats[seat.id].signature = _signature({
                "managed": False, "connectors": sorted(plan.seats[seat.id].connectors),
            })
            continue

        # -------------------------------------------------- per-seat validation
        if seat.account_mode == "existing_account" and not exists(account):
            issues.append(Issue("error", f"Linux account {account!r} does not exist.", seat.id))

        seat_mode = seat_modes[seat.id]

        compositor = choose_compositor(seat, host, seat_mode)
        if compositor is None:
            if seat.compositor != "auto":
                issues.append(Issue(
                    "error",
                    f"Compositor {seat.compositor!r} is not usable on this host"
                    + (" (it does not support DRM leases)." if seat_mode == "lease" else "."),
                    seat.id,
                ))
            else:
                issues.append(Issue("error", "No usable compositor for this seat.", seat.id))
            compositor = "none"

        if seat.shell == "kiosk" and compositor not in ("weston",):
            issues.append(Issue(
                "warning",
                "The kiosk shell is a weston feature; other compositors will start their normal shell.",
                seat.id,
            ))

        card = ""
        connectors: list[str] = []
        monitor_cards = {monitor.attrs.get("card", "") for monitor in monitors if monitor.attrs.get("card")}
        if len(monitor_cards) > 1:
            issues.append(Issue(
                "error",
                "The monitors of one seat are on different GPUs; split them into separate seats.",
                seat.id,
            ))
        wanted = sorted(monitor_cards)[0] if monitor_cards else ""

        if seat_mode == "lease":
            # Several seats may share this card, but drm-lease-manager must be
            # its only DRM master. No desktop and no per-card seat may use it.
            if not monitors:
                issues.append(Issue("error", "DRM lease seats need at least one connected monitor.", seat.id))
            if wanted and wanted in used_cards:
                issues.append(Issue(
                    "error",
                    f"GPU {wanted} is already used by the running desktop or a one-GPU-per-seat "
                    "session. DRM leases need the lease manager to be the only DRM master on the card.",
                    seat.id,
                ))
            if not wanted:
                candidates = [obj for obj in host.cards if obj.node not in used_cards]
                preferred = [obj for obj in candidates if obj.node in lease_cards]
                pool = preferred or [obj for obj in candidates if obj.connected] or candidates
                if pool:
                    wanted = pool[0].node
                else:
                    issues.append(Issue(
                        "error",
                        "No GPU is available for DRM leases; every card is already used by a "
                        "desktop session or a one-GPU-per-seat seat.",
                        seat.id,
                    ))
            if wanted:
                card = wanted
                card_obj = host.card(wanted)
                names: list[str] = []
                for monitor in monitors:
                    lease = monitor.attrs.get("lease") or monitor.path
                    name = lease.rsplit("/", 1)[-1].split("-", 1)[-1] if lease else ""
                    if name:
                        names.append(name)
                if not names and card_obj is not None:
                    taken = lease_connectors.get(card, set())
                    names = [name for name in card_obj.connected if name not in taken][:1]
                names = list(dict.fromkeys(names))
                duplicates = [name for name in names if name in lease_connectors.get(card, set())]
                if duplicates:
                    issues.append(Issue(
                        "error",
                        f"Connector(s) {', '.join(duplicates)} on {card} are already leased by another seat.",
                        seat.id,
                    ))
                    names = [name for name in names if name not in duplicates]
                if names:
                    connectors = [f"{card}-{name}" for name in names]
                    lease_name = f"{seat.id}-{card}"
                    lease_groups.setdefault(card, {})[lease_name] = names
                    lease_connectors.setdefault(card, set()).update(names)
                    lease_cards.add(card)
                else:
                    issues.append(Issue("error", f"No free connector on {card} to lease for this seat.", seat.id))
        else:
            if wanted:
                card_obj = host.card(wanted)
                if card_obj is None:
                    issues.append(Issue("error", f"Monitor is attached to {wanted}, which no longer exists.", seat.id))
                elif wanted in lease_cards:
                    issues.append(Issue(
                        "error",
                        f"GPU {wanted} is reserved for DRM leases. Move this seat to another GPU "
                        "or give it a DRM lease instead.",
                        seat.id,
                    ))
                elif wanted in used_cards:
                    issues.append(Issue(
                        "error",
                        f"GPU {wanted} is already used by another seat or by the running desktop.",
                        seat.id,
                    ))
                else:
                    card = wanted
                    used_cards.add(wanted)
            else:
                free = [obj for obj in host.cards
                        if obj.node not in used_cards and obj.node not in lease_cards]
                if free:
                    card = free[0].node
                    used_cards.add(card)
                else:
                    issues.append(Issue(
                        "error",
                        "No free GPU for this seat. Add a GPU, move it to another card, "
                        "or switch it to DRM lease mode.",
                        seat.id,
                    ))
            if card:
                connectors = [monitor.attrs.get("lease", "") for monitor in monitors]
                connectors = [connector for connector in connectors if connector]
                if not connectors:
                    issues.append(Issue("error", "This seat has no connected monitor on its GPU.", seat.id))

        unit = f"{UNIT_PREFIX}-{seat.id}"
        env: dict[str, str] = {
            "XDG_SEAT": seat.id,
            "XDG_SESSION_TYPE": "wayland",
            "XDG_SESSION_CLASS": "user",
            "MULTISEAT_SEAT": seat.id,
        }
        if seat_mode == "lease":
            env["DRM_LEASE"] = f"{seat.id}-{card or 'card0'}"
        elif compositor != "weston":
            env["WLR_DRM_DEVICES"] = f"/dev/dri/{card}" if card else ""

        argv = compositor_argv(compositor, seat_mode, seat, card, env.get("DRM_LEASE", ""))
        apps = parse_apps(seat)
        seat_plan = SeatPlan(
            seat_id=seat.id, name=seat.name, account=account, account_mode=seat.account_mode,
            compositor=compositor, shell=seat.shell, managed=True, card=card,
            connectors=connectors, devices={"monitor": monitors, "input": inputs, "audio": audio},
            argv=argv, env=env, apps=apps, unit=unit, home=home, mode=seat_mode,
        )
        seat_plan.signature = _signature({
            "account": account,
            "account_mode": seat.account_mode,
            "compositor": compositor,
            "shell": seat.shell,
            "connectors": sorted(connectors),
            "card": card,
            "mode": seat_mode,
            "argv": argv,
            "env": sorted(env.items()),
            "apps": apps,
        })
        plan.seats[seat.id] = seat_plan

    # ------------------------------------------------------------- host actions
    plan.actions.append(Action(
        key=f"file:{UDEV_RULE_PATH}",
        kind="write_file",
        scope="host",
        summary="Teach udev that input devices can form their own seats",
        data={"path": UDEV_RULE_PATH, "content": UDEV_RULE_CONTENT, "mode": 0o644},
    ))
    plan.actions.append(Action(
        key="udev:reload",
        kind="reload_udev",
        scope="host",
        summary="Reload udev rules and retrigger input devices",
    ))

    # DRM lease manager per card with leases.
    for card_node, leases in sorted(lease_groups.items()):
        config_path = f"/etc/multiseat/dlm-{card_node}.toml"
        blocks = []
        for lease_name, connector_names in sorted(leases.items()):
            quoted = ", ".join(f'"{name}"' for name in connector_names)
            blocks.append(f'[[lease]]\nname = "{lease_name}"\nconnectors = [{quoted}]\n')
        plan.actions.append(Action(
            key=f"file:{config_path}",
            kind="write_file",
            scope="host",
            summary=f"Describe {len(leases)} lease(s) for {card_node}",
            data={"path": config_path, "content": "\n".join(blocks), "mode": 0o644},
        ))
        unit = f"{DLM_UNIT_PREFIX}-{card_node}"
        plan.actions.append(Action(
            key=f"unit:{unit}",
            kind="start_unit",
            scope="host",
            summary=f"Run drm-lease-manager for {card_node}",
            data={
                "unit": unit,
                "argv": [host.lease_manager or "drm-lease-manager",
                         "--config", config_path, f"/dev/dri/{card_node}"],
                "user": "root",
                "env": {},
                "restart": "always",
                "restart_flag": True,
            },
        ))

    # ---------------------------------------------------------- seat actions
    for seat_id in sorted(plan.seats):
        seat_plan = plan.seats[seat_id]
        if not seat_plan.managed:
            continue

        if seat_plan.account_mode in ("persistent_guest", "temporary_guest"):
            plan.actions.append(Action(
                key=f"user:{seat_plan.account}",
                kind="ensure_user",
                scope=seat_id,
                summary=f"Create guest account {seat_plan.account!r} if needed",
                data={"user": seat_plan.account, "home": seat_plan.home,
                      "temporary": seat_plan.account_mode == "temporary_guest"},
            ))
        if seat_plan.account_mode == "temporary_guest":
            plan.actions.append(Action(
                key=f"home:{seat_plan.account}",
                kind="reset_home",
                scope=seat_id,
                summary=f"Start {seat_plan.name} with a clean home directory",
                data={"user": seat_plan.account, "home": seat_plan.home},
            ))

        # Attach the seat's hardware to its logind seat. This is what makes
        # hot-plugging work: logind adjusts ACLs, compositors pick devices up.
        attached: list[str] = []
        if seat_plan.mode == "per_card" and seat_plan.card:
            card_obj = host.card(seat_plan.card)
            if card_obj is not None:
                attached.append(card_obj.sysfs)
        for device in seat_plan.devices.get("input", []) + seat_plan.devices.get("audio", []):
            path = device.attrs.get("sysfs") or device.path
            if path:
                attached.append(path)
        for path in dict.fromkeys(attached):
            plan.actions.append(Action(
                key=f"attach:{seat_id}:{path}",
                kind="attach",
                scope=seat_id,
                summary=f"Attach {path} to seat {seat_id}",
                data={"seat": seat_id, "path": path},
            ))

        if seat_plan.mode == "lease":
            lease_path = str(host.lease_dir / seat_plan.lease)
            plan.actions.append(Action(
                key=f"wait:{seat_id}:{lease_path}",
                kind="wait_path",
                scope=seat_id,
                summary=f"Wait for lease {seat_plan.lease}",
                data={"path": lease_path, "timeout": 15.0},
                privileged=False,
            ))

        if seat_plan.argv and seat_plan.compositor != "none":
            plan.actions.append(Action(
                key=f"unit:{seat_plan.unit}",
                kind="start_unit",
                scope=seat_id,
                summary=f"Start {seat_plan.compositor} for {seat_plan.name} as {seat_plan.account}",
                data={
                    "unit": seat_plan.unit,
                    "argv": seat_plan.argv,
                    "user": seat_plan.account,
                    "env": dict(seat_plan.env),
                    "restart": "always",
                    "restart_flag": True,
                    "part_of": seat_plan.unit,
                },
            ))
            for index, app in enumerate(seat_plan.apps, start=1):
                unit = f"{seat_plan.unit}-app{index}"
                plan.actions.append(Action(
                    key=f"unit:{unit}",
                    kind="start_unit",
                    scope=seat_id,
                    summary=f"Start extra app {shlex.join(app[2:])} on {seat_plan.name}",
                    data={
                        "unit": unit,
                        "argv": app,
                        "user": seat_plan.account,
                        "env": {**seat_plan.env, "WAYLAND_DISPLAY": "wayland-0"},
                        "restart": "on-failure",
                        "restart_flag": False,
                        "part_of": seat_plan.unit,
                        "after": seat_plan.unit,
                    },
                ))

    if any(plan.seats[seat.id].mode == "lease" for seat in enabled if seat.managed) \
            and not lease_groups and not plan.errors:
        issues.append(Issue("error", "DRM lease seats are configured but no seat has a connector to lease."))

    return plan


# ----------------------------------------------------------------- hotplug diff
def filter_plan(plan: Plan, state: dict[str, Any] | None) -> Plan:
    """Drop actions that would just repeat an already-applied session.

    Input and audio reassignments are *not* part of the seat signature, so
    moving a mouse between seats re-attaches it live without restarting either
    compositor. Monitor/account/compositor changes restart only that seat.
    """
    if not state:
        return plan

    previous_seats = state.get("seats") or {}
    mode_changed = state.get("mode") != plan.mode
    changed: dict[str, bool] = {}
    for seat_id, seat_plan in plan.seats.items():
        if not seat_plan.managed:
            changed[seat_id] = False
            continue
        previous = previous_seats.get(seat_id) or {}
        changed[seat_id] = mode_changed or previous.get("signature") != seat_plan.signature

    actions: list[Action] = []
    for action in plan.actions:
        if action.kind in ("start_unit", "reset_home", "ensure_user", "wait_path"):
            if action.scope in plan.seats and not changed.get(action.scope):
                continue
        if action.kind == "start_unit" and changed.get(action.scope):
            previous_unit = action.data.get("unit") in (state.get("units") or [])
            if previous_unit:
                actions.append(Action(
                    key=f"restart:{action.data['unit']}",
                    kind="stop_unit",
                    scope=action.scope,
                    summary=f"Restart {action.data['unit']}",
                    data={"unit": action.data["unit"], "restart": True},
                ))
        actions.append(action)

    current_units = {action.data["unit"] for action in plan.actions if action.kind == "start_unit"}
    current_units |= {action.data["unit"] for action in actions if action.kind == "stop_unit"}
    for unit in sorted(set(state.get("units") or []) - current_units):
        actions.append(Action(
            key=f"stop:{unit}",
            kind="stop_unit",
            scope="host",
            summary=f"Stop {unit} (no longer in the layout)",
            data={"unit": unit, "restart": False},
        ))

    return Plan(
        mode=plan.mode,
        seats=plan.seats,
        actions=actions,
        issues=plan.issues,
        skipped_seats=[
            seat_id for seat_id, value in changed.items()
            if not value and seat_id in plan.seats and plan.seats[seat_id].managed
        ],
    )


def state_from_plan(plan: Plan) -> dict[str, Any]:
    """The persistent state the executor writes after a successful apply."""
    return {
        "version": 1,
        "mode": plan.mode,
        "seats": {
            seat_id: {
                "signature": seat_plan.signature,
                "mode": seat_plan.mode,
                "unit": seat_plan.unit,
                "card": seat_plan.card,
                "connectors": list(seat_plan.connectors),
                "account": seat_plan.account,
                "compositor": seat_plan.compositor,
            }
            for seat_id, seat_plan in plan.seats.items()
            if seat_plan.managed
        },
        "units": plan.units(),
    }


def teardown_plan(layout: Layout, host: Host) -> Plan:
    """Stop every unit this project may have started."""
    plan = Plan(mode="teardown", issues=[], seats={})
    units = set(seat_units(layout))
    for card in host.cards:
        units.add(f"{DLM_UNIT_PREFIX}-{card.node}")
    plan.actions.append(Action(
        key="stop:all",
        kind="stop_units",
        scope="host",
        summary=f"Stop {len(units)} multiseat unit(s)",
        data={"units": sorted(units), "prefix": UNIT_PREFIX},
    ))
    plan.actions.append(Action(
        key="units:reset",
        kind="reset_failed",
        scope="host",
        summary="Clear failed unit state",
        data={"prefix": UNIT_PREFIX},
    ))
    # Give the hardware back to the main seat so a normal desktop session can
    # use the keyboard, mouse and monitor again.
    for device in layout.devices:
        if device.seat_id == "seat0":
            continue
        path = device.attrs.get("sysfs") or device.path
        if not path:
            continue
        plan.actions.append(Action(
            key=f"return:{device.seat_id}:{path}",
            kind="attach",
            scope="host",
            summary=f"Return {device.name} to seat0",
            data={"seat": "seat0", "path": path},
        ))
    return plan


def merge_plans(base: Plan, extra: Iterable[Action]) -> Plan:
    base.actions.extend(extra)
    return base
