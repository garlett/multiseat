"""Cross-distribution multiseat manager for Wayland/KMS Linux systems."""

__version__ = "0.4.0"

__all__ = ["__version__"]

import os as _os

if _os.path.isdir("/opt/multiseat/stack/bin"):
    _os.environ["PATH"] = "/opt/multiseat/stack/bin:" + _os.environ.get("PATH", "")
