#!/bin/bash
# sudo ./uninstall.sh [--delete-guest-data]
set -u
OPT=/opt/multiseat; VAR=/var/lib/multiseat; REC=$VAR/install; LOG=/var/log/multiseat-uninstall.log
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }

# Stopping seats can kill the terminal you are in, so run as a system service
if [[ ${1:-} != --detached && ${1:-} != --cleanup-only ]]; then
  if pacman -Qo $OPT/uninstall.sh >/dev/null 2>&1; then
    echo "Installed as a package. Remove the extra seats first, then: sudo pacman -Rns multiseat-bin"; exit 1
  fi
  read -rp "Close all extra seats and remove multiseat? Save your work first. [y/N] " a
  [[ $a == [yY]* ]] || exit 0
  cp "$0" /run/multiseat-uninstall.sh
  systemd-run --unit=multiseatd-uninstall --collect /bin/bash /run/multiseat-uninstall.sh --detached "${1:-}" \
    && echo "Uninstalling. Progress: $LOG"
  exit
fi
mode=${1:-}
exec >>$LOG 2>&1; echo "== uninstall $(date)"
purge=${2:-}
replaced=; [[ -e /run/multiseat/takeover ]] && replaced=1

echo "stopping seats"
systemctl stop multiseatd-revert.timer multiseatd 2>/dev/null
systemctl disable --now multiseatd multiseat 2>/dev/null
systemctl stop 'multiseat-seat*' 'multiseat-dlm*' 2>/dev/null

echo "returning devices to seat0"
if [[ -x $OPT/app/multiseat/multiseat ]]; then $OPT/app/multiseat/multiseat reset-devices
else PYTHONPATH=$OPT python3 -c 'from multiseat import seats; from multiseat.model import Layout; seats.sync(Layout.new("x"))'
fi \
  || echo "WARNING: could not replug devices; reboot to finish"
rm -f /run/udev/rules.d/72-zz-multiseat.rules
if [[ -f $REC/udev-before ]]; then  # seat attachments made since install
  for f in /etc/udev/rules.d/72-seat-*; do
    [[ -e $f ]] && ! grep -qxF "$f" $REC/udev-before && rm -f "$f"
  done
fi
udevadm control --reload-rules; udevadm trigger; udevadm settle

echo "restoring audio and accounts"
while IFS=: read -r name _ uid _ _ home _; do
  if [[ $home == /run/multiseat/guests/* || ($purge == --delete-guest-data && $home == $VAR/guests/*) ]]; then
    loginctl terminate-user "$name" 2>/dev/null
    userdel -f "$name" && rm -rf "$home" && echo "deleted $name"
  elif (( uid >= 1000 )) && [[ -d $home ]]; then
    f=$home/.config/wireplumber/wireplumber.conf.d/90-multiseat.conf
    if [[ -e $f ]]; then
      runuser -u "$name" -- rm -f "$f"
      systemctl --user -M "$name@" restart wireplumber 2>/dev/null
    fi
    runuser -u "$name" -- rm -rf "$home/.config/multiseat" "$home/.cache/multiseat"
  fi
done < <(getent passwd)

if [[ $mode == --cleanup-only ]]; then  # pacman removes the files itself
  [[ $replaced ]] && systemctl restart display-manager
  exit 0
fi
echo "removing files"
rm -f /etc/systemd/system/multiseat.service /etc/systemd/system/multiseatd.service \
  /etc/sudoers.d/90-multiseat-guests /usr/share/applications/multiseat.desktop /usr/local/bin/multiseat /usr/local/bin/multiseat-gui /etc/xdg/autostart/multiseat-confirm.desktop
rm -rf $OPT /etc/multiseat /run/multiseat /run/multiseatd
groupdel multiseat-guests 2>/dev/null; groupdel multiseat 2>/dev/null
systemctl daemon-reload

if [[ -s $REC/packages ]]; then
  echo "removing packages added by the installer"
  # one at a time, repeating: anything other software now needs is kept
  progress=1
  while (( progress )); do
    progress=0
    while read -r p; do
      pacman -Qq "$p" >/dev/null 2>&1 && pacman -R --noconfirm "$p" >/dev/null 2>&1 && { echo "removed $p"; progress=1; }
    done < $REC/packages
  done
  while read -r p; do pacman -Qq "$p" >/dev/null 2>&1 && echo "kept $p (still needed)"; done < $REC/packages
else
  echo "no package record, so no packages were removed"
fi

if [[ -d $VAR/guests && $purge != --delete-guest-data ]] && [[ -n $(ls -A $VAR/guests) ]]; then
  rm -rf $REC $VAR/applied.json; echo "kept persistent guest data in $VAR/guests"
else
  rm -rf $VAR
fi
[[ $replaced ]] && systemctl restart display-manager
rm -f /run/multiseat-uninstall.sh
echo "done"
