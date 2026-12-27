"""How to re-run ourselves, both from source and as a compiled binary."""
import sys

FROZEN = bool(getattr(sys, "frozen", False))
NAMES = {"multiseat.agent": "agent", "multiseat.daemon": "daemon", "multiseat.gui.app": "gui"}


def command(module, *args):
    if FROZEN:
        return [sys.executable, NAMES[module], *args]
    return [sys.executable or "python3", "-m", module, *args]
