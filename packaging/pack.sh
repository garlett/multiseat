#!/bin/bash
# Lay out the built files as a package tree: pack.sh VERSION REPO
set -euo pipefail
cd "$(dirname "$0")/.."; V=$1; REPO=$2; R=$(mktemp -d)
mkdir -p $R/opt/multiseat/app $R/usr/bin $R/usr/lib/systemd/system $R/usr/lib/sysusers.d \
  $R/usr/share/applications $R/etc/xdg/autostart $R/etc/sudoers.d dist
tar -C $R/opt/multiseat/app -xzf build/app.tar.gz
tar -C $R/opt/multiseat -xzf build/stack.tar.gz
install -m755 uninstall.sh $R/opt/multiseat/
BIN=/opt/multiseat/app/multiseat/multiseat
ln -s $BIN $R/usr/bin/multiseat; ln -s $BIN $R/usr/bin/multiseat-gui
printf '[Unit]\nDescription=Multiseat control daemon\n[Service]\nExecStart=%s daemon\nRestart=on-failure\n[Install]\nWantedBy=multi-user.target\n' $BIN > $R/usr/lib/systemd/system/multiseatd.service
printf 'g multiseat -\ng multiseat-guests -\n' > $R/usr/lib/sysusers.d/multiseat.conf
printf '[Desktop Entry]\nType=Application\nName=Multiseat\nExec=%s gui\nIcon=computer\nCategories=System;Settings;\n' $BIN > $R/usr/share/applications/multiseat.desktop
printf '[Desktop Entry]\nType=Application\nName=Multiseat confirmation\nExec=%s gui --confirm-only\n' $BIN > $R/etc/xdg/autostart/multiseat-confirm.desktop
printf 'Defaults:%%multiseat-guests rootpw\n%%multiseat-guests ALL=(ALL:ALL) ALL\n' > $R/etc/sudoers.d/90-multiseat-guests
chmod 750 $R/etc/sudoers.d; chmod 440 $R/etc/sudoers.d/*
T=multiseat-$V-x86_64.tar.gz
tar -C $R --owner=0 --group=0 -czf dist/$T opt usr etc
cp packaging/multiseat.install dist/
sed -e "s|@VERSION@|$V|" -e "s|@REPO@|$REPO|g" -e "s|@SHA@|$(sha256sum dist/$T | cut -d' ' -f1)|" \
  packaging/PKGBUILD.in > dist/PKGBUILD
(cd dist && sha256sum multiseat-setup $T > SHA256SUMS)
