#!/usr/bin/env python3
"""Backwards-compatible entry point for the multiseat layout editor.

The editor now lives in :mod:`multiseat.gui`. This file stays so that
``./multiseat_gui.py`` keeps working for anyone used to the old draft.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent


def main() -> int:
    # Make the package importable when running the file directly from a checkout.
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    try:
        from multiseat.gui.app import main as gui_main
    except ImportError as error:
        print(
            "The multiseat editor needs PyQt6.\n"
            f"  {error}\n\n"
            "Install it with: pip install PyQt6\n"
            "or run: python -m multiseat gui",
            file=sys.stderr,
        )
        return 3
    return gui_main(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
