#!/bin/sh
# Gluetun port-forwarding hook: push the VPN's forwarded port into qBittorrent
# and bind qBittorrent to the tunnel interface.
#
# Called by gluetun (see VPN_PORT_FORWARDING_UP/DOWN_COMMAND in compose.yaml):
#   qbit-port.sh <port> <vpn-interface>      (port 0 = forwarding torn down)
#
# Logs in with QBT_USER/QBT_PASS instead of relying on qBittorrent's
# "bypass auth for localhost", which would also trust FlareSolverr's headless
# browser that shares this network namespace.
set -eu

port="$1"
iface="$2"
base="http://127.0.0.1:8080"
jar="$(mktemp)"
trap 'rm -f "$jar"' EXIT

# qBittorrent may still be starting when the tunnel comes up.
wget -q -O /dev/null --tries=30 --waitretry=2 --retry-connrefused \
  --save-cookies "$jar" --keep-session-cookies \
  --post-data "username=${QBT_USER}&password=${QBT_PASS}" \
  "$base/api/v2/auth/login"

grep -q SID "$jar" || { echo "qbit-port: login to qBittorrent failed" >&2; exit 1; }

# Port 0 on teardown: qBittorrent only re-binds the forwarded port after a
# reconnect if it is changed in between (documented qBittorrent quirk).
wget -q -O /dev/null --load-cookies "$jar" \
  --post-data "json={\"listen_port\":${port},\"current_network_interface\":\"${iface}\",\"random_port\":false,\"upnp\":false}" \
  "$base/api/v2/app/setPreferences"

echo "qbit-port: qBittorrent listen_port=${port} interface=${iface}"
