"""HTTP views bridging the store panel to the ha-apps CLI."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import subprocess

from datetime import timedelta
from homeassistant.const import __version__
from http import HTTPStatus
from pathlib import Path

from aiohttp import web
from homeassistant import config_entries
from homeassistant.auth import jwt_wrapper
from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant

from .const import CLI_CMD, LOCAL_REPO_DIR, REPOS_DIR


def _addon_dir(repo: str, slug: str) -> Path | None:
    """Repo-cached add-on directory; local add-ons live outside REPOS_DIR."""
    for base in (Path(REPOS_DIR) / repo / slug,
                 Path(LOCAL_REPO_DIR) / slug):
        if base.is_dir():
            return base
    return None


def _find_icon(base: Path) -> Path | None:
    for name in ("icon.png", "logo.png"):
        icon = base / name
        if icon.is_file():
            return icon
    return None


def _readme_markdown(base: Path) -> tuple[str, str] | None:
    for name in ("DOCS.md", "README.md", "readme.md"):
        doc = base / name
        if doc.is_file():
            return name, doc.read_text(errors="replace")
    return None


def _raw_target(base: Path, path: str) -> Path | str | None:
    """Resolved path inside base; 'bad' on traversal, None when missing."""
    base_r = base.resolve()
    target = (base_r / path).resolve()
    if not str(target).startswith(str(base_r) + "/"):
        return "bad"
    return target if target.is_file() else None

_LOGGER = logging.getLogger(__name__)

PANEL_JS = Path(__file__).parent / "panel" / "panel.js"
ACTION_TIMEOUT = 900
LIST_TIMEOUT = 60
# cold-cache registry manifest inspects can exceed LIST_TIMEOUT
INFO_TIMEOUT = 180


def _is_admin(request: web.Request) -> bool:
    user = request.get("hass_user")
    return user is not None and user.is_admin


def _forbidden():
    return web.json_response(
        {"error": "admin required"}, status=HTTPStatus.FORBIDDEN
    )


STUB_DIR = Path(os.environ.get("HA_APPS_DIR", "/var/lib/ha_apps")) / "stub"
LEGACY_TOKEN_FILE = STUB_DIR / "token.json"
TOKENS_FILE = STUB_DIR / "tokens.json"
# signed icon/raw URLs are cached by the panel in sessionStorage, so a
# short TTL would break cards until the next list fetch — keep it a day
SIGN_TTL = timedelta(hours=24)


def _read_tokens() -> dict:
    """{ha_url, addons: {slug: {stub_token, ha_token, refresh_token_id,
    homeassistant_api, auth_api}}} — the api flags live here (not in the
    add-on's rw-mounted /data) so a container cannot escalate itself."""
    try:
        data = json.loads(TOKENS_FILE.read_text())
    except (OSError, ValueError):
        return {"addons": {}}
    if not isinstance(data.get("addons"), dict):
        data["addons"] = {}
    return data


def _write_tokens(tokens: dict) -> None:
    TOKENS_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(
        TOKENS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
    )
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(tokens))


def _legacy_token() -> str | None:
    try:
        data = json.loads(LEGACY_TOKEN_FILE.read_text())
    except (OSError, ValueError):
        return None
    token = data.get("token")
    return token if isinstance(token, str) and token else None


def _delete_legacy_token() -> None:
    try:
        LEGACY_TOKEN_FILE.unlink()
    except OSError:
        pass


async def _ensure_addon_token(request, slug: str, addon: dict) -> bool:
    """Per-add-on HA access token: the supervisor stub maps the add-on's
    own stub token to this token when it proxies /core/api calls.
    Only minted when the add-on declares homeassistant_api or auth_api.
    The declared flags are stored in the tokens.json entry — the stub
    gates proxying on them since /data/addon_meta.json is writable by
    the add-on itself. Returns True when a fresh token was minted."""
    hass = request.app["hass"]
    tokens = await hass.async_add_executor_job(_read_tokens)
    declared = {
        "homeassistant_api": bool(addon.get("homeassistant_api")),
        "auth_api": bool(addon.get("auth_api")),
    }
    entry = tokens["addons"].get(slug)
    if not (declared["homeassistant_api"] or declared["auth_api"]):
        if entry is not None:
            await _revoke_addon_token(hass, slug, entry)
        return False
    if entry is not None:
        # existing identity: keep the stored flags in sync with the
        # catalog (upgrades can change declarations)
        if any(entry.get(k) != v for k, v in declared.items()):
            entry.update(declared)
            await hass.async_add_executor_job(_write_tokens, tokens)
        return False
    user = request.get("hass_user")
    if user is None:
        return False
    client_name = f"ha-apps add-on {slug}"
    # a long-lived refresh token with the same client_name may survive a
    # CLI-side removal — HA allows only one per name, so retire it first
    for t in list(user.refresh_tokens.values()):
        if (
            t.client_name == client_name
            and t.token_type == TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
        ):
            hass.auth.async_remove_refresh_token(t)
    refresh = await hass.auth.async_create_refresh_token(
        user,
        client_name=client_name,
        token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
        access_token_expiration=timedelta(days=3650),
    )
    tokens["addons"][slug] = {
        "stub_token": secrets.token_hex(16),
        "ha_token": hass.auth.async_create_access_token(refresh),
        "refresh_token_id": refresh.id,
        **declared,
    }
    await hass.async_add_executor_job(_write_tokens, tokens)
    _LOGGER.info(
        "[HA_APPS] minted HA API token for add-on %s (user %s)",
        slug, user.name,
    )
    return True


async def _revoke_addon_token(
    hass: HomeAssistant, slug: str, entry: dict | None = None
) -> None:
    """Drop the add-on's stub identity and revoke its refresh token.
    `entry` can be passed when the caller read it before the CLI remove
    already dropped the tokens.json entry."""
    if entry is None:
        tokens = await hass.async_add_executor_job(_read_tokens)
        entry = tokens["addons"].get(slug)
    if entry is None:
        return
    rt = hass.auth.async_get_refresh_token(entry["refresh_token_id"])
    if rt is not None:
        hass.auth.async_remove_refresh_token(rt)
    tokens = await hass.async_add_executor_job(_read_tokens)
    if tokens["addons"].pop(slug, None) is not None:
        await hass.async_add_executor_job(_write_tokens, tokens)
    _LOGGER.info("[HA_APPS] revoked HA API token of add-on %s", slug)


async def revoke_all_addon_tokens(hass: HomeAssistant) -> None:
    """Integration unload/removal: revoke every minted add-on token."""
    tokens = await hass.async_add_executor_job(_read_tokens)
    entries = list(tokens["addons"].values())
    for entry in entries:
        rt = hass.auth.async_get_refresh_token(entry["refresh_token_id"])
        if rt is not None:
            hass.auth.async_remove_refresh_token(rt)
    if entries:
        await hass.async_add_executor_job(_write_tokens, {"addons": {}})
        _LOGGER.info(
            "[HA_APPS] revoked %d add-on token(s)", len(entries)
        )


async def migrate_legacy_token(hass: HomeAssistant) -> None:
    """Revoke the pre-0.3 shared admin token and drop its file."""
    token = await hass.async_add_executor_job(_legacy_token)
    if token is None:
        return
    try:
        claims = await hass.async_add_executor_job(
            jwt_wrapper.unverified_hs256_token_decode, token
        )
        rt = hass.auth.async_get_refresh_token(claims["iss"])
    except Exception:  # noqa: BLE001 — unreadable token, drop the file
        rt = None
    if rt is not None:
        hass.auth.async_remove_refresh_token(rt)
        _LOGGER.info("[HA_APPS] revoked legacy shared add-on token")
    await hass.async_add_executor_job(_delete_legacy_token)


async def _run_cli(hass: HomeAssistant, timeout: int, *cli_args: str):
    """Run the ha-apps CLI in the executor; returns (rc, stdout, stderr)."""

    def _exec():
        try:
            env = dict(os.environ, HA_VERSION=__version__)
            proc = subprocess.run(
                [*CLI_CMD, *cli_args],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return 124, "", f"ha-apps timed out after {timeout}s"
        except OSError as err:
            return 127, "", f"ha-apps failed to start: {err}"
        return proc.returncode, proc.stdout, proc.stderr

    return await hass.async_add_executor_job(_exec)


async def _cli_json_response(hass, timeout, *cli_args):
    rc, out, err = await _run_cli(hass, timeout, *cli_args)
    if rc != 0:
        _LOGGER.warning("[HA_APPS] %s failed rc=%s: %s", cli_args, rc, err[:400])
        return web.json_response(
            {"error": err.strip() or out.strip() or f"rc={rc}"},
            status=HTTPStatus.INTERNAL_SERVER_ERROR,
        )
    try:
        return web.json_response(json.loads(out))
    except json.JSONDecodeError:
        return web.json_response({"output": out})


def _sign_icons(hass: HomeAssistant, addons: list | dict) -> None:
    """Icon <img> tags cannot send auth headers — hand out signed paths."""
    items = addons.values() if isinstance(addons, dict) else addons
    for addon in items:
        if icon := addon.get("icon"):
            addon["icon"] = async_sign_path(hass, icon, SIGN_TTL)


class HaAppsListView(HomeAssistantView):
    """GET /api/ha_apps/addons — catalog with install state."""

    url = "/api/ha_apps/addons"
    name = "api:ha_apps:addons"

    async def get(self, request: web.Request) -> web.Response:
        if not _is_admin(request):
            return _forbidden()
        rc, out, err = await _run_cli(
            request.app["hass"], LIST_TIMEOUT, "list", "--json"
        )
        if rc != 0:
            _LOGGER.warning("[HA_APPS] list failed rc=%s: %s", rc, err[:400])
            return web.json_response(
                {"error": err.strip() or out.strip() or f"rc={rc}"},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        addons = json.loads(out)
        _sign_icons(request.app["hass"], addons)
        return web.json_response(addons)


class HaAppsInfoView(HomeAssistantView):
    """GET /api/ha_apps/addon/{slug} — normalized add-on details."""

    url = "/api/ha_apps/addon/{slug}"
    name = "api:ha_apps:addon"

    async def get(self, request: web.Request, slug: str) -> web.Response:
        if not _is_admin(request):
            return _forbidden()
        rc, out, err = await _run_cli(
            request.app["hass"], INFO_TIMEOUT, "info", slug
        )
        if rc != 0:
            _LOGGER.warning("[HA_APPS] info failed rc=%s: %s", rc, err[:400])
            return web.json_response(
                {"error": err.strip() or out.strip() or f"rc={rc}"},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        addon = json.loads(out)
        _sign_icons(request.app["hass"], [addon])
        return web.json_response(addon)


class HaAppsOptionsView(HomeAssistantView):
    """GET/POST /api/ha_apps/addon/{slug}/options — read/update the
    running add-on's options. Writes go through the CLI config command,
    which restarts the container because add-ons only read options.json
    at boot."""

    url = "/api/ha_apps/addon/{slug}/options"
    name = "api:ha_apps:options"

    async def get(self, request: web.Request, slug: str) -> web.Response:
        if not _is_admin(request):
            return _forbidden()
        rc, out, err = await _run_cli(
            request.app["hass"], LIST_TIMEOUT, "config", slug
        )
        if rc != 0:
            return web.json_response(
                {"error": err.strip() or out.strip() or f"rc={rc}"},
                status=HTTPStatus.NOT_FOUND,
            )
        try:
            options = json.loads(out)
        except json.JSONDecodeError:
            options = {}
        return web.json_response({"options": options})

    async def post(self, request: web.Request, slug: str) -> web.Response:
        if not _is_admin(request):
            return _forbidden()
        body = await request.json()
        options = body.get("options")
        if not isinstance(options, dict) or not options:
            return web.json_response(
                {"error": "non-empty 'options' object required"},
                status=HTTPStatus.BAD_REQUEST,
            )
        cli_args = ["config", slug]
        for key, value in options.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(key)):
                return web.json_response(
                    {"error": f"bad option key {key!r}"},
                    status=HTTPStatus.BAD_REQUEST,
                )
            if value is None or isinstance(value, (list, dict)):
                continue  # scalars only — lists stay at their default
            cli_args += ["--option", f"{key}={value}"]
        if len(cli_args) == 2:
            return web.json_response(
                {"error": "no scalar option values given"},
                status=HTTPStatus.BAD_REQUEST,
            )
        rc, out, err = await _run_cli(
            request.app["hass"], ACTION_TIMEOUT, *cli_args
        )
        return web.json_response(
            {"ok": rc == 0, "output": (out + err).strip()},
            status=HTTPStatus.OK if rc == 0 else HTTPStatus.INTERNAL_SERVER_ERROR,
        )


class HaAppsActionView(HomeAssistantView):
    """POST /api/ha_apps/addon/{slug}/action — install/remove/start/stop/update."""

    url = "/api/ha_apps/addon/{slug}/action"
    name = "api:ha_apps:action"
    ACTIONS = {"install", "remove", "start", "stop", "update"}

    async def post(self, request: web.Request, slug: str) -> web.Response:
        if not _is_admin(request):
            return _forbidden()
        body = await request.json()
        action = body.get("action")
        if action not in self.ACTIONS:
            return web.json_response(
                {"error": f"unknown action {action!r}"},
                status=HTTPStatus.BAD_REQUEST,
            )
        hass = request.app["hass"]
        cli_args = [action, slug]
        if action == "remove" and body.get("purge"):
            cli_args.append("--purge")
        minted = False
        if action in ("install", "update"):
            addon = {}
            rc_i, out_i, _err_i = await _run_cli(
                hass, INFO_TIMEOUT, "info", slug
            )
            if rc_i == 0:
                try:
                    addon = json.loads(out_i)
                except json.JSONDecodeError:
                    addon = {}
            minted = await _ensure_addon_token(request, slug, addon)
        # the CLI remove drops the tokens.json entry itself — keep a
        # copy for the HA-side revoke afterwards
        token_entry = None
        if action == "remove":
            tokens = await hass.async_add_executor_job(_read_tokens)
            token_entry = tokens["addons"].get(slug)
        rc, out, err = await _run_cli(
            hass, ACTION_TIMEOUT, *cli_args
        )
        if rc != 0 and action == "install" and minted:
            # install never reached the container — retire the token
            await _revoke_addon_token(hass, slug)
        result = {"ok": rc == 0, "output": (out + err).strip()}
        if rc == 0 and action == "remove":
            await _revoke_addon_token(hass, slug, token_entry)
        if rc == 0 and action == "install":
            setup = await _auto_integrate(hass, slug)
            if setup:
                result["ha_integration"] = setup
        if rc == 0 and action in ("install", "remove", "update"):
            # sidebar panels + container IPs may have changed
            from .ingress import async_reconcile_panels, invalidate_caches

            invalidate_caches(hass)
            await async_reconcile_panels(hass)
        return web.json_response(
            result,
            status=HTTPStatus.OK if rc == 0 else HTTPStatus.INTERNAL_SERVER_ERROR,
        )


async def _auto_integrate(hass: HomeAssistant, slug: str):
    """Create the HA config entry a special installer declared, if any."""
    rc, out, err = await _run_cli(hass, INFO_TIMEOUT, "info", slug)
    if rc != 0:
        _LOGGER.warning(
            "[HA_APPS] post-install info %s failed rc=%s: %s", slug, rc, err[:400]
        )
        return None
    info = json.loads(out)
    spec = (info.get("special") or {}).get("ha_integration")
    if not spec:
        return None
    try:
        flow = await hass.config_entries.flow.async_init(
            spec["domain"],
            context={"source": config_entries.SOURCE_USER},
            data=spec["data"],
        )
    except Exception as err:  # noqa: BLE001 — report integration failure
        _LOGGER.warning("[HA_APPS] auto-integrate %s failed: %s", slug, err)
        return {"domain": spec["domain"], "ok": False, "reason": str(err)}
    _LOGGER.info("[HA_APPS] auto-integrate %s -> %s", slug, flow.get("type"))
    return {
        "domain": spec["domain"],
        "ok": flow.get("type") == "create_entry",
        "reason": flow.get("reason") or flow.get("type"),
    }


class HaAppsLogsView(HomeAssistantView):
    """GET /api/ha_apps/addon/{slug}/logs — container logs as text."""

    url = "/api/ha_apps/addon/{slug}/logs"
    name = "api:ha_apps:logs"

    async def get(self, request: web.Request, slug: str) -> web.Response:
        if not _is_admin(request):
            return _forbidden()
        rc, out, err = await _run_cli(
            request.app["hass"], LIST_TIMEOUT, "logs", slug, "--tail", "300"
        )
        if rc != 0:
            return web.json_response(
                {"error": err.strip() or f"rc={rc}"},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        return web.json_response({"logs": out + err})


class HaAppsStatusView(HomeAssistantView):
    """GET /api/ha_apps/status — disk space, catalog and install state."""

    url = "/api/ha_apps/status"
    name = "api:ha_apps:status"

    async def get(self, request: web.Request) -> web.Response:
        if not _is_admin(request):
            return _forbidden()
        return await _cli_json_response(
            request.app["hass"], LIST_TIMEOUT, "status", "--json"
        )


class HaAppsRefreshView(HomeAssistantView):
    """POST /api/ha_apps/catalog/refresh — git pull the add-on repos."""

    url = "/api/ha_apps/catalog/refresh"
    name = "api:ha_apps:refresh"

    async def post(self, request: web.Request) -> web.Response:
        if not _is_admin(request):
            return _forbidden()
        rc, out, err = await _run_cli(
            request.app["hass"], ACTION_TIMEOUT, "update-catalog"
        )
        return web.json_response(
            {"ok": rc == 0, "output": (out + err).strip()},
            status=HTTPStatus.OK if rc == 0 else HTTPStatus.INTERNAL_SERVER_ERROR,
        )


class HaAppsIconView(HomeAssistantView):
    """GET /api/ha_apps/icon/{repo}/{slug} — add-on icon from the repo cache.
    The panel loads it via signed URLs (async_sign_path) in <img> tags."""

    url = "/api/ha_apps/icon/{repo}/{slug}"
    name = "api:ha_apps:icon"

    async def get(self, request: web.Request, repo: str, slug: str) -> web.Response:
        if "/" in slug or ".." in slug or "/" in repo or ".." in repo:
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        hass = request.app["hass"]
        base = await hass.async_add_executor_job(_addon_dir, repo, slug)
        if base is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        icon = await hass.async_add_executor_job(_find_icon, base)
        if icon is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        return web.FileResponse(icon)


class HaAppsReadmeView(HomeAssistantView):
    """GET /api/ha_apps/readme/{repo}/{slug} — add-on README/DOCS markdown."""

    url = "/api/ha_apps/readme/{repo}/{slug}"
    name = "api:ha_apps:readme"

    async def get(self, request: web.Request, repo: str, slug: str) -> web.Response:
        if "/" in slug or ".." in slug or "/" in repo or ".." in repo:
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        hass = request.app["hass"]
        base = await hass.async_add_executor_job(_addon_dir, repo, slug)
        if base is None:
            return web.json_response({"markdown": ""})
        found = await hass.async_add_executor_job(_readme_markdown, base)
        if found is None:
            return web.json_response({"markdown": ""})
        name, markdown = found
        return web.json_response({"markdown": markdown, "doc": name})


class HaAppsRawView(HomeAssistantView):
    """GET /api/ha_apps/raw/{repo}/{slug}/{path} — files from the repo cache.
    Authenticated (default); the panel uses signed URLs in <img> tags."""

    url = "/api/ha_apps/raw/{repo}/{slug}/{path}"
    name = "api:ha_apps:raw"

    async def get(
        self, request: web.Request, repo: str, slug: str, path: str
    ) -> web.Response:
        if "/" in slug or ".." in slug or "/" in repo or ".." in repo:
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        hass = request.app["hass"]
        found = await hass.async_add_executor_job(_addon_dir, repo, slug)
        if found is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        target = await hass.async_add_executor_job(_raw_target, found, path)
        if target == "bad":
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        if target is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        if target.suffix == ".md":
            markdown = await hass.async_add_executor_job(
                lambda: target.read_text(errors="replace")
            )
            return web.Response(
                text=markdown,
                content_type="text/plain",
            )
        return web.FileResponse(target)


class HaAppsSignView(HomeAssistantView):
    """POST /api/ha_apps/sign — authSig'd raw-file URLs for the panel's
    README images (<img> tags cannot send auth headers)."""

    url = "/api/ha_apps/sign"
    name = "api:ha_apps:sign"
    MAX_PATHS = 64

    async def post(self, request: web.Request) -> web.Response:
        if not _is_admin(request):
            return _forbidden()
        body = await request.json()
        repo = str(body.get("repo") or "")
        slug = str(body.get("slug") or "")
        paths = body.get("paths") or []
        if (
            "/" in slug or ".." in slug or "/" in repo or ".." in repo
            or not isinstance(paths, list)
            or len(paths) > self.MAX_PATHS
        ):
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        hass = request.app["hass"]
        base = await hass.async_add_executor_job(_addon_dir, repo, slug)
        if base is None:
            return web.json_response({"urls": {}})
        urls = {}
        for p in paths:
            if (
                not isinstance(p, str)
                or not p
                or p.startswith(("/", "http:", "https:", "//", "data:"))
                or ".." in p.split("/")
            ):
                continue
            target = await hass.async_add_executor_job(_raw_target, base, p)
            if isinstance(target, Path):
                urls[p] = async_sign_path(
                    hass, f"/api/ha_apps/raw/{repo}/{slug}/{p}", SIGN_TTL
                )
        return web.json_response({"urls": urls})


class HaAppsPanelView(HomeAssistantView):
    """GET /api/ha_apps/panel.js — the custom panel web component."""

    url = "/api/ha_apps/panel.js"
    name = "api:ha_apps:panel"
    requires_auth = False  # static asset loaded by the HA frontend itself

    async def get(self, request: web.Request) -> web.Response:
        return web.FileResponse(
            PANEL_JS,
            headers={
                "Content-Type": "text/javascript",
                "Cache-Control": "no-cache",
            },
        )
