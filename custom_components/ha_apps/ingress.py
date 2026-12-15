"""Ingress emulation: supervisor-compatible sessions, WS API, HTTP proxy.

Replicates the parts of the HAOS supervisor that the stock HA frontend
already knows how to talk to:

- WS ``supervisor/ingress/session`` creates a session bound to the HA
  user; the frontend stores it as the ``ingress_session`` cookie scoped
  to ``/api/hassio_ingress/`` and loads ``ingress_url`` in the iframe.
- WS ``supervisor/ingress/validate_session`` extends the session; when
  it fails the frontend silently creates a fresh one.
- WS ``supervisor/ingress/info`` describes the app panel target.
- The HTTP view proxies the iframe traffic to the add-on's ingress
  port on the container IP, authenticating via the session cookie and
  stamping the identity headers add-ons expect from the supervisor.

The add-on nginx ACLs trust exactly one source: the supervisor IP
172.30.32.2, which does not exist here. Rather than patching every
add-on, the host carries 172.30.32.2 as a loopback alias and the proxy
binds its outgoing connections to it (aiohttp local_addr). Connecting
directly to the container IP keeps the path NAT-free, so the container
sees the spoofed source and the stock ACL passes unmodified.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
import logging
import secrets
import time

import aiohttp
from aiohttp import ClientTimeout, ClientWebSocketResponse, hdrs, web
from aiohttp.helpers import must_be_empty_body
from aiohttp.web_exceptions import HTTPBadGateway, HTTPBadRequest, HTTPUnauthorized
from multidict import CIMultiDict
from yarl import URL

from homeassistant.components import frontend, websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.util.async_ import create_eager_task

try:  # HA >= 2026.10 validates schemas with probatio
    import probatio as vol
except ImportError:  # pragma: no cover - older HA cores
    import voluptuous as vol

from .const import CLI_CMD, DOMAIN

_LOGGER = logging.getLogger(__name__)

SUPERVISOR_IP = "172.30.32.2"
SESSION_TTL = 900  # seconds, sliding — same order as the supervisor's
COOKIE_NAME = "ingress_session"

ATTR_SLUG = "slug"
ATTR_SESSION = "session"

INIT_HEADERS_FILTER = {
    hdrs.CONTENT_LENGTH,
    hdrs.CONTENT_ENCODING,
    hdrs.TRANSFER_ENCODING,
    hdrs.ACCEPT_ENCODING,
    hdrs.SEC_WEBSOCKET_EXTENSIONS,
    hdrs.SEC_WEBSOCKET_PROTOCOL,
    hdrs.SEC_WEBSOCKET_VERSION,
    hdrs.SEC_WEBSOCKET_KEY,
    hdrs.COOKIE,  # the ingress session must never reach the add-on
}
RESPONSE_HEADERS_FILTER = {
    hdrs.TRANSFER_ENCODING,
    hdrs.CONTENT_LENGTH,
    hdrs.CONTENT_TYPE,
    hdrs.CONTENT_ENCODING,
}
# headers the supervisor is the only legitimate source of — a browser
# copy would be a trivial impersonation of any Home Assistant user
IDENTITY_HEADERS = {
    "x-remote-user-id",
    "x-remote-user-name",
    "x-remote-user-display-name",
}

MAX_WEBSOCKET_MESSAGE_SIZE = 16 * 1024 * 1024
MAX_SIMPLE_RESPONSE_SIZE = 4194000
MIN_COMPRESSED_SIZE = 128
DISABLED_TIMEOUT = ClientTimeout(total=None)

WS_TYPE_INGRESS_SESSION = "supervisor/ingress/session"
WS_TYPE_INGRESS_VALIDATE_SESSION = "supervisor/ingress/validate_session"
WS_TYPE_INGRESS_INFO = "supervisor/ingress/info"
WS_TYPE_SUPERVISOR_API = "supervisor/api"


def _store(hass: HomeAssistant) -> dict:
    return hass.data[DOMAIN].setdefault(
        "ingress", {"sessions": {}, "meta": {}, "ip_cache": {}, "panels": set()}
    )


def _sessions(hass: HomeAssistant) -> dict:
    return _store(hass)["sessions"]


def _create_session(hass: HomeAssistant, slug: str, user) -> str:
    token = secrets.token_hex(32)
    _sessions(hass)[token] = {
        "slug": slug,
        "user_id": user.id,
        "user_name": user.name or "",
        "expires": time.monotonic() + SESSION_TTL,
    }
    return token


def _validate_session(hass: HomeAssistant, token: str, slug: str | None = None):
    """Return the session when valid, extending it; None otherwise."""
    session = _sessions(hass).get(token)
    if session is None:
        return None
    if session["expires"] < time.monotonic():
        del _sessions(hass)[token]
        return None
    if slug is not None and session["slug"] != slug:
        return None
    session["expires"] = time.monotonic() + SESSION_TTL
    return session


async def async_setup_ingress(hass: HomeAssistant) -> None:
    """Register the ingress HTTP view, the WS API and the panel sync."""
    store = _store(hass)
    store["session_pool"] = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(local_addr=(SUPERVISOR_IP, 0))
    )
    hass.http.register_view(HaAppsIngressView(hass))
    websocket_api.async_register_command(hass, websocket_ingress_session)
    websocket_api.async_register_command(hass, websocket_ingress_validate_session)
    websocket_api.async_register_command(hass, websocket_ingress_info)
    websocket_api.async_register_command(hass, websocket_supervisor_api)
    await async_reconcile_panels(hass)


async def async_teardown_ingress(hass: HomeAssistant) -> None:
    pool = _store(hass).get("session_pool")
    if pool is not None:
        await pool.close()


def _cli_env_timeout() -> int:
    return 60


async def _fetch_meta(hass: HomeAssistant, slug: str) -> dict | None:
    """Ingress-relevant metadata for one installed add-on."""
    from .http import _run_cli  # avoid a cycle at module import time

    meta = _store(hass)["meta"]
    if slug in meta:
        return meta[slug]
    rc, out, err = await _run_cli(hass, _cli_env_timeout(), "info", slug)
    if rc != 0:
        _LOGGER.debug("[HA_APPS] ingress info %s rc=%s: %s", slug, rc, err[:200])
        return None
    try:
        import json

        addon = json.loads(out)
    except ValueError:
        return None
    entry = {
        "slug": slug,
        "name": addon.get("name", slug),
        "version": addon.get("version"),
        "ingress_port": addon.get("ingress_port"),
        "panel_icon": addon.get("panel_icon"),
        "panel_title": addon.get("panel_title"),
        "installed": bool(addon.get("installed")),
        "state": "started" if addon.get("state") == "running" else "stopped",
    }
    meta[slug] = entry
    return entry


def _docker_bin() -> str:
    """The HA systemd unit runs with a minimal PATH — resolve explicitly."""
    import shutil

    found = shutil.which("docker")
    if found:
        return found
    for cand in ("/usr/bin/docker", "/usr/local/bin/docker", "/snap/bin/docker"):
        import os

        if os.path.exists(cand):
            return cand
    return "docker"


async def _container_ip(hass: HomeAssistant, slug: str) -> str | None:
    """First docker bridge IP of the add-on container, cached per slug."""
    cache = _store(hass)["ip_cache"]
    if slug in cache:
        return cache[slug]

    def _inspect() -> str | None:
        import subprocess

        try:
            proc = subprocess.run(
                [
                    _docker_bin(),
                    "inspect",
                    "-f",
                    "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
                    f"ha_apps_{slug}",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        parts = proc.stdout.split()
        return parts[0] if parts else None

    ip = await hass.async_add_executor_job(_inspect)
    if ip:
        cache[slug] = ip
    return ip


def invalidate_caches(hass: HomeAssistant, slug: str | None = None) -> None:
    """Drop cached container IPs/metadata after install/remove/recreate."""
    store = _store(hass)
    if slug is None:
        store["ip_cache"].clear()
        store["meta"].clear()
    else:
        store["ip_cache"].pop(slug, None)
        store["meta"].pop(slug, None)


async def async_reconcile_panels(hass: HomeAssistant) -> None:
    """Register one 'app' sidebar panel per installed ingress add-on."""
    from .http import _run_cli

    store = _store(hass)
    rc, out, err = await _run_cli(hass, _cli_env_timeout(), "list", "--json")
    if rc != 0:
        _LOGGER.debug("[HA_APPS] panel reconcile: list rc=%s: %s", rc, err[:200])
        return
    import json

    try:
        addons = json.loads(out)
    except ValueError:
        return
    wanted = {}
    for addon in addons:
        if not (addon.get("installed") and addon.get("ingress_port")):
            continue
        slug = addon["slug"]
        wanted[slug] = addon
        store["meta"][slug] = {
            "slug": slug,
            "name": addon.get("name", slug),
            "version": addon.get("version"),
            "ingress_port": addon.get("ingress_port"),
            "panel_icon": addon.get("panel_icon"),
            "panel_title": addon.get("panel_title"),
            "installed": True,
            "state": "started" if addon.get("state") == "running" else "stopped",
        }

    registered = store["panels"]
    for slug in sorted(wanted.keys() - registered):
        addon = wanted[slug]
        frontend.async_register_built_in_panel(
            hass,
            component_name="app",
            sidebar_title=addon.get("panel_title") or addon.get("name") or slug,
            sidebar_icon=addon.get("panel_icon") or "mdi:puzzle",
            frontend_url_path=slug,
            require_admin=True,
            update=True,
            config={"addon": slug},
        )
        registered.add(slug)
    for slug in sorted(registered - wanted.keys()):
        frontend.async_remove_panel(
            hass, slug, warn_if_unknown=False
        )
        registered.discard(slug)


class HaAppsIngressView(HomeAssistantView):
    """Proxy /api/hassio_ingress/<slug>/<path> to the add-on ingress port."""

    name = "api:ha_apps:ingress"
    url = "/api/hassio_ingress/{slug}/{path:.*}"
    requires_auth = False  # the ingress_session cookie is the auth

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def _resolve(
        self, slug: str
    ) -> tuple[dict, str] | tuple[None, None]:
        meta = await _fetch_meta(self._hass, slug)
        if not meta or not meta.get("ingress_port"):
            return None, None
        ip = await _container_ip(self._hass, slug)
        if not ip:
            return None, None
        return meta, ip

    async def _handle(
        self, request: web.Request, slug: str, path: str
    ) -> web.Response | web.StreamResponse | web.WebSocketResponse:
        token = request.cookies.get(COOKIE_NAME, "")
        session = _validate_session(self._hass, token, slug)
        if session is None:
            raise HTTPUnauthorized
        meta, ip = await self._resolve(slug)
        if meta is None:
            raise HTTPBadGateway
        try:
            target = URL(f"http://{ip}:{meta['ingress_port']}/{path}")
        except ValueError as err:
            raise HTTPBadRequest from err

        try:
            if _is_websocket(request):
                return await self._handle_websocket(request, slug, session, target)
            return await self._handle_request(request, slug, session, target)
        except aiohttp.ClientError as err:
            _LOGGER.debug("ingress error %s/%s: %s", slug, path, err)
            # the container may have been recreated with a new IP — retry once
            invalidate_caches(self._hass, slug)
            raise HTTPBadGateway from None

    get = _handle
    post = _handle
    put = _handle
    delete = _handle
    patch = _handle
    options = _handle
    head = _handle

    def _pool(self) -> aiohttp.ClientSession:
        return _store(self._hass)["session_pool"]

    async def _handle_websocket(
        self, request: web.Request, slug: str, session: dict, url: URL
    ) -> web.WebSocketResponse:
        req_protocols: Iterable[str]
        if hdrs.SEC_WEBSOCKET_PROTOCOL in request.headers:
            req_protocols = [
                str(proto.strip())
                for proto in request.headers[hdrs.SEC_WEBSOCKET_PROTOCOL].split(",")
            ]
        else:
            req_protocols = ()

        ws_server = web.WebSocketResponse(
            protocols=req_protocols,
            autoclose=False,
            autoping=False,
            max_msg_size=MAX_WEBSOCKET_MESSAGE_SIZE,
        )
        await ws_server.prepare(request)

        source_header = _init_header(request, slug, session)
        if request.query_string:
            url = url.with_query(request.query_string)

        try:
            async with self._pool().ws_connect(
                url,
                headers=source_header,
                protocols=req_protocols,
                autoclose=False,
                autoping=False,
                max_msg_size=MAX_WEBSOCKET_MESSAGE_SIZE,
            ) as ws_client:
                await asyncio.wait(
                    [
                        create_eager_task(_websocket_forward(ws_server, ws_client)),
                        create_eager_task(_websocket_forward(ws_client, ws_server)),
                    ],
                    return_when=asyncio.FIRST_COMPLETED,
                )
        except TimeoutError:
            _LOGGER.warning("websocket proxy to %s timed out", slug)

        return ws_server

    async def _handle_request(
        self, request: web.Request, slug: str, session: dict, url: URL
    ) -> web.Response | web.StreamResponse:
        source_header = _init_header(request, slug, session)

        async with self._pool().request(
            request.method,
            url,
            headers=source_header,
            params=request.query,
            allow_redirects=False,
            data=request.content if request.method != "GET" else None,
            timeout=DISABLED_TIMEOUT,
            skip_auto_headers={hdrs.CONTENT_TYPE},
        ) as result:
            headers = _response_header(result)

            if maybe_content_type := result.headers.get(hdrs.CONTENT_TYPE):
                content_type: str = (maybe_content_type.partition(";"))[0].strip()
            else:
                content_type = "application/octet-stream"

            if must_be_empty_body(request.method, result.status):
                if maybe_content_type:
                    headers[hdrs.CONTENT_TYPE] = content_type
                return web.Response(headers=headers, status=result.status)

            content_length_int = 0
            content_length = result.headers.get(hdrs.CONTENT_LENGTH, None)
            if (
                content_length is not None
                and (content_length_int := int(content_length))
                <= MAX_SIMPLE_RESPONSE_SIZE
            ):
                body = await result.read()
                return web.Response(
                    headers=headers,
                    status=result.status,
                    content_type=content_type,
                    body=body,
                )

            response = web.StreamResponse(status=result.status, headers=headers)
            response.content_type = content_type
            try:
                await response.prepare(request)
                async for data, _ in result.content.iter_chunks():
                    await response.write(data)
            except (
                aiohttp.ClientError,
                aiohttp.ClientPayloadError,
                ConnectionResetError,
                ConnectionError,
            ) as err:
                _LOGGER.debug("stream error %s: %s", slug, err)

            return response


def _init_header(request: web.Request, slug: str, session: dict) -> CIMultiDict:
    """Forwarded headers: client headers minus hop/auth, plus identity."""
    headers = CIMultiDict(
        (name, value)
        for name, value in request.headers.items()
        if name not in INIT_HEADERS_FILTER
        and name.lower() not in IDENTITY_HEADERS
    )
    headers["X-Ingress-Path"] = f"/api/hassio_ingress/{slug}"
    headers["X-Forwarded-Prefix"] = f"/api/hassio_ingress/{slug}"
    headers["X-Remote-User-Id"] = session["user_id"]
    headers["X-Remote-User-Name"] = session["user_name"]
    headers["X-Remote-User-Display-Name"] = session["user_name"]

    forward_for = request.headers.get(hdrs.X_FORWARDED_FOR)
    peer = ""
    if request.transport and (
        peername := request.transport.get_extra_info("peername")
    ):
        peer = peername[0]
    headers[hdrs.X_FORWARDED_FOR] = (
        f"{forward_for}, {peer}" if forward_for else peer
    )

    if not (forward_host := request.headers.get(hdrs.X_FORWARDED_HOST)):
        forward_host = request.host
    headers[hdrs.X_FORWARDED_HOST] = forward_host

    forward_proto = request.headers.get(hdrs.X_FORWARDED_PROTO)
    headers[hdrs.X_FORWARDED_PROTO] = forward_proto or request.scheme
    return headers


def _response_header(response: aiohttp.ClientResponse) -> CIMultiDict:
    return CIMultiDict(
        (name, value)
        for name, value in response.headers.items()
        if name not in RESPONSE_HEADERS_FILTER
    )


def _is_websocket(request: web.Request) -> bool:
    headers = request.headers
    return bool(
        "upgrade" in headers.get(hdrs.CONNECTION, "").lower()
        and headers.get(hdrs.UPGRADE, "").lower() == "websocket"
    )


async def _websocket_forward(
    ws_from: web.WebSocketResponse | ClientWebSocketResponse,
    ws_to: web.WebSocketResponse | ClientWebSocketResponse,
) -> None:
    try:
        async for msg in ws_from:
            if msg.type is aiohttp.WSMsgType.TEXT:
                await ws_to.send_str(msg.data)
            elif msg.type is aiohttp.WSMsgType.BINARY:
                await ws_to.send_bytes(msg.data)
            elif msg.type is aiohttp.WSMsgType.PING:
                await ws_to.ping(msg.data)
            elif msg.type is aiohttp.WSMsgType.PONG:
                await ws_to.pong(msg.data)
            elif ws_to.closed:
                await ws_to.close(code=ws_to.close_code, message=msg.extra)  # type: ignore[arg-type]
    except RuntimeError:
        _LOGGER.debug("ingress websocket runtime error")
    except ConnectionResetError:
        _LOGGER.debug("ingress websocket connection reset")


def _ingress_url(slug: str) -> str:
    return f"/api/hassio_ingress/{slug}/"


@websocket_api.websocket_command(
    {
        vol.Required("type"): WS_TYPE_INGRESS_SESSION,
        vol.Required(ATTR_SLUG): str,
    }
)
@websocket_api.async_response
async def websocket_ingress_session(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Create an ingress session for the add-on, bound to the HA user."""
    if not connection.user.is_admin:
        connection.send_error(msg["id"], "unauthorized", "admin required")
        return
    slug = msg[ATTR_SLUG]
    meta = await _fetch_meta(hass, slug)
    if not meta or not meta.get("ingress_port"):
        connection.send_error(msg["id"], "unknown_addon", "no such ingress add-on")
        return
    session = _create_session(hass, slug, connection.user)
    connection.send_result(msg["id"], {ATTR_SESSION: session})


@websocket_api.websocket_command(
    {
        vol.Required("type"): WS_TYPE_INGRESS_VALIDATE_SESSION,
        vol.Required(ATTR_SESSION): str,
    }
)
@websocket_api.async_response
async def websocket_ingress_validate_session(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Validate and extend an ingress session."""
    if _validate_session(hass, msg[ATTR_SESSION]) is None:
        connection.send_error(msg["id"], "invalid_session", "session expired")
        return
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command(
    {
        vol.Required("type"): WS_TYPE_INGRESS_INFO,
        vol.Required(ATTR_SLUG): str,
    }
)
@websocket_api.async_response
async def websocket_ingress_info(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Describe the ingress app to the frontend panel."""
    slug = msg[ATTR_SLUG]
    meta = await _fetch_meta(hass, slug)
    if not meta:
        connection.send_error(msg["id"], "unknown_addon", "no such add-on")
        return
    connection.send_result(
        msg["id"],
        {
            "name": meta["name"],
            "slug": slug,
            "version": meta.get("version"),
            "state": meta.get("state"),
            "ingress_url": _ingress_url(slug) if meta.get("ingress_port") else None,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): WS_TYPE_SUPERVISOR_API,
        vol.Required("endpoint"): str,
        vol.Optional("method", default="GET"): str,
        vol.Optional("data"): object,
        vol.Optional("timeout"): object,
    }
)
@websocket_api.async_response
async def websocket_supervisor_api(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Minimal supervisor/api emulation — only /ingress/panels exists here.

    The frontend's navigation helper subscribes to it for sidebar metadata;
    everything else answers as absent rather than breaking the caller.
    """
    if msg["endpoint"] == "/ingress/panels" and msg["method"].lower() == "get":
        panels = {}
        for slug, meta in _store(hass)["meta"].items():
            if meta.get("ingress_port"):
                panels[slug] = {
                    "title": meta.get("panel_title") or meta["name"],
                    "icon": meta.get("panel_icon") or "mdi:puzzle",
                }
        connection.send_result(msg["id"], {"panels": panels})
        return
    connection.send_error(
        msg["id"], "unknown_endpoint", f"no supervisor endpoint {msg['endpoint']}"
    )
