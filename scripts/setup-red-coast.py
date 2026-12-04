#!/usr/bin/env python3
"""Wire up the red-coast stack via each app's API. Idempotent: safe to re-run.

  make setup-red-coast          (or: python3 scripts/setup-red-coast.py)

What it configures:
  Radarr/Sonarr  root folder, renaming on, qBittorrent download client
                 (gluetun:8080), ntfy health/grab/import notifications
  Prowlarr       Radarr + Sonarr apps, "vpn" tag with gluetun HTTP proxy +
                 FlareSolverr proxies, ntfy health notifications
  qBittorrent    WebUI password (from .env), save paths, bound to tun0, UPnP/LSD
                 off, host-header validation off (Caddy), categories
                 -> only when the VPN namespace is up; otherwise skipped.

Talks to the containers over media_net (the host is attached to that bridge),
so no ports are published. API keys are read from each app's config.xml.
Indexers are NOT added: pick them in Prowlarr and give each the "vpn" tag.
"""

import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ENV_FILE = REPO / "stacks/red-coast/.env"
DATA = Path("/mnt/data")
NTFY_URL = "http://ntfy:80"
NTFY_TOPIC = "red-coast"
VPN_TAG = "vpn"

GREEN, YELLOW, RED, CYAN, NC = "\033[0;32m", "\033[1;33m", "\033[0;31m", "\033[0;36m", "\033[0m"


def ok(msg): print(f"{GREEN}  ✓ {msg}{NC}")
def skip(msg): print(f"{CYAN}  - {msg}{NC}")
def warn(msg): print(f"{YELLOW}  ! {msg}{NC}")
def fail(msg): print(f"{RED}  ✗ {msg}{NC}"); sys.exit(1)


def read_env():
    env = {}
    for line in ENV_FILE.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def container_ip(name, network="media_net"):
    out = subprocess.run(
        ["docker", "inspect", "-f", f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}', name],
        capture_output=True, text=True)
    ip = out.stdout.strip()
    return ip if out.returncode == 0 and ip and ip != "<no value>" else None


def api_key(app):
    m = re.search(r"<ApiKey>([^<]+)</ApiKey>", (DATA / app / "config.xml").read_text())
    if not m:
        fail(f"no ApiKey in {app}/config.xml — has {app} started once?")
    return m.group(1)


class Arr:
    def __init__(self, name, port, version):
        ip = container_ip(name)
        if not ip:
            fail(f"{name} is not running on media_net")
        self.name, self.base = name, f"http://{ip}:{port}/api/{version}"
        self.key = api_key(name)

    def req(self, method, path, body=None, query=""):
        url = f"{self.base}/{path}{query}"
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(url, data=data, method=method,
                                   headers={"X-Api-Key": self.key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=120) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            fail(f"{self.name} {method} {path}: HTTP {e.code} {e.read()[:300]!r}")

    def get(self, path): return self.req("GET", path)

    def tag_id(self, label):
        for t in self.get("tag"):
            if t["label"] == label:
                return t["id"]
        return self.req("POST", "tag", {"label": label})["id"]

    def ensure_provider(self, kind, name, implementation, fields, extra=None):
        """Create or update a provider (downloadclient/notification/applications/...)."""
        existing = next((p for p in self.get(kind) if p["name"] == name), None)
        if existing:
            body = existing
        else:
            schema = next((s for s in self.get(f"{kind}/schema") if s["implementation"] == implementation), None)
            if not schema:
                fail(f"{self.name}: no {implementation} in {kind}/schema")
            body = schema
        body["name"] = name
        body.update(extra or {})
        have = {f["name"] for f in body["fields"]}
        missing = set(fields) - have
        if missing:
            fail(f"{self.name} {implementation}: unknown fields {sorted(missing)}")
        for f in body["fields"]:
            if f["name"] in fields:
                f["value"] = fields[f["name"]]
        # forceSave: downstream (e.g. qBittorrent behind a down VPN) may be
        # unreachable right now; the app's own health check will flag it.
        if existing:
            self.req("PUT", f"{kind}/{existing['id']}", body, "?forceSave=true")
            ok(f"{self.name}: {kind} '{name}' updated")
        else:
            self.req("POST", kind, body, "?forceSave=true")
            ok(f"{self.name}: {kind} '{name}' created")


def setup_arr(arr, root, category_field, category, rename_field, qbt, qbt_up):
    if not any(r["path"] == root for r in arr.get("rootfolder")):
        arr.req("POST", "rootfolder", {"path": root})
        ok(f"{arr.name}: root folder {root}")
    else:
        skip(f"{arr.name}: root folder {root} exists")

    naming = arr.get("config/naming")
    if not naming.get(rename_field):
        naming[rename_field] = True
        arr.req("PUT", f"config/naming/{naming['id']}", naming)
        ok(f"{arr.name}: renaming enabled")
    else:
        skip(f"{arr.name}: renaming already enabled")

    if qbt_up:  # the *arrs refuse to save a client they cannot reach
        arr.ensure_provider("downloadclient", "qBittorrent (VPN)", "QBittorrent", {
            "host": "gluetun", "port": 8080, "useSsl": False,
            "username": qbt["user"], "password": qbt["pass"],
            category_field: category,
        }, {"enable": True, "protocol": "torrent", "priority": 1})
    else:
        warn(f"{arr.name}: qBittorrent not reachable — download client skipped (re-run later)")

    arr.ensure_provider("notification", "ntfy", "Ntfy", {
        "serverUrl": NTFY_URL, "topics": [NTFY_TOPIC],
    }, {"onGrab": True, "onDownload": True, "onUpgrade": True,
        "onHealthIssue": True, "onHealthRestored": True, "includeHealthWarnings": True})


def vpn_healthy():
    out = subprocess.run(["docker", "inspect", "-f", "{{.State.Health.Status}}", "gluetun"],
                         capture_output=True, text=True)
    return out.stdout.strip() == "healthy"


def setup_prowlarr(prowlarr, radarr, sonarr):
    tag = prowlarr.tag_id(VPN_TAG)
    if vpn_healthy():  # Prowlarr test-fetches an external URL through each proxy
        prowlarr.ensure_provider("indexerProxy", "gluetun HTTP proxy", "Http", {
            "host": "gluetun", "port": 8888, "username": "", "password": "",
        }, {"tags": [tag]})
        prowlarr.ensure_provider("indexerProxy", "FlareSolverr (VPN)", "FlareSolverr", {
            "host": "http://gluetun:8191/", "requestTimeout": 60,
        }, {"tags": [tag]})
    else:
        warn("prowlarr: VPN not up — indexer proxies skipped (re-run once gluetun is healthy)")
    for app, port, impl in ((radarr, 7878, "Radarr"), (sonarr, 8989, "Sonarr")):
        prowlarr.ensure_provider("applications", impl, impl, {
            "prowlarrUrl": "http://prowlarr:9696",
            "baseUrl": f"http://{app.name}:{port}",
            "apiKey": app.key,
        }, {"syncLevel": "fullSync"})
    prowlarr.ensure_provider("notification", "ntfy", "Ntfy", {
        "serverUrl": NTFY_URL, "topics": [NTFY_TOPIC],
    }, {"onHealthIssue": True, "onHealthRestored": True, "includeHealthWarnings": True})


def setup_qbittorrent(qbt):
    ip = container_ip("gluetun")
    running = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", "qbittorrent"],
                             capture_output=True, text=True).stdout.strip() == "true"
    if not ip or not running:
        warn("qBittorrent/gluetun not running — skipping qBittorrent setup (re-run once the VPN is up)")
        return False
    base = f"http://{ip}:8080/api/v2"
    jar = CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def post(path, data):
        r = urllib.request.Request(f"{base}/{path}", data=urllib.parse.urlencode(data).encode(),
                                   headers={"Referer": f"http://{ip}:8080"})
        with opener.open(r, timeout=15) as resp:
            return resp.read().decode()

    def login(password):
        # qBittorrent <5.2 answers 200 "Ok."; 5.2+ answers 204 with no body.
        # Success is signalled reliably only by the session cookie (SID / QBT_SID_<port>).
        jar.clear()
        try:
            post("auth/login", {"username": qbt["user"], "password": password})
        except urllib.error.HTTPError:
            return False
        return any("SID" in c.name for c in jar)

    if login(qbt["pass"]):
        skip("qBittorrent: already using the .env password")
    else:
        logs = subprocess.run(["docker", "logs", "qbittorrent"], capture_output=True, text=True)
        temp = re.findall(r"temporary password is provided for this session: (\S+)", logs.stdout + logs.stderr)
        if not temp or not login(temp[-1]):
            fail("qBittorrent: neither the .env password nor the temporary password works")
        ok("qBittorrent: logged in with first-run temporary password")

    prefs = {
        "web_ui_username": qbt["user"], "web_ui_password": qbt["pass"],
        "web_ui_host_header_validation_enabled": False,  # behind Caddy
        "bypass_local_auth": False,
        "save_path": "/media/downloads", "temp_path_enabled": True,
        "auto_tmm_enabled": True,  # honour per-category save paths (movies/ vs tv/)
        "temp_path": "/media/downloads/incomplete",
        "current_network_interface": "tun0",  # never egress outside the tunnel
        "upnp": False, "lsd": False,
    }
    post("app/setPreferences", {"json": json.dumps(prefs)})
    ok("qBittorrent: preferences set (password, paths, tun0 binding, UPnP/LSD off)")

    for cat, path in (("radarr", "/media/downloads/movies"), ("tv-sonarr", "/media/downloads/tv")):
        try:
            post("torrents/createCategory", {"category": cat, "savePath": path})
            ok(f"qBittorrent: category {cat} -> {path}")
        except urllib.error.HTTPError as e:
            if e.code != 409:
                raise
            post("torrents/editCategory", {"category": cat, "savePath": path})
            skip(f"qBittorrent: category {cat} exists (path refreshed)")
    return True


def main():
    env = read_env()
    qbt = {"user": env.get("QBT_USER", "admin"), "pass": env.get("QBT_PASS", "")}
    if not qbt["pass"] or qbt["pass"].startswith("CHANGE_ME"):
        fail("set QBT_PASS in stacks/red-coast/.env")

    print(f"{YELLOW}Configuring red-coast...{NC}")
    radarr, sonarr, prowlarr = Arr("radarr", 7878, "v3"), Arr("sonarr", 8989, "v3"), Arr("prowlarr", 9696, "v1")
    qbt_up = setup_qbittorrent(qbt)  # first, so the *arr connection tests can pass
    setup_arr(radarr, "/media/movies", "movieCategory", "radarr", "renameMovies", qbt, qbt_up)
    setup_arr(sonarr, "/media/tv", "tvCategory", "tv-sonarr", "renameEpisodes", qbt, qbt_up)
    setup_prowlarr(prowlarr, radarr, sonarr)
    print(f"{GREEN}✓ red-coast configured{NC}")


if __name__ == "__main__":
    main()
