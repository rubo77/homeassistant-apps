"""HA Apps — Supervisor-free add-on store for Home Assistant Core."""

from __future__ import annotations

from homeassistant.components import frontend
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN, PANEL_JS_URL, PANEL_JS_VERSION, PANEL_URL_PATH
from .ingress import async_setup_ingress, async_teardown_ingress
from .http import (
    HaAppsActionView,
    HaAppsIconView,
    HaAppsInfoView,
    HaAppsListView,
    HaAppsLogsView,
    HaAppsOptionsView,
    HaAppsPanelView,
    HaAppsRawView,
    HaAppsReadmeView,
    HaAppsRefreshView,
    HaAppsSignView,
    HaAppsStatusView,
    migrate_legacy_token,
    revoke_all_addon_tokens,
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Register the store API views and the sidebar panel once."""
    if not isinstance(hass.data.get(DOMAIN), dict):
        hass.data[DOMAIN] = {}
        for view in (
            HaAppsListView,
            HaAppsInfoView,
            HaAppsActionView,
            HaAppsLogsView,
            HaAppsOptionsView,
            HaAppsStatusView,
            HaAppsRefreshView,
            HaAppsIconView,
            HaAppsReadmeView,
            HaAppsRawView,
            HaAppsSignView,
            HaAppsPanelView,
        ):
            hass.http.register_view(view())
        await migrate_legacy_token(hass)
    await async_setup_ingress(hass)
    frontend.async_register_built_in_panel(
        hass,
        component_name="custom",
        sidebar_title="Apps",
        sidebar_icon="mdi:puzzle",
        frontend_url_path=PANEL_URL_PATH,
        require_admin=True,
        update=True,
        config={
            "_panel_custom": {
                "name": "ha-apps-panel",
                "embed_iframe": False,
                "trust_external": False,
                "handle_safe_area": False,
                "module_url": f"{PANEL_JS_URL}?v={PANEL_JS_VERSION}",
            }
        },
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Remove the sidebar panel + add-on API tokens; views stay
    registered for the process."""
    frontend.async_remove_panel(hass, PANEL_URL_PATH, warn_if_unknown=False)
    await async_teardown_ingress(hass)
    await revoke_all_addon_tokens(hass)
    return True

