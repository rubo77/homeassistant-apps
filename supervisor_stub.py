#!/usr/bin/env python3
# Minimal Supervisor API stub for ha-apps: answers the HTTP endpoints
# add-on s6-overlay boot scripts (bashio) call on http://supervisor so
# they can start without a real Supervisor. Runs inside the
# ha_apps_supervisor-stub container on the ha_apps_net docker network,
# reachable as "supervisor".
#
# Per-caller add-on options are resolved by reverse-DNS of the client IP
# on the docker network (ha_apps_<slug>) -> /ha_apps_data/<slug>/
# options.json, which the installer seeds from the add-on's config.yaml
# defaults. Everything else returns generic, valid-looking data.
# Deployed by dev/deploy-ha-apps.sh to /usr/local/lib/ha-apps/.

import hmac
import json
import socket
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

DATA_DIR = Path("/ha_apps_data")
TOKENS_FILE = Path("/ha_apps_stub/tokens.json")

INFO = {
    "supervisor": "stub",
    "homeassistant": "ha-apps",
    "hassos": None,
    "docker": "ha-apps",
    "hostname": "ha-apps",
    "operating_system": "Debian",
    "machine": "generic-x86-64",
    "arch": "amd64",
    "supported": True,
    "supported_arch": ["amd64", "aarch64", "armv7", "armhf", "i386"],
    "channel": "stable",
    "logging": "info",
    "timezone": "Europe/Berlin",
    "version": "stub",
    "version_latest": "stub",
    "features": [],
}


def _default_ha_url():
    # the docker bridge gateway is the host; HA binds 0.0.0.0:8123
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            f = line.split()
            if f[1] == "00000000" and int(f[3], 16) & 1:
                gw = socket.inet_ntoa(bytes.fromhex(f[2])[::-1])
                return f"http://{gw}:8123"
    except (OSError, IndexError):
        pass
    return "http://172.17.0.1:8123"


def _tokens():
    """(addons map, ha_url) — written by the integration on the host;
    re-read per request so minted/revoked tokens apply immediately."""
    try:
        d = json.loads(TOKENS_FILE.read_text())
        return d.get("addons") or {}, d.get("ha_url") or _default_ha_url()
    except (OSError, json.JSONDecodeError):
        return {}, _default_ha_url()


def _caller(token):
    """(slug, entry) of the add-on presenting this stub token, or None.
    The caller is identified by its own token, never by network IP —
    containers on ha_apps_net are untrusted neighbors."""
    if not token:
        return None, None
    addons, _url = _tokens()
    for slug, entry in addons.items():
        if hmac.compare_digest(token, entry.get("stub_token") or ""):
            return slug, entry
    return None, None


def _caller_meta(slug):
    """addon_meta.json of the calling add-on (api flags for gating)."""
    try:
        return json.loads((DATA_DIR / slug / "addon_meta.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def caller_slug(ip):
    """Container name (ha_apps_<slug>) of the calling add-on, or None."""
    try:
        name = socket.gethostbyaddr(ip)[0]
    except (socket.herror, socket.gaierror, OSError):
        return None
    name = name.split(".")[0]
    return name.removeprefix("ha_apps_") or None


def caller_data(ip):
    """(slug, options, meta) of the calling add-on container."""
    slug = caller_slug(ip)
    options, meta = {}, {}
    if slug:
        for name, store in (("options.json", options := {}),
                            ("addon_meta.json", meta := {})):
            try:
                store.update(
                    json.loads((DATA_DIR / slug / name).read_text()))
            except (OSError, json.JSONDecodeError):
                pass
    return slug, options, meta


class Stub(BaseHTTPRequestHandler):
    def _deny(self, msg):
        body = json.dumps(
            {"result": "error", "message": msg}
        ).encode()
        self.send_response(403)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reply(self, data=None, code=200):
        body = json.dumps(
            {"result": "ok", "data": data if data is not None else {}}
        ).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _route(self):
        path = self.path.split("?")[0].rstrip("/")
        ip = self.client_address[0]
        if path.endswith("/addons/self/info"):
            slug, options, meta = caller_data(ip)
            return {
                "name": meta.get("name") or slug or "ha-apps addon",
                "slug": slug or "unknown",
                "hostname": slug or "addon",
                "state": "started",
                "log_level": options.get("log_level", "info"),
                "options": options,
                "version": meta.get("version"),
                "version_latest": meta.get("version"),
                "ingress_port": meta.get("ingress_port"),
                "ingress": bool(meta.get("ingress_port")),
                "auto_update": False,
                "boot": "auto",
                "protected": True,
                "ip_address": ip,
                "network": {},
            }
        if path.endswith("/addons/self/options") or path.endswith(
            "/addons/self/options/config"
        ):
            return caller_data(ip)[1]
        if path.endswith("/addons/self/stats"):
            return {}
        if path in ("/info", "/core/info", "/supervisor/info", "/host/info",
                    "/os/info", "/resolution/info", "/network/info",
                    "/supervisor/ping"):
            return INFO
        return {}

    def _caller_token(self):
        """The add-on's own stub token from the request headers —
        bashio sends Authorization: Bearer; the real Supervisor also
        accepts X-Supervisor-Token/X-Hassio-Key."""
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return auth[7:]
        return (self.headers.get("X-Supervisor-Token")
                or self.headers.get("X-Hassio-Key"))

    def _proxy(self):
        """Forward core-API calls to the real HA. The Supervisor maps
        /core/api/* -> HA /api/*; add-ons with homeassistant_api call
        exactly that path, auth_api consumers go to /auth. Only proxied
        when the caller's own token maps to an add-on that declared the
        matching flag — every other caller falls back to stub answers."""
        path = self.path
        wants_api = path.startswith(("/api", "/core/api", "/auth"))
        slug, entry = _caller(self._caller_token())
        if not entry:
            if wants_api:
                self._deny("no add-on API token")
                return True
            return False
        meta = _caller_meta(slug)
        if path.startswith("/auth"):
            allowed = meta.get("auth_api")
        elif path.startswith(("/api", "/core/api")):
            allowed = meta.get("homeassistant_api")
        else:
            return False
        if not allowed:
            self._deny("add-on has no HA API access declared")
            return True
        if path.startswith("/core/api"):
            path = "/api" + path[len("/core/api"):]
        _addons, base = _tokens()
        body = None
        if self.command in ("POST", "PUT", "PATCH", "DELETE"):
            body = self.rfile.read(
                int(self.headers.get("Content-Length") or 0))
        req = urllib.request.Request(
            base + path, data=body, method=self.command,
            headers={
                "Authorization": f"Bearer {entry['ha_token']}",
                "Content-Type": self.headers.get("Content-Type")
                or "application/json",
            })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
                code = resp.status
                ctype = resp.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as err:
            data, code, ctype = err.read(), err.code, "application/json"
        except OSError as err:
            self._reply({"error": f"ha api unreachable: {err}"}, 502)
            return True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        return True

    def do_GET(self):
        if not self._proxy():
            self._reply(self._route())

    def do_POST(self):
        if not self._proxy():
            self._reply(self._route())

    def do_PUT(self):
        if not self._proxy():
            self._reply({})

    def do_PATCH(self):
        if not self._proxy():
            self._reply({})

    def do_DELETE(self):
        if not self._proxy():
            self._reply({})

    def log_message(self, fmt, *args):
        print(f"[stub] {self.client_address[0]} {fmt % args}", flush=True)


HTTPServer(("0.0.0.0", 80), Stub).serve_forever()
