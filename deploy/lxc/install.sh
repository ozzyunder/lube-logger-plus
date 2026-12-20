#!/usr/bin/env bash
# Install/upgrade Fuelwise inside the lubelogger container (Debian/Ubuntu).
# Run from the unpacked source directory:  sudo ./deploy/lxc/install.sh
set -euo pipefail
SRC="$(cd "$(dirname "$0")/../.." && pwd)"
apt-get update -qq && apt-get install -y -qq python3 python3-venv poppler-utils >/dev/null
id fuelwise >/dev/null 2>&1 || useradd --system --home /var/lib/fuelwise --shell /usr/sbin/nologin fuelwise
install -d -o fuelwise -g fuelwise /var/lib/fuelwise
install -d -m 755 /opt/fuelwise /etc/fuelwise
rm -rf /opt/fuelwise/fuelwise
cp -r "$SRC/fuelwise" "$SRC/requirements.txt" /opt/fuelwise/
[ -d /opt/fuelwise/.venv ] || python3 -m venv /opt/fuelwise/.venv
/opt/fuelwise/.venv/bin/pip install -q -r /opt/fuelwise/requirements.txt
if [ ! -f /etc/fuelwise/config.toml ]; then
  install -m 640 -g fuelwise "$SRC/config.example.toml" /etc/fuelwise/config.toml
  echo ">> Edit /etc/fuelwise/config.toml (API keys), then: systemctl restart fuelwise"
fi
install -m 644 "$SRC/deploy/lxc/fuelwise.service" /etc/systemd/system/fuelwise.service
systemctl daemon-reload
systemctl enable --now fuelwise
systemctl restart fuelwise
sleep 2
systemctl --no-pager --lines=5 status fuelwise || true
