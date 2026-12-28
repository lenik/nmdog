#!/bin/bash
# Integration test against real NetworkManager and systemd in Docker.
# Usage: tests/integration/run.sh [BUILDDIR]
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
build=${1:-$here/../../build}
root=$(mktemp -d)
name=nmdog-it-$$
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; rm -rf "$root"; }
trap cleanup EXIT

DESTDIR=$root meson install -C "$build" --quiet >/dev/null
docker build -q -t nmdog-test "$here" >/dev/null
docker run -d --name "$name" --privileged --cgroupns=private --network none \
    --tmpfs /run --tmpfs /run/lock \
    -v "$root":/opt/root:ro -v "$here/inside.sh":/inside.sh:ro nmdog-test >/dev/null
for _ in $(seq 30); do
    docker exec "$name" systemctl is-active -q NetworkManager 2>/dev/null && break
    sleep 1
done
docker exec "$name" bash /inside.sh
