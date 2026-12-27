"""Compiled installer: carries the app and scripts, and runs them as root."""
import os
import subprocess
import sys

from multiseat import __version__
from multiseat.update import offer


def main():
    args = sys.argv[1:]
    if "--version" in args:
        print(__version__)
        return 0
    if "--this-version" in args:  # skip the update prompt
        args.remove("--this-version")
    else:
        result = offer(args)
        if result is not None:
            return result
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable, "--this-version", *args])
    env = dict(os.environ)
    original = env.pop("LD_LIBRARY_PATH_ORIG", None)
    env.pop("LD_LIBRARY_PATH", None)
    if original:
        env["LD_LIBRARY_PATH"] = original
    payload = os.path.join(sys._MEIPASS, "payload")
    return subprocess.call(["bash", os.path.join(payload, "install.sh"), *args], env=env)


if __name__ == "__main__":
    raise SystemExit(main())
