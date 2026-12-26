"""Sensors that only repeat a select are disabled for new entities."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from dacite import from_dict
from homeassistant.components.sensor import SensorDeviceClass

from custom_components.homewhiz.api import ApplianceContents
from custom_components.homewhiz.appliance_config import ApplianceConfiguration
from custom_components.homewhiz.appliance_controls import (
    EnumControl,
    NumericControl,
    TimeControl,
    WriteEnumControl,
    WriteNumericControl,
    generate_controls_from_config,
)
from custom_components.homewhiz.config_flow import EntryData
from custom_components.homewhiz.sensor import HomeWhizSensorEntity

FIXTURES = sorted((Path(__file__).parent / "fixtures").glob("*.json"))


def _sensors(path: Path) -> dict[str, HomeWhizSensorEntity]:
    config = from_dict(ApplianceConfiguration, json.loads(path.read_text("utf-8")))
    data = EntryData(
        ids=Mock(),
        contents=ApplianceContents(config=config, localization={}),
        appliance_info=None,
        cloud_config=None,
    )
    # Controls are cached by id, so every fixture needs its own.
    controls = generate_controls_from_config(f"select_copy_{path.stem}", config)
    return {
        c.key: HomeWhizSensorEntity(Mock(), c, "Test", data)
        for c in controls
        if isinstance(c, (EnumControl, NumericControl, TimeControl))
    }


def _disabled(sensors: dict[str, HomeWhizSensorEntity]) -> set[str]:
    return {k for k, s in sensors.items() if not s.entity_registry_enabled_default}


def test_dryer_copies_are_disabled() -> None:
    path = Path(__file__).parent / "fixtures" / "bauknecht-dryer.json"
    assert _disabled(_sensors(path)) == {
        "dryer_drying_level",
        "dryer_anti_creasing",
        "dryer_duration",
        "setting_volume",
    }


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_only_copies_of_selects_are_disabled(path: Path) -> None:
    sensors = _sensors(path)
    copies = {
        k
        for k, s in sensors.items()
        if isinstance(s._control, (WriteEnumControl, WriteNumericControl))  # noqa: SLF001
    }
    kept = {k for k in copies if k == "state" or k.endswith("program")}
    assert _disabled(sensors) == copies - kept


def test_drying_time_has_a_unit() -> None:
    path = Path(__file__).parent / "fixtures" / "bauknecht-dryer.json"
    sensor = _sensors(path)["dryer_duration"]
    assert sensor.native_unit_of_measurement == "min"
    assert sensor.device_class == SensorDeviceClass.DURATION
