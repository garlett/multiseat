#!/bin/bash
# Download the locked commits into build/sources.tar.gz
set -euo pipefail
cd "$(dirname "$0")/.."
[[ -f packaging/sources.lock ]] || bash packaging/lock.sh
mkdir -p build; D=$(mktemp -d); trap 'rm -rf "$D"' EXIT
while read -r name url sha; do
  git clone -q "$url" "$D/$name"
  git -C "$D/$name" checkout -q "$sha"
  rm -rf "$D/$name/.git"
done < packaging/sources.lock
cp packaging/sources.lock "$D/"
tar -C "$D" -czf build/sources.tar.gz .
