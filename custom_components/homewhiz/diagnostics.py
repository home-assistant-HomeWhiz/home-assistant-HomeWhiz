"""Diagnostics support for HomeWhiz Diagnostics."""

from __future__ import annotations

import json
from typing import Any, NoReturn

from aiohttp import web
from homeassistant.components import bluetooth
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.json import ExtendedJSONEncoder
from homeassistant.helpers.system_info import async_get_system_info
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_get_domain_setup_times

from .bluetooth import HomewhizBluetoothUpdateCoordinator
from .const import DOMAIN

REDACT_KEYS = {"applianceSerialNumber"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> NoReturn:
    """Send the diagnostics file without the other custom integrations.

    Home Assistant adds the list of all installed custom integrations to whatever
    is returned here. Raising the finished response skips that step, so the file is
    built here with the same blocks and only HomeWhiz in "custom_components".
    """
    system_info = dict(await async_get_system_info(hass))
    system_info["run_as_root"] = system_info.pop("user", None) == "root"

    integration = await async_get_integration(hass, DOMAIN)
    # Without the @ nobody is notified when the file is pasted into an issue.
    manifest = {
        **integration.manifest,
        "codeowners": [
            owner.lstrip("@") for owner in integration.manifest.get("codeowners", [])
        ],
    }

    payload = {
        "home_assistant": system_info,
        "custom_components": {
            DOMAIN: {
                "documentation": integration.documentation,
                "version": integration.version,
                "requirements": integration.requirements,
            }
        },
        "integration_manifest": manifest,
        "setup_times": async_get_domain_setup_times(hass, DOMAIN),
        "data": entry_diagnostics(hass, entry),
        "issues": [
            issue.to_json()
            for (domain, _), issue in ir.async_get(hass).issues.items()
            if domain == DOMAIN
        ],
    }
    filename = f"config_entry-{DOMAIN}-{entry.entry_id}.json"
    raise web.HTTPOk(
        text=json.dumps(payload, indent=2, cls=ExtendedJSONEncoder),
        content_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Return the HomeWhiz part of the diagnostics."""

    # Get all entities for this config entry
    entity_registry = er.async_get(hass)
    entities_data: dict[str, dict[str, Any]] = {}

    for entity_entry in er.async_entries_for_config_entry(
        entity_registry, entry.entry_id
    ):
        entity_id = entity_entry.entity_id
        state = hass.states.get(entity_id)

        entity_info: dict[str, Any] = {
            "entity_id": entity_id,
            "unique_id": entity_entry.unique_id,
            "platform": entity_entry.platform,
            "original_name": entity_entry.original_name,
            "disabled": entity_entry.disabled,
            "translation_key": entity_entry.translation_key,
        }

        if state:
            entity_info["state"] = state.state
            entity_info["attributes"] = dict(state.attributes)

        entities_data[entity_id] = entity_info

    appliance_info = entry.data.get("appliance_info") or {}
    redacted_appliance_info = async_redact_data(appliance_info, REDACT_KEYS)

    result: dict[str, Any] = {
        "data": entry.data["contents"],
        "appliance_info": redacted_appliance_info,
        "entities": entities_data,
    }

    # Include BLE RSSI for Bluetooth appliances.
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if isinstance(coordinator, HomewhizBluetoothUpdateCoordinator):
        service_info = bluetooth.async_last_service_info(
            hass, coordinator.address, connectable=True
        )
        result["bt_rssi"] = service_info.rssi if service_info else None

    return result
