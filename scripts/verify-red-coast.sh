#!/usr/bin/env bash
# Verify red-coast's VPN end to end: exit IP, DNS, interface binding, a LIVE
# kill-switch test (tunnel interface pulled mid-flight), Prowlarr's proxy path,
# FlareSolverr, and namespace recovery after a gluetun restart.
#
#   make verify-red-coast            (all checks, ~2-3 min)
#   make verify-red-coast QUICK=1    (skip the disruptive kill-switch/restart tests)
#
# Read-only except: briefly downs gluetun's tunnel interface, and restarts
# gluetun (+ its namespace members) via compose.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE=(docker compose -f "$REPO/stacks/red-coast/compose.yaml")
IPSVC="https://ipinfo.io"
QUICK="${QUICK:-0}"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'
FAILS=0
pass() { printf "${GREEN}  ✓ %s${NC}\n" "$1"; }
fail() { printf "${RED}  ✗ %s${NC}\n" "$1"; FAILS=$((FAILS + 1)); }
info() { printf "${CYAN}  - %s${NC}\n" "$1"; }
step() { printf "${YELLOW}%s${NC}\n" "$1"; }

wait_healthy() {  # wait_healthy <seconds>
  local s
  for _ in $(seq 1 "$1"); do
    s=$(docker inspect -f '{{.State.Health.Status}}' gluetun 2>/dev/null || echo missing)
    [ "$s" = healthy ] && return 0
    sleep 1
  done
  return 1
}

qbt_ip() { docker exec qbittorrent curl -s -m 8 "$IPSVC/ip" 2>/dev/null || true; }

# Docker's health status lags (it can still read "healthy" right after the
# tunnel drops), so recovery is judged by actual egress from qBittorrent.
wait_egress() {  # wait_egress <seconds> -> prints the exit IP once traffic flows
  local end=$((SECONDS + $1)) ip
  while [ "$SECONDS" -lt "$end" ]; do
    ip=$(qbt_ip)
    [ -n "$ip" ] && { printf '%s' "$ip"; return 0; }
    sleep 3
  done
  return 1
}

# ------------------------------------------------------------------------------
step "1. Tunnel up"
if wait_healthy 120; then pass "gluetun is healthy"; else
  fail "gluetun not healthy after 120s — check: docker logs gluetun"; exit 1; fi
for c in qbittorrent flaresolverr; do
  [ "$(docker inspect -f '{{.State.Running}}' $c 2>/dev/null)" = true ] \
    && pass "$c running in gluetun's namespace" || fail "$c not running"
done

# ------------------------------------------------------------------------------
step "2. Exit IP differs from home IP"
HOME_IP=$(curl -s -m 8 "$IPSVC/ip" || true)
VPN_JSON=$(docker exec qbittorrent curl -s -m 8 "$IPSVC/json" || true)
VPN_IP=$(printf '%s' "$VPN_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("ip",""))' 2>/dev/null || true)
info "home: ${HOME_IP:-?}   vpn: ${VPN_IP:-?}  ($(printf '%s' "$VPN_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("city",""), d.get("country",""), "-", d.get("org",""))' 2>/dev/null || true))"
if [ -n "$VPN_IP" ] && [ "$VPN_IP" != "$HOME_IP" ]; then pass "qBittorrent egresses via the VPN"; else fail "qBittorrent exit IP is home IP or unreachable"; fi

# ------------------------------------------------------------------------------
step "3. DNS stays inside the tunnel"
NS=$(docker exec qbittorrent awk '/^nameserver/{print $2; exit}' /etc/resolv.conf)
[ "$NS" = "127.0.0.1" ] && pass "resolver is gluetun's local DNS (127.0.0.1)" || fail "resolver is $NS (expected 127.0.0.1)"
if docker exec qbittorrent sh -c 'nslookup -timeout=3 example.com 1.1.1.1 >/dev/null 2>&1 || dig +time=3 @1.1.1.1 example.com >/dev/null 2>&1'; then
  info "direct DNS to 1.1.1.1 answered (allowed: it rides the tunnel, not the LAN)"
fi

# ------------------------------------------------------------------------------
step "4. qBittorrent bound to the tunnel interface"
set -a; . "$REPO/stacks/red-coast/.env"; set +a
JAR=$(mktemp); trap 'rm -f "$JAR"' EXIT
GIP=$(docker inspect -f '{{(index .NetworkSettings.Networks "media_net").IPAddress}}' gluetun)
curl -s -c "$JAR" --data-urlencode "username=$QBT_USER" --data-urlencode "password=$QBT_PASS" "http://$GIP:8080/api/v2/auth/login" >/dev/null
PREFS=$(curl -s -b "$JAR" "http://$GIP:8080/api/v2/app/preferences")
IFACE=$(printf '%s' "$PREFS" | python3 -c 'import json,sys; print(json.load(sys.stdin)["current_network_interface"])' 2>/dev/null || echo "?")
[ "$IFACE" = tun0 ] && pass "network interface = tun0" || fail "network interface = '$IFACE' (run: make setup-red-coast)"
if [ "${VPN_PORT_FORWARDING:-off}" = on ]; then
  FWD=$(docker exec gluetun cat /tmp/gluetun/forwarded_port 2>/dev/null || true)
  LP=$(printf '%s' "$PREFS" | python3 -c 'import json,sys; print(json.load(sys.stdin)["listen_port"])')
  [ -n "$FWD" ] && [ "$FWD" = "$LP" ] && pass "forwarded port $FWD synced to qBittorrent" || fail "forwarded port '$FWD' != qBittorrent listen_port '$LP'"
else
  info "port forwarding off (provider ${VPN_PROVIDER:-?}) — qBittorrent will show 'firewalled'"
fi

# ------------------------------------------------------------------------------
step "5. Prowlarr's indexer path + FlareSolverr exit via the VPN"
P_IP=$(docker exec prowlarr curl -s -m 10 -x http://gluetun:8888 "$IPSVC/ip" || true)
[ -n "$P_IP" ] && [ "$P_IP" = "$VPN_IP" ] && pass "gluetun HTTP proxy exits at $P_IP" || fail "HTTP proxy exit '$P_IP' != VPN '$VPN_IP'"
F_OUT=$(docker exec prowlarr curl -s -m 70 -H 'Content-Type: application/json' \
  -d "{\"cmd\":\"request.get\",\"url\":\"$IPSVC/ip\",\"maxTimeout\":60000}" http://gluetun:8191/v1 || true)
case "$F_OUT" in *"$VPN_IP"*) pass "FlareSolverr's browser exits at the VPN IP" ;; *) fail "FlareSolverr did not report the VPN IP" ;; esac

if [ "$QUICK" = 1 ]; then
  info "QUICK=1: skipping live kill-switch and restart-recovery tests"
else
# ------------------------------------------------------------------------------
step "6. LIVE kill switch: pull the tunnel interface, then try to leak"
docker exec gluetun ip link set tun0 down
LEAK=$(qbt_ip)
if [ -z "$LEAK" ]; then pass "no egress with the tunnel down"; else
  if [ "$LEAK" = "$HOME_IP" ]; then fail "LEAK: qBittorrent reached the internet as HOME IP $LEAK"; else
    info "got $LEAK — gluetun already re-established the tunnel (still not home IP)"; pass "no home-IP leak"; fi
fi
info "waiting for gluetun's watchdog to rebuild the tunnel..."
RECOVERED=$(wait_egress 120 || true)  # may be a different server/IP than before
if [ -n "$RECOVERED" ] && [ "$RECOVERED" != "$HOME_IP" ]; then pass "tunnel recovered on its own (exit $RECOVERED)"; else
  fail "tunnel did not recover — run: make restart STACK=red-coast"; fi

# ------------------------------------------------------------------------------
step "7. Namespace recovery after a gluetun restart"
"${COMPOSE[@]}" restart gluetun >/dev/null 2>&1
sleep 5   # compose restarts the dependents once gluetun is healthy (depends_on.restart: true)
AFTER=$(wait_egress 150 || true)
if [ -n "$AFTER" ] && [ "$AFTER" != "$HOME_IP" ]; then pass "qBittorrent rejoined the new namespace (exit $AFTER)"; else
  fail "qBittorrent orphaned after gluetun restart — run: make restart STACK=red-coast"; fi
fi

# ------------------------------------------------------------------------------
echo
if [ "$FAILS" -eq 0 ]; then printf "${GREEN}✓ red-coast VPN verified${NC}\n"; else
  printf "${RED}✗ %d check(s) failed${NC}\n" "$FAILS"; exit 1; fi
