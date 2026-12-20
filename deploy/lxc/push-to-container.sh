#!/usr/bin/env bash
# Run on the incus host  from the source directory: ./deploy/push-to-container.sh [container]
set -euo pipefail
CT="${1:-lubelogger}"
SRC="$(cd "$(dirname "$0")/../.." && pwd)"
tar -C "$SRC" --exclude=.git --exclude=.claude --exclude=__pycache__ -czf /tmp/fuelwise.tgz .
incus file push /tmp/fuelwise.tgz "$CT/tmp/fuelwise.tgz"
incus exec "$CT" -- bash -c 'rm -rf /tmp/fuelwise-src && mkdir /tmp/fuelwise-src && tar -C /tmp/fuelwise-src -xzf /tmp/fuelwise.tgz && /tmp/fuelwise-src/deploy/lxc/install.sh'
