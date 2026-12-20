#!/usr/bin/env bash
# lubelogger/install.sh
# __version__:01.00.00
#
# Reproduces the LubeLogger install in the `lubelogger` Incus container
# (Debian 12): pinned release, checksum-verified, dedicated user, systemd unit.
# Run as root inside the container from this directory. Safe to re-run: it
# never touches /opt/lubelogger/data (the LiteDB database, images, documents).
#
#   incus file push -r lubelogger/ lubelogger/root/
#   incus exec lubelogger -- bash /root/lubelogger/install.sh
set -euo pipefail
IFS=$'\n\t'

VERSION="${LUBELOGGER_VERSION:-v1.7.5}"
ASSET="${LUBELOGGER_ASSET:-LubeLogger_v175_linux_x64.zip}"
SHA256="${LUBELOGGER_SHA256:-910be41ba77385f10242f88e7806296e426de9a0f10fad57bef295d8c901ce23}"
URL="https://github.com/hargata/lubelog/releases/download/${VERSION}/${ASSET}"
DEST=/opt/lubelogger
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

apt-get update -qq
apt-get install -y -qq curl unzip ca-certificates libicu72 >/dev/null

id lubelogger >/dev/null 2>&1 || useradd --system --home-dir "$DEST" --shell /usr/sbin/nologin lubelogger

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
echo ">> downloading $ASSET"
curl -fsSL -o "$tmp/$ASSET" "$URL"
echo "$SHA256  $tmp/$ASSET" | sha256sum -c -

systemctl stop lubelogger 2>/dev/null || true
mkdir -p "$DEST"
# Data lives in $DEST/data and is never in the release zip; keep it.
unzip -oq "$tmp/$ASSET" -d "$DEST"
install -m 0644 "$HERE/appsettings.json" "$DEST/appsettings.json"
mkdir -p "$DEST/data/config"
[[ -f "$DEST/data/config/userConfig.json" ]] || install -m 0644 "$HERE/userConfig.json" "$DEST/data/config/userConfig.json"
chmod +x "$DEST/CarCareTracker"
chown -R lubelogger:lubelogger "$DEST"

install -m 0644 "$HERE/lubelogger.service" /etc/systemd/system/lubelogger.service
systemctl daemon-reload
systemctl enable --now lubelogger
sleep 3
curl -fsS -o /dev/null -w "LubeLogger HTTP %{http_code}\n" http://127.0.0.1:5000/
