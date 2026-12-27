#!/bin/sh
# Compile on the machine (or distro) you will install on:  ./build.sh
set -e
cd "$(dirname "$0")"
command -v objdump >/dev/null || { echo "binutils is needed: sudo pacman -S binutils"; exit 1; }
python3 -m venv build/venv
build/venv/bin/pip install -q pyinstaller==6.22.3 PyQt6==6.12.2
PI=build/venv/bin/pyinstaller
$PI --noconfirm --clean --log-level WARN --name multiseat --distpath build/app --workpath build/work \
    --specpath build --paths . --collect-submodules multiseat multiseat_main.py
tar -C build/app -czf build/app.tar.gz multiseat
R=$PWD
set --
[ -f build/sources.tar.gz ] || bash packaging/fetch-sources.sh
extra=
[ -f build/stack.tar.gz ] && extra=build/stack.tar.gz
for f in build-stack.sh build/sources.tar.gz $extra install.sh install-daemon.sh uninstall.sh multiseat.patch build/app.tar.gz; do
  set -- "$@" --add-data "$R/$f:payload"
done
$PI --noconfirm --clean --log-level WARN --onefile --name multiseat-setup --distpath dist \
    --workpath build/work-setup --specpath build --paths . "$@" multiseat_setup.py
echo "Built dist/multiseat-setup. Run it to install."
