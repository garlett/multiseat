"""Detect hardware changes so seats can be re-plugged without a full rescan.

Two event sources are used, both available to an unprivileged user:

* ``udevadm monitor`` for DRM/input/sound/USB kernel events
* ``pactl subscribe`` for audio device changes

Events are coalesced (a USB keyboard produces a burst of add events) and then
delivered once, on a background thread, to the callback.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable

WATCHED_SUBSYSTEMS = ("drm", "input", "sound", "usb")
INTERESTING_ACTIONS = ("add", "remove", "bind", "unbind")
CHANGE_ACTIONS = ("drm", "sound")  # `change` is useful for connectors and jacks


@dataclass(frozen=True)
class HotplugEvent:
    source: str
    changes: tuple[str, ...]

    def summary(self) -> str:
        unique = sorted(set(self.changes))
        if not unique:
            return "hardware changed"
        shown = ", ".join(unique[:4])
        if len(unique) > 4:
            shown += f", +{len(unique) - 4}"
        return shown


class HotplugWatcher:
    """Threaded watcher; call :meth:`start` and :meth:`stop`."""

    def __init__(
        self,
        callback: Callable[[HotplugEvent], None],
        *,
        quiet: float = 1.2,
        poll: float = 60.0,
        which: Callable[[str], str | None] = shutil.which,
        popen: Callable[..., "subprocess.Popen[str]"] = subprocess.Popen,
    ) -> None:
        self.callback = callback
        self.quiet = max(0.0, quiet)
        self.poll = max(0.0, poll)
        self._which = which
        self._popen = popen
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._pending: list[str] = []
        self._last_event = 0.0
        self._threads: list[threading.Thread] = []
        self._processes: list["subprocess.Popen[str]"] = []
        self._started = False

    # ------------------------------------------------------------------ public
    @property
    def running(self) -> bool:
        return self._started

    def start(self) -> bool:
        if self._started:
            return True
        self._started = True
        self._stop.clear()
        self._spawn(self._dispatch_loop)
        if self._which("udevadm"):
            self._spawn(self._udev_loop)
        if self._which("pactl"):
            self._spawn(self._pactl_loop)
        return True

    def stop(self) -> None:
        self._started = False
        self._stop.set()
        for process in list(self._processes):
            try:
                process.terminate()
            except OSError:
                pass
        for thread in list(self._threads):
            thread.join(timeout=1.5)
        self._threads.clear()
        self._processes.clear()

    def notify(self, reason: str) -> None:
        """Record a synthetic event (used after apply or a manual rescan)."""
        self._push([reason])

    # ------------------------------------------------------------------ internals
    def _spawn(self, target: Callable[[], None]) -> None:
        thread = threading.Thread(target=self._guard(target), daemon=True)
        thread.start()
        self._threads.append(thread)

    def _guard(self, target: Callable[[], None]) -> Callable[[], None]:
        def run() -> None:
            try:
                target()
            except Exception:  # a watcher thread must never kill the app
                pass
        return run

    def _push(self, changes: list[str]) -> None:
        with self._lock:
            self._pending.extend(changes)
            self._last_event = time.monotonic()

    def _dispatch_loop(self) -> None:
        next_poll = time.monotonic() + self.poll if self.poll else None
        while not self._stop.wait(0.2):
            event: HotplugEvent | None = None
            with self._lock:
                if self._pending and time.monotonic() - self._last_event >= self.quiet:
                    event = HotplugEvent("change", tuple(self._pending))
                    self._pending.clear()
            if event is not None:
                self._deliver(event)
            if next_poll is not None and time.monotonic() >= next_poll:
                next_poll = time.monotonic() + self.poll
                self._deliver(HotplugEvent("poll", ("periodic rescan",)))

    def _deliver(self, event: HotplugEvent) -> None:
        try:
            self.callback(event)
        except Exception:
            pass

    def _open(self, argv: list[str]) -> "subprocess.Popen[str] | None":
        try:
            process = self._popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        self._processes.append(process)
        return process

    def _udev_loop(self) -> None:
        udevadm = self._which("udevadm")
        if not udevadm:
            return
        argv = [udevadm, "monitor", "--kernel", "--property"]
        argv.extend(f"--subsystem-match={name}" for name in WATCHED_SUBSYSTEMS)
        process = self._open(argv)
        if process is None or process.stdout is None:
            return
        props: dict[str, str] = {}
        for raw in process.stdout:
            line = raw.strip()
            if not line:
                self._consume_udev(props)
                props = {}
                continue
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key in ("ACTION", "SUBSYSTEM", "DEVPATH", "DEVNAME", "ID_INPUT_KEYBOARD",
                       "ID_INPUT_MOUSE", "ID_INPUT_TOUCHPAD"):
                props[key] = value

    def _consume_udev(self, props: dict[str, str]) -> None:
        subsystem = props.get("SUBSYSTEM", "")
        action = props.get("ACTION", "")
        if subsystem not in WATCHED_SUBSYSTEMS:
            return
        if action in INTERESTING_ACTIONS:
            self._push([f"{action} {subsystem}"])
        elif action == "change" and subsystem in CHANGE_ACTIONS:
            self._push([f"changed {subsystem}"])

    def _pactl_loop(self) -> None:
        pactl = self._which("pactl")
        if not pactl:
            return
        process = self._open([pactl, "subscribe"])
        if process is None or process.stdout is None:
            return
        for line in process.stdout:
            if line.startswith("Event"):
                self._push(["changed audio"])
