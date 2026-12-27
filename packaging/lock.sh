#!/bin/bash
# Pin the exact third-party commits this version is built from. Commit sources.lock.
set -euo pipefail
cd "$(dirname "$0")"
: > sources.lock.tmp
while read -r name url ref; do
  sha=$(git ls-remote "$url" "$ref" | head -1 | cut -f1)
  [[ $sha ]] || { echo "cannot resolve $name $ref" >&2; exit 1; }
  echo "$name $url $sha" >> sources.lock.tmp
done <<LIST
tomlc99 https://github.com/cktan/tomlc99 HEAD
drm-lease-manager https://gerrit.automotivelinux.org/gerrit/src/drm-lease-manager HEAD
labwc https://github.com/labwc/labwc HEAD
wlroots https://gitlab.freedesktop.org/wlroots/wlroots refs/heads/0.20
LIST
mv sources.lock.tmp sources.lock
