"""Single entry point of the compiled `multiseat` program."""
import os
import sys

# PyInstaller points LD_LIBRARY_PATH at its own libraries; system tools must not inherit that
if getattr(sys, "frozen", False):
    original = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
    os.environ.pop("LD_LIBRARY_PATH", None)
    if original:
        os.environ["LD_LIBRARY_PATH"] = original


def main():
    args = sys.argv[1:]
    name = os.path.basename(sys.argv[0])
    cmd = "gui" if name == "multiseat-gui" else (args.pop(0) if args else "status")
    if cmd == "gui":
        from multiseat.gui.app import main as gui
        return gui(args)
    if cmd == "agent":
        from multiseat.agent import main as agent
        return agent(args)
    if cmd == "daemon":
        from multiseat import daemon
        if args == ["revert"]:
            return 0 if daemon.revert()["ok"] else 1
        return daemon.serve()
    if cmd == "reset-devices":
        from multiseat import seats
        from multiseat.model import Layout
        seats.sync(Layout.new("x"))
        return 0
    if cmd in ("confirm", "revert"):
        from multiseat.escalate import run_agent
        result = run_agent(cmd, {})
        print("\n".join(result.log + result.errors))
        return 0 if result.ok else 1
    if cmd == "update":
        from multiseat.update import main as update
        return update()
    if cmd == "uninstall":
        script = "/opt/multiseat/uninstall.sh"
        if not os.path.isfile(script):
            print("multiseat is not installed", file=sys.stderr)
            return 1
        sudo = [] if os.geteuid() == 0 else ["sudo"]
        os.execvp((sudo or ["bash"])[0], [*sudo, "bash", script, *args])
    if cmd in ("-h", "--help", "help"):
        print("extra commands: gui, confirm, revert, update, uninstall [--delete-guest-data]\n")
        args, cmd = [], "--help"
    from multiseat.cli import main as cli
    return cli([cmd, *args])


if __name__ == "__main__":
    raise SystemExit(main())
