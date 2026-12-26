"""Tests for the diagnostics download.

The file is fetched through the real Home Assistant view. The module relies on the
view passing a raised response on, so these tests fail if that ever changes.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from homeassistant import loader
from homeassistant.components.diagnostics import (
    _DIAGNOSTICS_DATA,
    DiagnosticsData,
    DownloadDiagnosticsView,
    _register_diagnostics_platform,
)
from homeassistant.components.http import KEY_HASS
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.http import KEY_AUTHENTICATED

from custom_components import homewhiz
from custom_components.homewhiz import diagnostics
from custom_components.homewhiz.const import DOMAIN

ENTRY_ID = "entry1"
FOREIGN = "some_other_integration"
APPLIANCE_INFO = {
    "id": 1,
    "applianceId": "appliance-id",
    "applianceSerialNumber": "secret-serial",
    "name": "Dryer",
    "model": "model",
}


def _entry(appliance_info: dict[str, Any] | None) -> Mock:
    entry = Mock()
    entry.entry_id = ENTRY_ID
    entry.domain = DOMAIN
    entry.data = {
        "contents": {"config": {"program": None}, "localization": {}},
        "appliance_info": appliance_info,
    }
    return entry


async def _hass(config_dir: Path, entry: Mock) -> HomeAssistant:
    hass = HomeAssistant(str(config_dir))
    loader.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    await er.async_load(hass, load_empty=True)
    await ir.async_load(hass, load_empty=True)
    for domain in (DOMAIN, FOREIGN):
        ir.async_create_issue(
            hass,
            domain,
            f"{domain}_issue",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="test",
        )

    path = Path(homewhiz.__file__).parent
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    own = loader.Integration(hass, "custom_components.homewhiz", path, manifest)
    foreign = loader.Integration(
        hass,
        f"custom_components.{FOREIGN}",
        path,
        {**manifest, "domain": FOREIGN, "name": FOREIGN},
    )
    hass.data[loader.DATA_CUSTOM_COMPONENTS] = {DOMAIN: own, FOREIGN: foreign}
    hass.config_entries = Mock()
    hass.config_entries.async_get_entry.return_value = entry
    return hass


async def _fetch(hass: HomeAssistant, handler: Any) -> tuple[dict[str, Any], Any]:
    hass.data[_DIAGNOSTICS_DATA] = DiagnosticsData()
    platform: Any = SimpleNamespace(async_get_config_entry_diagnostics=handler)
    _register_diagnostics_platform(hass, DOMAIN, platform)

    @web.middleware
    async def log_in(request: web.Request, handler: Any) -> web.StreamResponse:
        request[KEY_AUTHENTICATED] = True
        request["hass_user"] = Mock(is_admin=True)
        response: web.StreamResponse = await handler(request)
        return response

    app = web.Application(middlewares=[log_in])
    app[KEY_HASS] = hass
    DownloadDiagnosticsView().register(hass, app, app.router)
    async with TestClient(TestServer(app)) as client:
        response = await client.get(f"/api/diagnostics/config_entry/{ENTRY_ID}")
        assert response.status == 200
        kind = (response.content_type, response.headers["Content-Disposition"])
        return json.loads(await response.text()), kind


def _download(
    config_dir: Path, appliance_info: dict[str, Any] | None = APPLIANCE_INFO
) -> tuple[dict[str, Any], Any, dict[str, Any], Any]:
    """Return our file and the one Home Assistant builds from the same data."""

    async def run() -> tuple[dict[str, Any], Any, dict[str, Any], Any]:
        entry = _entry(appliance_info)
        hass = await _hass(config_dir, entry)

        async def returned(hass: HomeAssistant, entry: Any) -> dict[str, Any]:
            return diagnostics.entry_diagnostics(hass, entry)

        try:
            ours = await _fetch(hass, diagnostics.async_get_config_entry_diagnostics)
            theirs = await _fetch(hass, returned)
        finally:
            await hass.async_stop(force=True)
        return *ours, *theirs

    with patch(
        "homeassistant.helpers.system_info.cached_get_user", return_value="someone"
    ):
        return asyncio.run(run())


def test_only_the_foreign_integrations_are_missing(tmp_path: Path) -> None:
    ours, our_kind, theirs, their_kind = _download(tmp_path)

    assert FOREIGN in theirs["custom_components"]
    assert FOREIGN not in json.dumps(ours)

    del theirs["custom_components"][FOREIGN]
    assert ours == theirs
    assert list(ours) == list(theirs)
    assert our_kind == their_kind


def test_content_of_the_file(tmp_path: Path) -> None:
    ours, _, _, _ = _download(tmp_path)

    assert list(ours["custom_components"]) == [DOMAIN]
    assert "user" not in ours["home_assistant"]
    assert ours["home_assistant"]["run_as_root"] is False
    assert [issue["issue_id"] for issue in ours["issues"]] == [f"{DOMAIN}_issue"]
    assert ours["data"]["appliance_info"] == {
        **APPLIANCE_INFO,
        "applianceSerialNumber": "**REDACTED**",
    }


def test_entry_without_appliance_info(tmp_path: Path) -> None:
    ours, _, _, _ = _download(tmp_path, appliance_info=None)

    assert ours["data"]["appliance_info"] == {}
    assert list(ours["custom_components"]) == [DOMAIN]
