"""Execute a :class:`~multiseat.planner.Plan` on the local system.

All privileged work happens here. The executor is idempotent: files are only
rewritten when their content changes, units are only restarted when their seat
signature changed, and device attachment is a live logind operation.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .host import Host
from .model import cached_state_path, system_state_path
from .planner import Action, Plan, state_from_plan

@dataclass
class Result:
    ok: bool = True
    log: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    state: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "log": self.log, "errors": self.errors, "state": self.state}

    def add(self, message: str) -> None:
        self.log.append(message)

    def fail(self, message: str) -> None:
        self.ok = False
        self.errors.append(message)
        self.log.append(f"ERROR: {message}")


def _shell_quote(parts: Sequence[str]) -> str:
    import shlex

    return shlex.join(parts)


def _sudo_prefix(host: Host) -> str:
    if host.is_root:
        return ""
    return f"{host.escalation or 'sudo'} "


def _systemd_run(data: dict[str, Any]) -> list[str]:
    argv = ["systemd-run", f"--unit={data['unit']}", "--collect", "--quiet"]
    user = str(data.get("user") or "root")
    if user != "root":
        argv.append(f"--uid={user}")
        argv.append("--property=PAMName=login")
    restart = data.get("restart")
    if restart:
        argv.append(f"--property=Restart={restart}")
    argv.append("--property=RestartSec=1")
    if data.get("after"):
        argv.append(f"--property=After={data['after']}")
    if data.get("part_of"):
        argv.append(f"--property=PartOf={data['part_of']}")
    argv.append(f"--description=multiseat: {data['unit']}")
    for key, value in (data.get("env") or {}).items():
        argv.append(f"--setenv={key}={value}")
    argv.append("--")
    command = [str(part) for part in data.get("argv") or []]
    if command and os.path.isfile(f"/opt/multiseat/stack/bin/{command[0]}"):
        command[0] = f"/opt/multiseat/stack/bin/{command[0]}"  # the patched build
    argv.extend(command)
    return argv


def action_commands(action: Action, host: Host) -> list[list[str]]:
    """Translate a typed action into the commands it runs (used by previews)."""
    data = action.data
    kind = action.kind
    if kind == "reload_udev":
        return [
            ["udevadm", "control", "--reload-rules"],
            ["udevadm", "trigger", "--subsystem-match=input", "--action=change"],
        ]
    if kind == "attach":
        return [["loginctl", "attach", str(data["seat"]), str(data["path"])]]
    if kind == "ensure_user":
        user, home = str(data["user"]), str(data.get("home") or "")
        return [
            ["useradd", "--no-create-home", "--shell", "/bin/bash", "--home-dir", home, user],
            ["install", "-d", "-m", "0700", home],
            ["chown", "-R", f"{user}:", home],
        ]
    if kind == "reset_home":
        home = str(data["home"])
        return [
            ["find", home, "-mindepth", "1", "-maxdepth", "1", "-exec", "rm", "-rf", "{}", "+"],
            ["chown", "-R", f"{data['user']}:", home],
        ]
    if kind == "start_unit":
        return [_systemd_run(data)]
    if kind == "stop_unit":
        unit = str(data["unit"])
        return [["systemctl", "stop", unit], ["systemctl", "reset-failed", unit]]
    if kind == "stop_units":
        chunks = [["systemctl", "stop", *data.get("units", [])]]
        chunks.append(["systemctl", "reset-failed", f"{data.get('prefix', 'multiseat')}-*"])
        return [chunk for chunk in chunks if len(chunk) > 2]
    if kind == "reset_failed":
        return [["systemctl", "reset-failed", f"{data.get('prefix', 'multiseat')}-*"]]
    return []


def render_commands(plan: Plan, host: Host) -> list[str]:
    """Render a plan as copy-pasteable shell, grouped per action."""
    lines: list[str] = []
    prefix = _sudo_prefix(host)
    for action in plan.actions:
        if action.kind == "write_file":
            data = action.data
            lines.append(f"# {action.summary}")
            lines.append(f"{prefix}mkdir -p {Path(str(data['path'])).parent}")
            mode = int(data.get("mode", 0o644))
            lines.append(f"{prefix}tee {data['path']} >/dev/null <<'MULTISEAT_EOF'")
            lines.append(str(data["content"]).rstrip("\n"))
            lines.append("MULTISEAT_EOF")
            lines.append(f"{prefix}chmod {mode:04o} {data['path']}")
            continue
        if action.kind == "wait_path":
            lines.append(f"# {action.summary} (up to {data_timeout(action)}s)")
            continue
        commands = action_commands(action, host)
        if not commands:
            lines.append(f"# {action.summary}")
            continue
        lines.append(f"# {action.summary}")
        for argv in commands:
            prefix = _sudo_prefix(host) if action.privileged else ""
            lines.append(f"{prefix}{_shell_quote(argv)}")
    return lines


def data_timeout(action: Action) -> int:
    try:
        return int(float(action.data.get("timeout", 15)))
    except (TypeError, ValueError):
        return 15


# ---------------------------------------------------------------- applied state
@dataclass
class AppliedState:
    mode: str | None = None
    seats: dict[str, dict[str, Any]] = field(default_factory=dict)
    units: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Any) -> "AppliedState":
        if not isinstance(data, dict):
            return cls()
        return cls(
            mode=data.get("mode"),
            seats={str(key): dict(value) for key, value in (data.get("seats") or {}).items()
                   if isinstance(value, dict)},
            units=[str(unit) for unit in data.get("units") or []],
        )

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, "mode": self.mode, "seats": self.seats, "units": self.units}

    @classmethod
    def load(cls, path: Path | None = None) -> "AppliedState":
        path = path or system_state_path()
        try:
            return cls.from_dict(json.loads(path.read_text()))
        except (OSError, json.JSONDecodeError):
            return cls()

    @classmethod
    def load_cached(cls) -> "AppliedState":
        """Read the unprivileged cache written after the last GUI apply."""
        try:
            return cls.from_dict(json.loads(cached_state_path().read_text()))
        except (OSError, json.JSONDecodeError):
            return cls()

    def save(self, path: Path | None = None) -> None:
        path = path or system_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n")
        temporary.replace(path)

    def save_cached(self) -> None:
        try:
            self.save(cached_state_path())
        except OSError:
            pass


# ------------------------------------------------------------------- executor
Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _default_runner(argv: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False)


class Executor:
    def __init__(
        self,
        host: Host,
        *,
        dry_run: bool = False,
        runner: Runner | None = None,
        state_path: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.host = host
        self.dry_run = dry_run
        self.runner = runner or _default_runner
        self.state_path = state_path
        self.sleep = sleep
        self.result = Result()

    # ------------------------------------------------------------------ public
    def apply(self, plan: Plan) -> Result:
        if not plan.ok:
            for issue in plan.errors:
                self.result.fail(str(issue))
            return self.result
        if not self.dry_run and any(action.privileged for action in plan.actions) and os.geteuid() != 0:
            raise PermissionError("Applying a plan needs root; run it through the agent.")

        blocked_scopes: set[str] = set()
        for action in plan.actions:
            if action.kind == "start_unit" and action.scope in blocked_scopes:
                self.result.add(
                    f"skipped {action.summary}: prerequisite failed for {action.scope}"
                )
                continue
            try:
                succeeded = self._run_action(action)
                if action.kind == "wait_path" and not succeeded:
                    blocked_scopes.add(action.scope)
            except Exception as error:  # keep going, report everything
                self.result.fail(f"{action.summary}: {error}")
                if action.kind == "wait_path":
                    blocked_scopes.add(action.scope)
        if self.result.ok and not self.dry_run:
            state = AppliedState.from_dict(state_from_plan(plan))
            self._save_state(state)
            self.result.state = state.to_dict()
        return self.result

    # ----------------------------------------------------------------- helpers
    def _save_state(self, state: AppliedState) -> None:
        try:
            state.save(self.state_path)
        except OSError as error:
            self.result.fail(f"Could not write state file: {error}")
        state.save_cached()

    def _run(self, argv: Iterable[str], *, tolerate: bool = False) -> bool:
        argv = [str(part) for part in argv]
        if self.dry_run:
            self.result.add(f"[dry-run] {_shell_quote(argv)}")
            return True
        try:
            completed = self.runner(argv)
        except (OSError, subprocess.SubprocessError) as error:
            if tolerate:
                self.result.add(f"skipped {_shell_quote(argv)}: {error}")
                return False
            self.result.fail(f"{_shell_quote(argv)}: {error}")
            return False
        code = getattr(completed, "returncode", 1)
        if code == 0:
            self.result.add(f"$ {_shell_quote(argv)}")
            return True
        message = (f"{_shell_quote(argv)} exited {code}: "
                   f"{(getattr(completed, 'stderr', '') or '').strip()[:400]}")
        if tolerate:
            self.result.add(f"skipped {message}")
            return False
        self.result.fail(message)
        return False

    def _write_file(self, path: str, content: str, mode: int = 0o644) -> None:
        target = Path(path)
        if self.dry_run:
            self.result.add(f"[dry-run] write {target} ({len(content)} bytes)")
            return
        if target.is_file():
            try:
                if target.read_text() == content:
                    return
            except OSError:
                pass
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(content)
        os.chmod(temporary, mode)
        temporary.replace(target)
        self.result.add(f"wrote {target}")

    def _user_exists(self, user: str) -> bool:
        if self.dry_run:
            return False
        try:
            import pwd

            pwd.getpwnam(user)
            return True
        except KeyError:
            return False

    # ---------------------------------------------------------------- actions
    def _run_action(self, action: Action) -> bool | None:
        kind = action.kind
        data = action.data
        if kind == "write_file":
            self._write_file(str(data["path"]), str(data["content"]), int(data.get("mode", 0o644)))
            return
        if kind == "reload_udev":
            for argv in action_commands(action, self.host):
                self._run(argv, tolerate=True)
            return
        if kind == "attach":
            if self._run(action_commands(action, self.host)[0], tolerate=True):
                return
            self.result.add(f"could not attach {data['path']} to {data['seat']} yet")
            return
        if kind == "ensure_user":
            self._ensure_user(action)
            return
        if kind == "reset_home":
            for argv in action_commands(action, self.host):
                self._run(argv, tolerate=True)
            return
        if kind == "wait_path":
            return self._wait_path(Path(str(data["path"])), float(data.get("timeout", 15.0)))
        if kind == "start_unit":
            self._start_unit(action)
            return
        if kind == "stop_unit":
            for argv in action_commands(action, self.host):
                self._run(argv, tolerate=True)
            return
        if kind == "stop_units":
            for argv in action_commands(action, self.host):
                self._run(argv, tolerate=True)
            self._stop_stray_units(str(data.get("prefix", "multiseat")))
            return
        if kind == "reset_failed":
            for argv in action_commands(action, self.host):
                self._run(argv, tolerate=True)
            return
        self.result.add(f"skipped unknown action {kind} ({action.summary})")

    def _ensure_user(self, action: Action) -> None:
        user = str(action.data["user"])
        home = str(action.data.get("home") or "")
        if self._user_exists(user):
            self.result.add(f"user {user} already exists")
            if home:
                self._run(["install", "-d", "-m", "0700", home], tolerate=True)
                self._run(["chown", "-R", f"{user}:", home], tolerate=True)
            return
        parent = str(Path(home).parent) if home else ""
        if parent and not self.dry_run:
            Path(parent).mkdir(parents=True, exist_ok=True)
        groups = []
        if user.startswith("multiseat-"):
            self._run(["groupadd", "-rf", "multiseat-guests"])
            groups = ["--groups", "multiseat-guests"]
        self._run([
            "useradd", "--no-create-home", "--shell", "/bin/bash", *groups,
            "--home-dir", home or f"/home/{user}", user,
        ])
        if home:
            self._run(["install", "-d", "-m", "0700", home], tolerate=True)
            self._run(["chown", "-R", f"{user}:", home], tolerate=True)

    def _wait_path(self, path: Path, timeout: float) -> bool:
        if self.dry_run:
            self.result.add(f"[dry-run] wait for {path}")
            return True
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                self.result.add(f"{path} is ready")
                return True
            self.sleep(0.2)
        self.result.fail(f"timed out waiting for {path}")
        return False

    def _start_unit(self, action: Action) -> None:
        unit = str(action.data["unit"])
        self._run(["systemctl", "stop", unit], tolerate=True)
        self._run(["systemctl", "reset-failed", unit], tolerate=True)
        argv = action_commands(action, self.host)[0]
        if not self._run(argv):
            self.result.add(f"hint: journalctl -u {unit} -b")

    def _stop_stray_units(self, prefix: str) -> None:
        try:
            completed = self.runner([
                "systemctl", "list-units", "--plain", "--no-legend", "--all", "--no-pager",
                f"{prefix}-*",
            ])
        except (OSError, subprocess.SubprocessError) as error:
            self.result.add(f"skipped stray-unit cleanup: {error}")
            return
        if getattr(completed, "returncode", 1) != 0:
            detail = (getattr(completed, "stderr", "") or "").strip()
            suffix = f": {detail}" if detail else ""
            self.result.add(f"skipped stray-unit cleanup (systemctl exited {completed.returncode}){suffix}")
            return
        for line in (completed.stdout or "").splitlines():
            unit = line.split(maxsplit=1)[0] if line.strip() else ""
            if unit.endswith(".service") and unit.startswith(f"{prefix}-"):
                self._run(["systemctl", "stop", unit], tolerate=True)


def apply_plan(
    plan: Plan,
    host: Host,
    *,
    dry_run: bool = False,
    runner: Runner | None = None,
    state_path: Path | None = None,
) -> Result:
    return Executor(host, dry_run=dry_run, runner=runner, state_path=state_path).apply(plan)
