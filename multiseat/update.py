"""`multiseat update`: fetch the newest release from GitHub and run its installer."""
import hashlib
import json
import os
import subprocess
import tempfile
import urllib.request

from . import __version__
from ._repo import REPO

NAME = "multiseat-setup"


def _get(url):
    with urllib.request.urlopen(url, timeout=60) as reply:
        return reply.read()


def latest():
    return json.loads(_get(f"https://api.github.com/repos/{REPO}/releases/latest"))


def newer(tag, current):
    def key(version):
        return [int(part) for part in version.lstrip("v").split(".")]
    try:
        return key(tag) > key(current)
    except ValueError:  # development builds never prompt
        return False


def run_release(release, *args):
    """Download a release's installer, check it, and run it."""
    assets = {a["name"]: a["browser_download_url"] for a in release["assets"]}
    data = _get(assets[NAME])
    sums = dict(reversed(line.split()) for line in _get(assets["SHA256SUMS"]).decode().splitlines())
    if hashlib.sha256(data).hexdigest() != sums[NAME]:
        print("Checksum mismatch, not installing.")
        return 1
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, NAME)
        with open(path, "wb") as out:
            out.write(data)
        os.chmod(path, 0o755)
        env = {k: v for k, v in os.environ.items() if k != "LD_LIBRARY_PATH"}
        return subprocess.call([path, *args], env=env)


def offer(args):
    """Ask an installer's user about a newer release. None means: carry on."""
    try:
        release = latest()
        tag = release["tag_name"]
        if not newer(tag, __version__):
            return None
        answer = input(f"This installer is {__version__}; {tag} is available. Install {tag} instead? [y/N] ")
        if not answer.strip().lower().startswith("y"):
            return None
    except (OSError, ValueError, KeyError, EOFError):
        return None  # offline or non-interactive
    return run_release(release, "--this-version", *args)


def main():
    if subprocess.run(["pacman", "-Qo", "/opt/multiseat/uninstall.sh"], capture_output=True).returncode == 0:
        print("Installed from a package: update it with your AUR helper.")
        return 1
    release = latest()
    if not newer(release["tag_name"], __version__):
        print(f"Already up to date ({__version__}).")
        return 0
    return run_release(release, "--this-version")
